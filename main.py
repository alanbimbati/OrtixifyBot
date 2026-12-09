import base64
import os
import sys
import re
import time
import html
import json
import mimetypes
import shutil
import subprocess
import tempfile
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit
import itertools
import queue
import threading
import xml.etree.ElementTree as ET

import requests
import telebot
import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
from telebot import apihelper, types

import articles
import remote
import storage
from config import (
    AD_FREE_PAYEE,
    AD_FREE_PRICE_SATS,
    ADMIN_CONTACT,
    ADMIN_USER_ID,
    API_BASE_URL,
    BITCOIN_CHANNEL,
    BITCOIN_HUB,
    BOT_TOKEN,
    HANDOFF_DB,
    MOVED_TO,
    COOKIES_FILE,
    DB_PATH,
    MAX_UPLOAD_BYTES,
)


DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
# Set when the local Bot API server mounts DOWNLOAD_DIR at the same path: files are then handed over by path.
LOCAL_FILES = os.getenv("LOCAL_FILES") == "1"
# Shared with the helper devices (worker.py): empty = the Pi downloads everything itself.
WORKER_TOKEN = os.getenv("WORKER_TOKEN", "").strip()
WORKER_PORT = int(os.getenv("WORKER_PORT", "8766"))
LOCAL_DOWNLOADS = 2
# Links handled at once: the Pi's own slots plus as many helpers as can join.
DOWNLOAD_THREADS = LOCAL_DOWNLOADS + (int(os.getenv("MAX_WORKERS", "6")) if WORKER_TOKEN else 0)
_local_slots = threading.BoundedSemaphore(LOCAL_DOWNLOADS)
coordinator: Optional[remote.Coordinator] = None


def _clear_downloads() -> None:
    # At start nothing is in progress: whatever is here was left by a run that died mid-download.
    for name in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, name)
        try:
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        except OSError as e:
            print(f"Avanzo non rimosso {path}: {e}")



class _YdlLogger:
    # An upcoming live or premiere is not an error (it is postponed), but yt-dlp would print one every retry.
    def __init__(self, quiet: bool):
        self.quiet = quiet

    def debug(self, msg: str) -> None:
        if not self.quiet:
            print(msg)

    def warning(self, msg: str) -> None:
        print(f"WARNING: {msg}", file=sys.stderr)

    def error(self, msg: str) -> None:
        # A post without video falls back to its article (_without_video): not worth an ERROR line.
        no_video = "[youtube" not in msg.lower() and (_NO_VIDEO_RE.search(msg) or "Unable to extract" in msg)
        if not _UPCOMING_RE.search(msg) and not no_video:
            print(msg, file=sys.stderr)


# Set by the worker for the task it is on, so the later download calls keep the browser fingerprint.
_impersonate = threading.local()


def _ydl(opts: dict) -> yt_dlp.YoutubeDL:
    # Read on every call: cookies expire and get replaced without restarting the bot.
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        opts = {**opts, "cookiefile": COOKIES_FILE}
    if getattr(_impersonate, "on", False):
        opts = {**opts, "impersonate": ImpersonateTarget.from_str("chrome")}
    if "logger" not in opts:
        opts = {**opts, "logger": _YdlLogger(bool(opts.get("quiet")))}
    ydl = yt_dlp.YoutubeDL(opts)
    # Logged in, LinkedIn serves a page without the <video> tag yt-dlp reads: its videos only come anonymously.
    # Nothing else uses those cookies, so they may also drop out of the file when yt-dlp writes the jar back.
    jar = ydl.cookiejar
    for c in [c for c in jar if c.domain.lstrip(".").endswith("linkedin.com")]:
        jar.clear(c.domain, c.path, c.name)
    return ydl


# Two workers can get the same video (subscribers of the same channel, a link sent twice):
# they would write the same files and one's cleanup would delete the other's pieces.
_video_locks: dict[str, threading.Lock] = {}
_video_locks_guard = threading.Lock()


def _video_lock(yt_id: str) -> threading.Lock:
    with _video_locks_guard:
        return _video_locks.setdefault(yt_id, threading.Lock())


_bot_check_alerted_at = 0.0


def _alert_bot_check() -> None:
    global _bot_check_alerted_at
    if time.time() - _bot_check_alerted_at < 6 * 3600:
        return
    _bot_check_alerted_at = time.time()
    state = "scaduti o non validi" if os.path.isfile(COOKIES_FILE) else f"assenti ({COOKIES_FILE})"
    try:
        bot.send_message(
            ADMIN_USER_ID,
            f"⚠️ YouTube chiede la verifica anti-bot: i cookie sono {state}. "
            "Esportali da un browser loggato e copiali nel container.",
        )
    except Exception as e:
        print(f"Avviso anti-bot all'admin fallito: {e}")

# Upload grossi: più tolleranza su timeout e retry.
# Nota: il retry interno di pyTelegramBotAPI riusa lo stesso file-handle e può inviare 0 byte
# nei tentativi successivi. Gestiamo i retry noi per gli upload.
apihelper.RETRY_ON_ERROR = False
apihelper.MAX_RETRIES = 0
apihelper.CONNECT_TIMEOUT = 30
apihelper.READ_TIMEOUT = 60 * 15
apihelper.API_URL = f"{API_BASE_URL}/bot{{0}}/{{1}}"
apihelper.FILE_URL = f"{API_BASE_URL}/file/bot{{0}}/{{1}}"

bot = telebot.TeleBot(BOT_TOKEN)

# Nota: sui server ufficiali il limite di upload documentato è molto più basso rispetto al Local Bot API Server.
OFFICIAL_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024 - 2 * 1024 * 1024
EFFECTIVE_MAX_UPLOAD_BYTES = (
    min(MAX_UPLOAD_BYTES, OFFICIAL_UPLOAD_LIMIT_BYTES)
    if API_BASE_URL.startswith("https://api.telegram.org")
    else MAX_UPLOAD_BYTES
)

TG_API_BASE = f"{API_BASE_URL}/bot{BOT_TOKEN}"


CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
SPONSOR_HEADER = "Consigliati:"
# Teniamo corto il blocco sponsor per non mangiare il testo nei caption.
SPONSOR_BLOCK_MAX = 300


def _sponsor_block(max_chars: int) -> str:
    block = SPONSOR_HEADER
    for name in storage.list_sponsors(DB_PATH):
        name = (name or "").strip()
        if not name:
            continue
        candidate = f"{block}\n• {name}"
        if len(candidate) > max_chars:
            break
        block = candidate
    return "" if block == SPONSOR_HEADER else block


def _is_ad_free(chat_id: Optional[int]) -> bool:
    # L'admin no: i suoi messaggi vengono copiati sul canale, che deve restare con gli sponsor.
    if chat_id is None or chat_id == ADMIN_USER_ID:
        return False
    try:
        return storage.is_ad_free(DB_PATH, int(chat_id))
    except (TypeError, ValueError):
        return False


def _moved_notice() -> str:
    return f"📢 Ci siamo spostati su {MOVED_TO}: aprilo e premi Avvia." if MOVED_TO else ""


def _append_sponsor(text: str, *, limit: int, for_chat: Optional[int] = None) -> str:
    base = (text or "").strip()
    if SPONSOR_HEADER.lower() in base.lower() or (MOVED_TO and MOVED_TO in base):
        return base[:limit]

    sponsor = "" if _is_ad_free(for_chat) else _sponsor_block(min(SPONSOR_BLOCK_MAX, limit))
    # The notice is not an ad: ad-free users get it too.
    suffix = "\n\n".join(p for p in (_moved_notice(), sponsor) if p)
    if not suffix:
        return base[:limit]

    sep = "\n\n" if base else ""
    if len(base) + len(sep) + len(suffix) <= limit:
        return f"{base}{sep}{suffix}".strip()

    max_base = max(0, limit - len(sep) - len(suffix))
    if max_base <= 1:
        base_trunc = ""
    elif len(base) > max_base:
        base_trunc = base[: max_base - 1] + "…"
    else:
        base_trunc = base

    sep2 = "\n\n" if base_trunc else ""
    combined = f"{base_trunc}{sep2}{suffix}".strip()
    if len(combined) > limit:
        combined = combined[: max(0, limit - 1)] + "…"
    return combined


def _sponsor_tail(for_chat: Any, limit: int = SPONSOR_BLOCK_MAX) -> str:
    sponsor = "" if _is_ad_free(for_chat) else _sponsor_block(min(SPONSOR_BLOCK_MAX, limit))
    return "\n\n".join(p for p in (_moved_notice(), sponsor) if p)


def _with_sponsor_html(text: str, for_chat: Any) -> str:
    tail = _sponsor_tail(for_chat)
    return f"{text}\n\n{html.escape(tail, quote=False)}" if tail else text


def _hashtag(name: str) -> str:
    # Telegram hashtags take only letters, digits and _: "Bit Vero" becomes #BitVero.
    words = re.findall(r"\w+", name or "")
    tag = "".join(w[:1].upper() + w[1:] for w in words)
    return f"#{tag}" if tag and not tag.isdigit() else ""


_PLATFORMS = {
    "youtube.com": "YouTube", "youtu.be": "YouTube", "instagram.com": "Instagram",
    "linkedin.com": "LinkedIn", "tiktok.com": "TikTok", "facebook.com": "Facebook", "fb.watch": "Facebook",
    "x.com": "X", "twitter.com": "X", "t.me": "Telegram", "twitch.tv": "Twitch", "vimeo.com": "Vimeo",
    "rumble.com": "Rumble", "reddit.com": "Reddit", "threads.net": "Threads", "spotify.com": "Spotify",
    "soundcloud.com": "SoundCloud", "dailymotion.com": "Dailymotion", "odysee.com": "Odysee",
}


def _platform_of(url: str) -> str:
    host = articles.site_of(url).lower()
    for domain, name in _PLATFORMS.items():
        if host == domain or host.endswith("." + domain):
            return name
    # Anything else is the author's own site: its domain is what to follow.
    return host


def _platform_emoji(platform: str) -> str:
    emoji_id, _, fallback = (storage.get_kv(DB_PATH, f"emoji:{platform}") or "").partition(" ")
    return f'<tg-emoji emoji-id="{emoji_id}">{html.escape(fallback)}</tg-emoji> ' if emoji_id else ""


def _source_html(source_url: str, source_name: str = "") -> str:
    if not source_url:
        return ""
    tag = _hashtag(source_name)
    name = _platform_of(source_url)
    link = (f'Seguimi su {_platform_emoji(name)}'
            f'<a href="{html.escape(source_url, quote=True)}">{html.escape(name, quote=False)}</a>')
    return f"{link} {tag}" if tag else link


def _media_caption(text: str, *, for_chat: Optional[int] = None, source_url: str = "",
                   source_name: str = "", limit: int = CAPTION_LIMIT) -> str:
    """HTML: the video title can contain < > &, so it is escaped before the link is added."""
    source = _source_html(source_url, source_name)
    sponsor = _sponsor_tail(for_chat, limit)

    # Telegram's limit counts the visible text, not the tags.
    visible_source = re.sub(r"<[^>]+>", "", source)
    tail = (f"\n\n{visible_source}" if source else "") + (f"\n\n{sponsor}" if sponsor else "")
    base = (text or "").strip()
    room = limit - len(tail)
    if len(base) > room:
        base = base[: max(0, room - 1)] + "…" if room > 1 else ""

    out = html.escape(base)
    if source:
        out = f"{out}\n\n{source}" if out else source
    if sponsor:
        out = f"{out}\n\n{html.escape(sponsor)}" if out else html.escape(sponsor)
    return out


def _get_msg_id(m: Any) -> Optional[int]:
    if m is None: return None
    if isinstance(m, dict):
        return m.get("message_id")
    return getattr(m, "message_id", None)


# The forum topic a download goes back to, set by the worker for the task it is on. The upload helpers
# below are shared by many callers: a thread-local spares threading the topic through each of them.
_topic = threading.local()


def _topic_of(message: Any) -> Optional[int]:
    # Only in a forum: elsewhere message_thread_id names a reply thread, which sendMessage refuses.
    return getattr(message, "message_thread_id", None) if getattr(message, "is_topic_message", False) else None


_TG_EMOJI = re.compile(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", re.S)
_plain_emoji_chats: set[str] = set()


def _without_custom_emoji(data: dict) -> dict:
    return {k: _TG_EMOJI.sub(r"\1", v) if isinstance(v, str) else v for k, v in data.items()}


class ChatUnreachable(RuntimeError):
    pass


_UNREACHABLE_RE = re.compile(r"bot was blocked by the user|user is deactivated|bot was kicked", re.I)
# Chats that blocked the bot mid-delivery: the remaining photo/video/audio would each fail again, slowly.
_unreachable_chats: set[str] = set()


def _tg_post(method: str, data: dict, files: Optional[dict] = None, *, timeout_s: int) -> dict:
    url = f"{TG_API_BASE}/{method}"
    if str(data.get("chat_id")) in _unreachable_chats:
        raise ChatUnreachable(f"Chat {data.get('chat_id')} has blocked the bot")
    if str(data.get("chat_id")) in _plain_emoji_chats:
        data = _without_custom_emoji(data)
    target = getattr(_topic, "value", None)
    if target and str(data.get("chat_id")) == str(target[0]):
        data = {**data, "message_thread_id": str(target[1])}
    resp = requests.post(url, data=data, files=files, timeout=(apihelper.CONNECT_TIMEOUT, timeout_s))
    try:
        payload = resp.json()
    except Exception:
        raise RuntimeError(f"Telegram API non-JSON response (HTTP {resp.status_code}): {resp.text[:300]}")
    if not payload.get("ok"):
        description = str(payload.get("description") or "")
        if _UNREACHABLE_RE.search(description):
            _unreachable_chats.add(str(data.get("chat_id")))
            raise ChatUnreachable(f"Telegram API error {payload.get('error_code')}: {description}")
        plain = _without_custom_emoji(data)
        if plain != data:
            # The owner's Premium unlocks custom emoji only in private chats and groups, not channels:
            # this chat gets the plain emoji from now on.
            print(f"Custom emoji refused in {data.get('chat_id')}: {payload.get('description')}")
            _plain_emoji_chats.add(str(data.get("chat_id")))
            for part in (files or {}).values():
                if hasattr(part[1], "seek"):
                    part[1].seek(0)
            return _tg_post(method, plain, files, timeout_s=timeout_s)
        raise RuntimeError(
            f"Telegram API error {payload.get('error_code')}: {payload.get('description')}"
        )
    return payload["result"]


def _send_file(method: str, field: str, data: dict, file_path: str, filename: str, mime: str, *,
               thumb_path: Optional[str] = None, timeout_s: int) -> dict:
    if os.path.getsize(file_path) <= 0:
        raise ValueError(f"File vuoto: {filename}")
    thumb_f = open(thumb_path, "rb") if thumb_path and os.path.exists(thumb_path) else None
    files = {"thumbnail": ("thumb.jpg", thumb_f, "image/jpeg")} if thumb_f else {}
    link_dir = None
    try:
        if LOCAL_FILES:
            # requests builds a multipart body whole in memory: a 1.6 GB video took as much RAM in the bot,
            # and again in the server, until the Pi froze. By path the server reads the file itself.
            # The link costs no space and gives the file the name the phone proposes when saving it.
            link_dir = tempfile.mkdtemp(prefix="send_", dir=DOWNLOAD_DIR)
            os.chmod(link_dir, 0o755)
            linked = os.path.join(os.path.abspath(link_dir), filename)
            os.link(file_path, linked)
            return _tg_post(method, {**data, field: f"file://{linked}"}, files=files or None, timeout_s=timeout_s)
        with open(file_path, "rb") as f:
            files[field] = (filename, f, mime)
            return _tg_post(method, data, files=files, timeout_s=timeout_s)
    finally:
        if thumb_f:
            thumb_f.close()
        if link_dir:
            shutil.rmtree(link_dir, ignore_errors=True)


def _guess_mime(file_path: str, default: str) -> str:
    mt, _ = mimetypes.guess_type(file_path)
    return mt or default


def _tg_send_video_file(
    chat_id: int,
    file_path: str,
    caption: str,
    *,
    title: str = "video",
    thumb_path: Optional[str] = None,
    duration: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> dict:
    filename = f"{_safe_filename(title)}{os.path.splitext(file_path)[1] or '.mp4'}"
    mime = _guess_mime(file_path, "video/mp4")
    data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML", "supports_streaming": "true"}
    # Senza questi Telegram deve indovinare il frame di copertina, e spesso ne pesca uno nero.
    if duration:
        data["duration"] = str(int(duration))
    if width:
        data["width"] = str(int(width))
    if height:
        data["height"] = str(int(height))

    return _send_file("sendVideo", "video", data, file_path, filename, mime, thumb_path=thumb_path, timeout_s=60 * 20)


def _tg_send_document_file(chat_id: int, file_path: str, caption: str, title: str = "") -> dict:
    ext = os.path.splitext(file_path)[1]
    filename = f"{_safe_filename(title)}{ext}" if title else (os.path.basename(file_path) or "file.bin")
    mime = _guess_mime(file_path, "application/octet-stream")
    return _send_file("sendDocument", "document", {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"},
                      file_path, filename, mime, timeout_s=60 * 20)


def _tg_send_audio_file(
    chat_id: int,
    file_path: str,
    caption: str,
    title: str,
    *,
    thumb_path: Optional[str] = None,
    duration: Optional[int] = None,
    performer: Optional[str] = None,
) -> dict:
    ext = os.path.splitext(file_path)[1].lower() or ".mp3"
    # Il nome che il telefono propone al salvataggio: deve avere l'estensione giusta.
    filename = f"{_safe_filename(title)}{ext}"
    mime = "audio/mpeg" if ext == ".mp3" else _guess_mime(file_path, "audio/mp4")
    data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML", "title": title}
    if duration:
        data["duration"] = str(int(duration))
    if performer:
        data["performer"] = performer[:64]

    return _send_file("sendAudio", "audio", data, file_path, filename, mime, thumb_path=thumb_path, timeout_s=60 * 20)


def _safe_filename(title: str, max_len: int = 60) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', " ", title or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len].strip() or "media"


def _tg_send_photo(chat_id: int, photo: str, caption: str) -> dict:
    # photo può essere URL oppure "attach://..." (non usato qui). Se serve file locale, usare sendPhoto con files.
    return _tg_post(
        "sendPhoto",
        {"chat_id": str(chat_id), "photo": photo, "caption": caption, "parse_mode": "HTML"},
        timeout_s=60,
    )


def _tg_send_photo_file(chat_id: int, file_path: str, caption: str, title: str = "") -> dict:
    filename = f"{_safe_filename(title)}.jpg" if title else (os.path.basename(file_path) or "photo.jpg")
    mime = _guess_mime(file_path, "image/jpeg")
    with open(file_path, "rb") as f:
        if not f.read(1):
            raise ValueError("File foto vuoto (stream).")
        f.seek(0)
        return _tg_post(
            "sendPhoto",
            {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"},
            files={"photo": (filename, f, mime)},
            timeout_s=60,
        )


def _file_id_from_result(result: dict, kind: str) -> str:
    if kind == "photo":
        photos = result.get("photo") or []
        if not photos:
            return ""
        return photos[-1].get("file_id") or ""
    obj = result.get(kind) or {}
    return obj.get("file_id") or ""


# Solo termini che indicano bitcoin in modo esplicito: "blockchain" o "wallet" da soli
# valgono per qualunque cripto e riempirebbero il canale di proposte sbagliate.
BITCOIN_TERMS = (
    "bitcoin", "bitcoiner", "bitcoiners", "btc", "₿",
    "satoshi", "satoshis", "sats", "nakamoto",
    "halving", "hodl", "lightning network", "taproot",
)

_BITCOIN_RE = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(t) for t in BITCOIN_TERMS) + r")(?!\w)",
    re.IGNORECASE,
)


def _bitcoin_terms_in(info: dict) -> list[str]:
    fields = [
        info.get("title") or "",
        info.get("description") or "",
        info.get("channel") or "",
        info.get("uploader") or "",
    ]
    fields += [str(t) for t in (info.get("tags") or [])]
    fields += [str(c) for c in (info.get("categories") or [])]
    found = {m.group(1).lower() for m in _BITCOIN_RE.finditer("\n".join(fields))}
    return sorted(found)


def _publish_to_channel(from_chat_id, msg_ids: list[int], target: Optional[str] = None) -> bool:
    target = target or BITCOIN_CHANNEL
    published = True
    for m_id in msg_ids:
        try:
            bot.copy_message(target, from_chat_id, m_id)
        except Exception as e:
            published = False
            print(f"Pubblicazione su {target} fallita per {m_id}: {e}")
    return published


def _propose_channel_publication(message: types.Message, title: str, terms: list[str], msg_ids: list[int]) -> None:
    fwd_id = storage.save_pending_forward(DB_PATH, str(message.chat.id), ",".join(str(m) for m in msg_ids))
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✅ Pubblica", callback_data=f"fwd:ok:{fwd_id}"),
        types.InlineKeyboardButton("❌ Scarta", callback_data=f"fwd:no:{fwd_id}"),
    )
    bot.send_message(
        ADMIN_USER_ID,
        f"₿ Video a tema bitcoin: «{title}»\n"
        f"Termini trovati: {', '.join(terms)}\n"
        f"Richiesto da: {_requester(message)[1]}\n\n"
        f"Lo pubblico su {BITCOIN_CHANNEL}?",
        reply_markup=kb,
    )


SUPPORTED_DOMAINS = (
    "youtube.com", "youtu.be", "tiktok.com", "instagram.com",
    "twitter.com", "x.com", "reddit.com",
    "pinterest.com", "pinterest.it", "pin.it", "linkedin.com", "lnkd.in",
    "facebook.com", "fb.watch", "suno.com", "suno.ai", "vimeo.com", "soundcloud.com", "twitch.tv",
)

_URL_RE = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|(?<![\w.])(?:" + "|".join(re.escape(d) for d in SUPPORTED_DOMAINS) + r")/\S+",
    re.IGNORECASE,
)


def _is_supported_url(text: str) -> bool:
    t = (text or "").lower().strip()
    return any(domain in t for domain in SUPPORTED_DOMAINS)


def _extract_supported_url(text: str) -> Optional[str]:
    """Il link può stare in mezzo a un messaggio inoltrato: qui si isola dal testo attorno."""
    for raw in _URL_RE.findall(text or ""):
        candidate = raw.strip().rstrip(".,;:!?)]}>»\"'")
        if not _is_supported_url(candidate):
            continue
        return candidate if candidate.lower().startswith("http") else f"https://{candidate}"
    return None


MAX_LINKS_PER_MESSAGE = 10


def _is_telegram_non_post(url: str) -> bool:
    # Bot, profile and invite links: only t.me/<channel>/<post> can hold media.
    return bool(re.match(r"https?://(?:www\.)?t\.me/", url, re.IGNORECASE)) and not re.match(
        r"https?://(?:www\.)?t\.me/(?:s/|c/)?[\w-]+/\d+", url, re.IGNORECASE)


def _from_a_channel(message: types.Message) -> bool:
    # What the bot itself published in a channel comes back from there with its source link: taking it loops.
    origin = getattr(message, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) or getattr(message, "forward_from_chat", None)
    forwarded_bot = getattr(getattr(origin, "sender_user", None) or message.forward_from, "is_bot", False)
    return bool(message.chat.type == "channel" or getattr(message, "is_automatic_forward", False)
                or getattr(origin_chat, "type", "") == "channel" or forwarded_bot or message.via_bot
                or getattr(message.sender_chat, "type", "") == "channel")


def _links_for(message: types.Message) -> list[str]:
    # Any link is taken: a video goes to yt-dlp, which knows far more sites than the listed ones,
    # and anything else is read as an article.
    text = message.text or message.caption or ""
    if text.startswith("/") or (message.chat.type != "private" and _from_a_channel(message)):
        return []
    links = []
    for raw in _URL_RE.findall(text):
        candidate = raw.strip().rstrip(".,;:!?)]}>»\"'")
        links.append(candidate if candidate.lower().startswith("http") else f"https://{candidate}")
    # Links hidden behind a word (text_link) are not in the text itself.
    for ent in list(message.entities or []) + list(message.caption_entities or []):
        if getattr(ent, "url", ""):
            links.append(ent.url)
    # Map links are shared to show a place: answering them would only be noise in the chat.
    links = [l for l in links if not articles.is_navigation(l) and not _is_telegram_non_post(l)]
    return list(dict.fromkeys(links))[:MAX_LINKS_PER_MESSAGE]


def _user_label(user: Any) -> str:
    username = getattr(user, "username", "") or ""
    first_name = getattr(user, "first_name", "") or ""
    if username:
        return f"@{username} (id {user.id})"
    if first_name:
        return f"{first_name} (id {user.id})"
    return f"id {user.id}"


def _requester(message: types.Message) -> tuple[int, str]:
    # Channel posts have no user: the requester is the channel itself.
    if message.from_user:
        return message.from_user.id, _user_label(message.from_user)
    return message.chat.id, f"canale {message.chat.title or message.chat.id}"


def _ensure_authorized(message: types.Message) -> bool:
    # Only private contacts count: the bot can write only to whoever started it.
    if message.from_user and message.chat.type == "private":
        _unreachable_chats.discard(str(message.chat.id))
        storage.upsert_user(
            DB_PATH, 
            message.from_user.id, 
            message.from_user.first_name or "Utente", 
            message.from_user.username or ""
        )
    # Il bot è ora accessibile a tutti, quindi ritorniamo sempre True
    return True

    user_id = message.from_user.id
    if user_id == ADMIN_USER_ID or storage.is_whitelisted(DB_PATH, user_id):
        return True

    if not storage.is_pending(DB_PATH, user_id):
        storage.add_pending(DB_PATH, user_id, message.from_user.username or "")
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton(
                "✅ Approva", callback_data=f"wl:approve:{user_id}"
            ),
            types.InlineKeyboardButton(
                "❌ Rifiuta", callback_data=f"wl:deny:{user_id}"
            ),
        )
        bot.send_message(
            ADMIN_USER_ID,
            _append_sponsor(
                f"Richiesta whitelist: {_user_label(message.from_user)}\nVuoi che questo utente utilizzi il bot?",
                limit=TEXT_LIMIT,
                for_chat=ADMIN_USER_ID,
            ),
            reply_markup=kb,
        )

    bot.reply_to(
        message,
        _append_sponsor(
            "⛔ Non sei autorizzato. Ho inviato una richiesta di approvazione all'admin.",
            limit=TEXT_LIMIT,
            for_chat=message.chat.id,
        ),
    )
    return False

@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("wl:"))
def handle_whitelist_callback(call: types.CallbackQuery) -> None:
    try:
        if call.from_user.id != ADMIN_USER_ID:
            bot.answer_callback_query(call.id, "Non autorizzato.")
            return

        parts = (call.data or "").split(":")
        if len(parts) != 3:
            bot.answer_callback_query(call.id, "Callback non valida.")
            return

        action, target_s = parts[1], parts[2]
        target_id = int(target_s)

        if action == "approve":
            storage.add_whitelist(DB_PATH, target_id, "")
            bot.send_message(
                target_id,
                _append_sponsor("✅ Sei stato approvato. Ora puoi usare il bot.", limit=TEXT_LIMIT, for_chat=target_id),
            )
            bot.answer_callback_query(call.id, "Approvato.")
            bot.edit_message_text(
                _append_sponsor("✅ Utente approvato.", limit=TEXT_LIMIT, for_chat=call.message.chat.id),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            return

        if action == "deny":
            bot.send_message(
                target_id,
                _append_sponsor("❌ Richiesta rifiutata.", limit=TEXT_LIMIT, for_chat=target_id),
            )
            bot.answer_callback_query(call.id, "Rifiutato.")
            bot.edit_message_text(
                _append_sponsor("❌ Utente rifiutato.", limit=TEXT_LIMIT, for_chat=call.message.chat.id),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            return

        bot.answer_callback_query(call.id, "Azione non valida.")
    except Exception:
        bot.answer_callback_query(call.id, "Errore durante la gestione.")


# Video previews sent by the editing pipeline (Claude) carry rv:<action>:<slug> buttons; the verdict and the
# notes land in kv review:<slug>, which the pipeline reads back over ssh.
def _review(slug: str) -> dict:
    return json.loads(storage.get_kv(DB_PATH, f"review:{slug}") or "{}")


def _save_review(slug: str, **changes) -> None:
    r = _review(slug)
    r.update(changes, ts=int(time.time()))
    storage.set_kv(DB_PATH, f"review:{slug}", json.dumps(r, ensure_ascii=False))


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("rv:"))
def handle_review_callback(call: types.CallbackQuery) -> None:
    if call.from_user.id != ADMIN_USER_ID:
        bot.answer_callback_query(call.id, "Non autorizzato.")
        return
    _, action, slug = (call.data or "").split(":", 2)
    if action == "ok":
        _save_review(slug, stato="approvato")
        storage.set_kv(DB_PATH, "review_pending", "")
        bot.answer_callback_query(call.id, "Approvato")
        bot.send_message(call.message.chat.id, f"✅ «{slug}» approvato. Lo dico a Claude.")
    elif action == "mod":
        _save_review(slug, stato="modifiche")
        storage.set_kv(DB_PATH, "review_pending", slug)
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, f"✏️ Scrivimi le modifiche per «{slug}», anche in più messaggi "
                         "(con il minuto, se c'entra). Poi premi «Ho finito».",
                         reply_markup=types.InlineKeyboardMarkup().add(
                             types.InlineKeyboardButton("✔️ Ho finito", callback_data=f"rv:fine:{slug}")))
    elif action == "fine":
        storage.set_kv(DB_PATH, "review_pending", "")
        n = len(_review(slug).get("note", []))
        bot.answer_callback_query(call.id, "Fatto")
        bot.send_message(call.message.chat.id, f"📝 {n} note salvate per «{slug}». Lo dico a Claude.")
    else:
        bot.answer_callback_query(call.id, "Azione non valida.")


@bot.message_handler(
    content_types=["text", "voice"],
    func=lambda m: m.from_user.id == ADMIN_USER_ID and m.chat.type == "private"
    and bool(storage.get_kv(DB_PATH, "review_pending")) and not (m.text or "").startswith("/"),
)
def handle_review_note(message: types.Message) -> None:
    slug = storage.get_kv(DB_PATH, "review_pending")
    note = message.text or f"[vocale file_id={message.voice.file_id}]"
    _save_review(slug, note=_review(slug).get("note", []) + [note])
    bot.reply_to(message, "Annotato ✍️",
                 reply_markup=types.InlineKeyboardMarkup().add(
                     types.InlineKeyboardButton("✔️ Ho finito", callback_data=f"rv:fine:{slug}")))


SPONSOR_PERIOD_DAYS = storage.SPONSOR_PERIOD_S // 86400


def _is_admin(message: types.Message) -> bool:
    if message.from_user and message.from_user.id == ADMIN_USER_ID:
        return True
    bot.reply_to(message, _append_sponsor("Non autorizzato.", limit=TEXT_LIMIT, for_chat=message.chat.id))
    return False


def _fmt_day(ts: int) -> str:
    return time.strftime("%d/%m/%Y", time.localtime(ts))


def _sponsor_line(sponsor: dict, now: int) -> str:
    owner = f"@{sponsor['owner_username']}" if sponsor["owner_username"] else "nessun contatto"
    left = sponsor["expires_at"] - now
    if left <= 0:
        state = f"⚠️ scaduto il {_fmt_day(sponsor['expires_at'])}"
    else:
        state = f"scade il {_fmt_day(sponsor['expires_at'])} (fra {max(1, left // 86400)} gg)"
    return f"• {sponsor['name']} — {owner} — {state}"


def render_sponsor_panel(chat_id: int, message_id_to_edit: Optional[int] = None) -> None:
    now = int(time.time())
    sponsors = storage.list_sponsors_detailed(DB_PATH)

    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("➕ Aggiungi sponsor", callback_data="sp:add"))
    for s in sponsors:
        # Il nome può superare i 64 byte di callback_data: passiamo un token.
        tid = storage.save_token(DB_PATH, s["name"])
        kb.add(types.InlineKeyboardButton(f"⚙️ {s['name'][:40]}", callback_data=f"sp:ed:{tid}"))

    body = "\n".join(_sponsor_line(s, now) for s in sponsors) if sponsors else "Nessuno sponsor configurato."
    text = f"💼 Sponsor (durata {SPONSOR_PERIOD_DAYS} giorni)\n\n{body}\n\nTocca uno sponsor per modificarlo."

    _show(chat_id, text, kb, message_id_to_edit)


def render_sponsor_edit(chat_id: int, name: str, message_id_to_edit: Optional[int] = None) -> None:
    sponsor = storage.get_sponsor(DB_PATH, name)
    if not sponsor:
        render_sponsor_panel(chat_id, message_id_to_edit)
        return

    tid = storage.save_token(DB_PATH, sponsor["name"])
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✏️ Testo mostrato", callback_data=f"sp:txt:{tid}"),
        types.InlineKeyboardButton("👤 Proprietario", callback_data=f"sp:own:{tid}"),
    )
    kb.add(
        types.InlineKeyboardButton(f"🔄 Rinnova {SPONSOR_PERIOD_DAYS} giorni", callback_data=f"sp:renew:{tid}"),
        types.InlineKeyboardButton("🗑️ Togli", callback_data=f"sp:rm:{tid}"),
    )
    kb.add(types.InlineKeyboardButton("⬅️ Indietro", callback_data="sp:back"))

    owner = f"@{sponsor['owner_username']}" if sponsor["owner_username"] else "nessuno"
    text = (
        f"⚙️ {sponsor['name']}\n\n"
        f"Mostrato sotto «Consigliati» esattamente così.\n"
        f"Proprietario: {owner}\n"
        f"Scadenza: {_fmt_day(sponsor['expires_at'])}"
    )
    _show(chat_id, text, kb, message_id_to_edit)


def _show(chat_id: int, text: str, kb: types.InlineKeyboardMarkup, message_id_to_edit: Optional[int]) -> None:
    if message_id_to_edit:
        try:
            bot.edit_message_text(text, chat_id, message_id_to_edit, reply_markup=kb)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=kb)


@bot.message_handler(commands=["sponsor", "sponsor_list"])
def handle_sponsor_panel(message: types.Message) -> None:
    if not _is_admin(message):
        return
    render_sponsor_panel(message.chat.id)


@bot.message_handler(func=lambda m: m.text == "💼 Sponsor")
def handle_btn_sponsor(message: types.Message) -> None:
    handle_sponsor_panel(message)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("sp:"))
def handle_sponsor_callbacks(call: types.CallbackQuery) -> None:
    try:
        if call.from_user.id != ADMIN_USER_ID:
            bot.answer_callback_query(call.id, "Solo l'admin gestisce gli sponsor.")
            return

        parts = (call.data or "").split(":")
        action = parts[1]
        chat_id = call.message.chat.id
        msg_id = _get_msg_id(call.message)

        if action == "back":
            bot.answer_callback_query(call.id)
            render_sponsor_panel(chat_id, msg_id)
            return

        if action == "add":
            bot.answer_callback_query(call.id)
            msg = bot.send_message(
                chat_id,
                "Come si chiama lo sponsor?\n"
                "Scrivilo esattamente come vuoi che appaia (es. @IlBarattoloBot).\n"
                "(/annulla per uscire)",
                reply_markup=types.ForceReply(),
            )
            bot.register_next_step_handler(msg, _sponsor_ask_owner)
            return

        name = storage.get_token(DB_PATH, int(parts[2]))
        if not name or not storage.get_sponsor(DB_PATH, name):
            bot.answer_callback_query(call.id, "Sponsor non più presente, riapri il pannello.")
            render_sponsor_panel(chat_id, msg_id)
            return

        if action == "ed":
            bot.answer_callback_query(call.id)
            render_sponsor_edit(chat_id, name, msg_id)
            return

        if action == "txt":
            bot.answer_callback_query(call.id)
            msg = bot.send_message(
                chat_id,
                f"Come deve apparire «{name}» sotto «Consigliati»?\n"
                "Scrivi il testo esatto (es. @IlBarattoloBot).\n(/annulla per uscire)",
                reply_markup=types.ForceReply(),
            )
            bot.register_next_step_handler(msg, _sponsor_rename, name)
            return

        if action == "own":
            bot.answer_callback_query(call.id)
            msg = bot.send_message(
                chat_id,
                f"Username Telegram del proprietario di «{name}»?\n"
                "Serve per avvisarlo del rinnovo. Scrivi - per toglierlo.\n(/annulla per uscire)",
                reply_markup=types.ForceReply(),
            )
            bot.register_next_step_handler(msg, _sponsor_set_owner, name)
            return

        # "renewn" arriva da un avviso di scadenza: lì confermiamo sul posto invece di aprire il pannello.
        if action in ("renew", "renewn"):
            expires_at = storage.renew_sponsor(DB_PATH, name)
            if expires_at is None:
                bot.answer_callback_query(call.id, "Sponsor non più presente.")
                return
            bot.answer_callback_query(call.id, f"Rinnovato fino al {_fmt_day(expires_at)}")
            _notify_sponsor_owner(
                storage.get_sponsor(DB_PATH, name) or {},
                f"✅ Il tuo spazio «{name}» è stato rinnovato fino al {_fmt_day(expires_at)}.",
            )
            if action == "renewn":
                try:
                    bot.edit_message_text(f"✅ «{name}» rinnovato fino al {_fmt_day(expires_at)}.", chat_id, msg_id)
                except Exception:
                    pass
                return
            render_sponsor_edit(chat_id, name, msg_id)
            return

        if action == "rm":
            storage.remove_sponsor(DB_PATH, name)
            bot.answer_callback_query(call.id, f"Rimosso: {name}")
            render_sponsor_panel(chat_id, msg_id)
            return

        bot.answer_callback_query(call.id, "Azione non valida.")
    except Exception as e:
        try:
            bot.answer_callback_query(call.id, f"Errore: {e}")
        except Exception:
            pass


def _sponsor_step_allowed(message: types.Message) -> bool:
    return bool(message.from_user) and message.from_user.id == ADMIN_USER_ID


def _sponsor_cancelled(message: types.Message) -> bool:
    if (message.text or "").strip().lower() != "/annulla":
        return False
    bot.send_message(message.chat.id, "Operazione annullata.", reply_markup=main_menu_keyboard(ADMIN_USER_ID))
    return True


def _sponsor_rename(message: types.Message, name: str) -> None:
    if not _sponsor_step_allowed(message) or _sponsor_cancelled(message):
        return

    new_name = (message.text or "").strip()
    if not new_name or len(new_name) > 64:
        bot.send_message(message.chat.id, "Testo mancante o troppo lungo (max 64).")
        render_sponsor_edit(message.chat.id, name)
        return

    if new_name != name and not storage.rename_sponsor(DB_PATH, name, new_name):
        bot.send_message(message.chat.id, f"Esiste già uno sponsor chiamato «{new_name}».")
        render_sponsor_edit(message.chat.id, name)
        return

    bot.send_message(message.chat.id, f"✅ Ora sotto «Consigliati» appare: {new_name}")
    render_sponsor_edit(message.chat.id, new_name)


def _sponsor_set_owner(message: types.Message, name: str) -> None:
    if not _sponsor_step_allowed(message) or _sponsor_cancelled(message):
        return

    raw = (message.text or "").strip()
    owner = "" if raw in {"-", ""} else raw.lstrip("@").strip()
    storage.set_sponsor_owner(DB_PATH, name, owner)
    bot.send_message(message.chat.id, _owner_feedback(owner))
    render_sponsor_edit(message.chat.id, name)


def _owner_feedback(owner: str) -> str:
    if not owner:
        return "Nessun proprietario: del rinnovo avviserò solo te."
    if storage.find_user_id_by_username(DB_PATH, owner) is None:
        return f"@{owner} non ha mai scritto al bot: potrò avvisarlo solo dopo che lo avrà fatto."
    return f"Avviserò @{owner} una settimana prima della scadenza."


def _sponsor_ask_owner(message: types.Message) -> None:
    if not _sponsor_step_allowed(message) or _sponsor_cancelled(message):
        return

    name = (message.text or "").strip()
    if not name:
        bot.send_message(message.chat.id, "Nome mancante, riapri il pannello.")
        return
    if len(name) > 64:
        bot.send_message(message.chat.id, "Nome troppo lungo (max 64). Riapri il pannello e riprova.")
        return

    msg = bot.send_message(
        message.chat.id,
        f"Qual è l'username Telegram del proprietario di «{name}»?\n"
        "Serve per avvisarlo del rinnovo (es. @mario). Scrivi - se non ce l'hai.",
        reply_markup=types.ForceReply(),
    )
    bot.register_next_step_handler(msg, _sponsor_save, name)


def _sponsor_save(message: types.Message, name: str) -> None:
    if not _sponsor_step_allowed(message) or _sponsor_cancelled(message):
        return

    raw = (message.text or "").strip()
    owner = "" if raw in {"-", ""} else raw.lstrip("@").strip()
    expires_at = storage.add_sponsor(DB_PATH, name, owner)

    bot.send_message(
        message.chat.id,
        f"✅ «{name}» è tra i Consigliati fino al {_fmt_day(expires_at)}.\n{_owner_feedback(owner)}",
        reply_markup=main_menu_keyboard(ADMIN_USER_ID),
    )
    render_sponsor_panel(message.chat.id)


@bot.message_handler(commands=["sponsor_add"])
def handle_sponsor_add(message: types.Message) -> None:
    if not _is_admin(message):
        return

    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or not raw[1].strip():
        bot.reply_to(
            message,
            _append_sponsor("Uso: /sponsor_add Nome Sponsor [@username_proprietario]", limit=TEXT_LIMIT, for_chat=message.chat.id),
        )
        return

    args = raw[1].strip().split()
    owner = args.pop().lstrip("@") if len(args) > 1 and args[-1].startswith("@") else ""
    name = " ".join(args)
    if not name or len(name) > 64:
        bot.reply_to(message, _append_sponsor("Nome mancante o troppo lungo (max 64).", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return

    expires_at = storage.add_sponsor(DB_PATH, name, owner)
    bot.reply_to(
        message,
        _append_sponsor(f"Aggiunto sponsor: {name} (fino al {_fmt_day(expires_at)})", limit=TEXT_LIMIT, for_chat=message.chat.id),
    )


@bot.message_handler(commands=["sponsor_remove", "sponsor_del"])
def handle_sponsor_remove(message: types.Message) -> None:
    if not _is_admin(message):
        return

    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or not raw[1].strip():
        bot.reply_to(
            message,
            _append_sponsor("Uso: /sponsor_remove Nome Sponsor", limit=TEXT_LIMIT, for_chat=message.chat.id),
        )
        return

    name = raw[1].strip()
    removed = storage.remove_sponsor(DB_PATH, name)
    if removed:
        bot.reply_to(message, _append_sponsor(f"Rimosso sponsor: {name}", limit=TEXT_LIMIT, for_chat=message.chat.id))
    else:
        bot.reply_to(message, _append_sponsor(f"Sponsor non trovato: {name}", limit=TEXT_LIMIT, for_chat=message.chat.id))


@bot.message_handler(commands=["sponsor_clear"])
def handle_sponsor_clear(message: types.Message) -> None:
    if not _is_admin(message):
        return

    removed = storage.clear_sponsors(DB_PATH)
    bot.reply_to(message, _append_sponsor(f"Lista sponsor svuotata ({removed}).", limit=TEXT_LIMIT, for_chat=message.chat.id))


def _notify_sponsor_owner(sponsor: dict, text: str) -> bool:
    user_id = storage.find_user_id_by_username(DB_PATH, sponsor.get("owner_username") or "")
    if not user_id:
        return False
    try:
        bot.send_message(user_id, text)
        return True
    except Exception as e:
        print(f"Avviso sponsor a {sponsor.get('owner_username')} fallito: {e}")
        return False


def _renew_keyboard(name: str) -> types.InlineKeyboardMarkup:
    tid = storage.save_token(DB_PATH, name)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(f"🔄 Rinnova {SPONSOR_PERIOD_DAYS} giorni", callback_data=f"sp:renewn:{tid}"))
    return kb


def _sponsor_renewal_hint() -> str:
    return f"\nPer rinnovare scrivi a @{ADMIN_CONTACT}." if ADMIN_CONTACT else ""


def _check_sponsor_deadlines() -> None:
    for s in storage.sponsors_to_warn(DB_PATH, storage.SPONSOR_WARN_S):
        days = max(1, (s["expires_at"] - int(time.time())) // 86400)
        owner = f"@{s['owner_username']}" if s["owner_username"] else "nessun proprietario indicato"
        reached = _notify_sponsor_owner(
            s,
            f"⏰ Il tuo spazio «{s['name']}» tra i Consigliati del bot scade il "
            f"{_fmt_day(s['expires_at'])} (fra {days} giorni).{_sponsor_renewal_hint()}",
        )
        bot.send_message(
            ADMIN_USER_ID,
            f"⏰ Lo sponsor «{s['name']}» scade il {_fmt_day(s['expires_at'])} (fra {days} giorni).\n"
            f"Proprietario: {owner}"
            + ("" if reached or not s["owner_username"] else " — non raggiungibile, non ha mai scritto al bot"),
            reply_markup=_renew_keyboard(s["name"]),
        )
        storage.mark_sponsor_warned(DB_PATH, s["name"])

    for s in storage.sponsors_just_expired(DB_PATH):
        _notify_sponsor_owner(
            s,
            f"🔚 Il tuo spazio «{s['name']}» tra i Consigliati è scaduto il "
            f"{_fmt_day(s['expires_at'])} e non viene più mostrato.{_sponsor_renewal_hint()}",
        )
        bot.send_message(
            ADMIN_USER_ID,
            f"🔚 Lo sponsor «{s['name']}» è scaduto il {_fmt_day(s['expires_at'])}: non compare più tra i Consigliati.",
            reply_markup=_renew_keyboard(s["name"]),
        )
        storage.mark_sponsor_expired_notified(DB_PATH, s["name"])


def watch_sponsor_deadlines() -> None:
    while True:
        try:
            _check_sponsor_deadlines()
        except Exception as e:
            print(f"Errore watcher sponsor: {e}")
        time.sleep(6 * 3600)


def _format_size(fmt: dict) -> Optional[int]:
    size = fmt.get("filesize")
    if isinstance(size, int) and size > 0:
        return size
    size = fmt.get("filesize_approx")
    if isinstance(size, int) and size > 0:
        return size
    return None


def _format_size_or_estimate(fmt: dict, duration_s: Optional[float]) -> Optional[int]:
    size = _format_size(fmt)
    if size is not None:
        return size

    if not duration_s:
        return None

    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0:
        # tbr è in Kbps circa.
        return int(float(duration_s) * (float(tbr) * 1000.0 / 8.0))

    abr = fmt.get("abr")
    if isinstance(abr, (int, float)) and abr > 0:
        return int(float(duration_s) * (float(abr) * 1000.0 / 8.0))

    return None


def _video_quality_key(fmt: dict) -> tuple:
    height = fmt.get("height") or 0
    fps = fmt.get("fps") or 0
    # At equal resolution H.264 wins: it plays on every Telegram client, VP9/AV1 not everywhere.
    h264 = 1 if (fmt.get("vcodec") or "").startswith(("avc", "h264")) else 0
    tbr = fmt.get("tbr") or 0
    vbr = fmt.get("vbr") or 0
    return (height, fps, h264, tbr, vbr)


# Languages offered in ⚙️ Impostazioni; None = the video's original language.
AUDIO_LANGS = {"it": "🇮🇹 Italiano", "en": "🇬🇧 English", "es": "🇪🇸 Español", "fr": "🇫🇷 Français"}


def _track_lang(fmt: dict) -> str:
    return (fmt.get("language") or "").split("-")[0].lower()


def _audio_rank(fmt: dict, audio_lang: Optional[str]) -> tuple:
    wanted = 1 if audio_lang and _track_lang(fmt) == audio_lang else 0
    return (wanted,) + _audio_quality_key(fmt)


def _dub_lang_for(info: dict, audio_lang: Optional[str]) -> Optional[str]:
    """The language to ask yt-dlp for, or None when the original will do.

    Also None when the chosen language already is the original or the video has no such dub:
    that way there is a single cache entry for everyone who gets the same track.
    """
    if not audio_lang:
        return None
    tracks = [
        f for f in info.get("formats") or []
        if f.get("vcodec") == "none" and f.get("acodec") != "none" and _track_lang(f) == audio_lang
    ]
    if not tracks or any((f.get("language_preference") or 0) >= 10 for f in tracks):
        return None
    return audio_lang


def _audio_quality_key(fmt: dict) -> tuple:
    # With YouTube's automatic dubbing a video has several audio tracks, often at the same
    # bitrate: the original language (language_preference 10, dubs -1) must win over quality.
    lang = fmt.get("language_preference") or 0
    abr = fmt.get("abr") or 0
    tbr = fmt.get("tbr") or 0
    asr = fmt.get("asr") or 0
    return (lang, abr, tbr, asr)


def _select_video_format_under_limit(info: dict, limit_bytes: int, audio_lang: Optional[str] = None) -> str:
    formats = info.get("formats") or []
    duration_s = info.get("duration")
    # The download extracts again and YouTube can answer with different ids (e.g. 140-1 instead of 140
    # on videos with several audio languages): the chosen id is always followed by a generic fallback.
    fallback = _fallback_video_format(limit_bytes, audio_lang)

    def fits(f: dict) -> bool:
        size = _format_size_or_estimate(f, duration_s)
        return size is not None and size <= limit_bytes

    # Every container is fine: the merge remuxes into mp4. Limiting to mp4 meant YouTube's only
    # muxed format (18, 360p) won, and nothing above 1080p, which YouTube serves only as VP9/AV1.
    candidates: list[tuple[tuple, str]] = []
    # Formats with built-in audio carry only the original track.
    if not audio_lang:
        candidates += [
            (_video_quality_key(f), f["format_id"])
            for f in formats
            if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none") and fits(f)
        ]

    video_only = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("acodec") == "none"]
    # AAC before Opus only after the language: it goes into mp4 without surprises.
    audio_only = sorted(
        (f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")),
        key=lambda f: _audio_rank(f, audio_lang)[:2] + (f.get("ext") == "m4a",) + _audio_rank(f, audio_lang)[2:],
        reverse=True,
    )
    for v in video_only:
        vsize = _format_size_or_estimate(v, duration_s)
        if vsize is None or vsize >= limit_bytes:
            continue
        for a in audio_only:
            asize = _format_size_or_estimate(a, duration_s)
            if asize is not None and asize <= limit_bytes - vsize:
                candidates.append((_video_quality_key(v), f"{v['format_id']}+{a['format_id']}"))
                break

    if not candidates:
        return fallback
    return f"{max(candidates, key=lambda c: c[0])[1]}/{fallback}"


def _fallback_video_format(limit_bytes: int, audio_lang: Optional[str] = None) -> str:
    # Only used when sizes are unknown: capping the height keeps the odds of fitting under the limit.
    limit_mb = limit_bytes / (1024 * 1024)
    if limit_mb <= 60:
        cap = 360
    elif limit_mb <= 120:
        cap = 480
    elif limit_mb <= 300:
        cap = 720
    else:
        cap = 1080

    # Without a language filter yt-dlp's sorting already puts the original audio first.
    dubbed = f"bv*[height<={cap}]+ba[language^={audio_lang}]/" if audio_lang else ""
    return (
        f"{dubbed}bv*[height<={cap}]+ba[ext=m4a]/bv*[height<={cap}]+ba/"
        f"b[height<={cap}]/b"
    )


def _select_audio_format_under_limit(info: dict, limit_bytes: int, audio_lang: Optional[str] = None) -> str:
    formats = info.get("formats") or []
    duration_s = info.get("duration")
    audio_only = [
        f
        for f in formats
        if f.get("vcodec") == "none"
        and f.get("acodec") != "none"
        and (f.get("ext") in {"m4a", "mp4", "webm"})
    ]
    audio_ok = [
        f
        for f in audio_only
        if (
            _format_size_or_estimate(f, duration_s) is not None
            and _format_size_or_estimate(f, duration_s) <= limit_bytes
        )
    ]
    if audio_ok:
        best = max(audio_ok, key=lambda f: _audio_rank(f, audio_lang))
        return f"{best['format_id']}/{_fallback_audio_format(audio_lang)}"
    return _fallback_audio_format(audio_lang)


def _fallback_audio_format(audio_lang: Optional[str]) -> str:
    return f"bestaudio[language^={audio_lang}]/bestaudio/best" if audio_lang else "bestaudio/best"


def _cleanup_partial_downloads(prefix: str) -> None:
    try:
        for name in os.listdir(DOWNLOAD_DIR):
            if not name.startswith(prefix):
                continue
            if name.endswith(".part") or name.endswith(".ytdl"):
                try:
                    os.remove(os.path.join(DOWNLOAD_DIR, name))
                except OSError:
                    pass
    except FileNotFoundError:
        return


def _describe_partial_downloads(prefix: str) -> str:
    names = []
    for name in os.listdir(DOWNLOAD_DIR):
        if name.startswith(prefix) and (name.endswith(".part") or name.endswith(".ytdl")):
            names.append(name)
    names.sort()
    if not names:
        return ""
    shown = ", ".join(names[:4])
    if len(names) > 4:
        shown += f" (+{len(names) - 4})"
    return shown


def _wait_for_completed_download(prefix: str, *, timeout_s: float = 2.0) -> Optional[str]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        matches = []
        for name in os.listdir(DOWNLOAD_DIR):
            if not name.startswith(prefix):
                continue
            if name.endswith(".part") or name.endswith(".ytdl"):
                continue
            matches.append(os.path.join(DOWNLOAD_DIR, name))
        if matches:
            return max(matches, key=lambda p: os.path.getmtime(p))
        time.sleep(0.2)
    return None


def _latest_downloaded_path(prefix: str) -> str:
    matches = []
    for name in os.listdir(DOWNLOAD_DIR):
        if name.startswith(prefix):
            if name.endswith(".part") or name.endswith(".ytdl"):
                continue
            matches.append(os.path.join(DOWNLOAD_DIR, name))
    if not matches:
        partial = _describe_partial_downloads(prefix)
        if partial:
            if API_BASE_URL.startswith("https://api.telegram.org"):
                lim_mb = int(OFFICIAL_UPLOAD_LIMIT_BYTES / (1024 * 1024))
                raise FileNotFoundError(
                    "Download incompleto (rimasti file .part). "
                    f"Probabile video troppo grande per il limite effettivo (~{lim_mb}MB) sui server ufficiali. "
                    "Per ~2GB configura API_BASE_URL verso un Local Bot API Server."
                )
            raise FileNotFoundError("Download incompleto (rimasti file .part). Riprova.")
        raise FileNotFoundError("Download non trovato.")
    return max(matches, key=lambda p: os.path.getmtime(p))


def _download_video(url: str, yt_id: str, audio_lang: Optional[str] = None) -> tuple[str, dict]:
    ydl_preview_opts = {"quiet": True, "noplaylist": True}
    with _ydl(ydl_preview_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise yt_dlp.utils.DownloadError("No video could be found in this link")

    fmt = _select_video_format_under_limit(info, EFFECTIVE_MAX_UPLOAD_BYTES, audio_lang)
    prefix = f"{yt_id}_video."
    _cleanup_partial_downloads(prefix)
    ydl_opts = {
        "outtmpl": os.path.join(DOWNLOAD_DIR, f"{yt_id}_video.%(ext)s"),
        "quiet": True,
        "noplaylist": True,
        "format": fmt,
        "merge_output_format": "mp4",
        "max_filesize": EFFECTIVE_MAX_UPLOAD_BYTES,
    }
    with _ydl(ydl_opts) as ydl:
        # Its width/height are the downloaded format's, not the preview's default.
        info = ydl.extract_info(url, download=True) or info
    preferred = os.path.join(DOWNLOAD_DIR, f"{yt_id}_video.mp4")
    if os.path.exists(preferred):
        path = preferred
    else:
        # In alcuni casi yt-dlp può lasciare file intermedi più recenti: preferisci comunque mp4.
        candidates = [
            os.path.join(DOWNLOAD_DIR, n)
            for n in os.listdir(DOWNLOAD_DIR)
            if n.startswith(prefix) and n.endswith(".mp4")
        ]
        if candidates:
            path = max(candidates, key=lambda p: os.path.getmtime(p))
        else:
            waited = _wait_for_completed_download(prefix, timeout_s=2.0)
            path = waited if waited else _latest_downloaded_path(prefix)
    if os.path.getsize(path) <= 0:
        raise ValueError("Il file video scaricato è vuoto.")
    if os.path.getsize(path) > EFFECTIVE_MAX_UPLOAD_BYTES:
        if API_BASE_URL.startswith("https://api.telegram.org"):
            raise ValueError(
                "Il video supera il limite upload dei server ufficiali. "
                "Per inviare file grandi (fino a ~2GB) configura un Local Bot API Server (API_BASE_URL)."
            )
        raise ValueError("Il video scaricato supera 2GB.")
    return path, info


def _download_audio(url: str, yt_id: str, info: dict, audio_lang: Optional[str] = None) -> str:
    fmt = _select_audio_format_under_limit(info, EFFECTIVE_MAX_UPLOAD_BYTES, audio_lang)
    prefix = f"{yt_id}_audio."
    _cleanup_partial_downloads(prefix)
    ydl_opts = {
        "outtmpl": os.path.join(DOWNLOAD_DIR, f"{yt_id}_audio.%(ext)s"),
        "quiet": True,
        "noplaylist": True,
        "format": fmt,
        "max_filesize": EFFECTIVE_MAX_UPLOAD_BYTES,
        # Il flusso nativo di YouTube è opus/webm: i lettori dei telefoni lo trattano male
        # e non lo salvano come brano. Ricodifichiamo in mp3, con tag e copertina dentro.
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ],
        "writethumbnail": True,
    }
    try:
        with _ydl(ydl_opts) as ydl:
            ydl.extract_info(url, download=True)
    except Exception as e:
        print(f"Conversione mp3 fallita, ripiego sul flusso originale: {e}")
        ydl_opts.pop("postprocessors", None)
        ydl_opts.pop("writethumbnail", None)
        with _ydl(ydl_opts) as ydl:
            ydl.extract_info(url, download=True)

    preferred_exts = (".mp3", ".m4a", ".webm", ".mp4", ".aac", ".opus", ".ogg")
    candidates = [
        os.path.join(DOWNLOAD_DIR, n)
        for n in os.listdir(DOWNLOAD_DIR)
        if n.startswith(prefix) and n.endswith(preferred_exts) and not n.endswith(".part")
    ]
    mp3 = [c for c in candidates if c.lower().endswith(".mp3")]
    if mp3:
        path = max(mp3, key=lambda p: os.path.getmtime(p))
    elif candidates:
        path = max(candidates, key=lambda p: os.path.getmtime(p))
    else:
        waited = _wait_for_completed_download(prefix, timeout_s=2.0)
        path = waited if waited else _latest_downloaded_path(prefix)
    if os.path.getsize(path) <= 0:
        raise ValueError("Il file audio scaricato è vuoto.")
    if os.path.getsize(path) > EFFECTIVE_MAX_UPLOAD_BYTES:
        if API_BASE_URL.startswith("https://api.telegram.org"):
            raise ValueError(
                "L'audio supera il limite upload dei server ufficiali. "
                "Per inviare file grandi (fino a ~2GB) configura un Local Bot API Server (API_BASE_URL)."
            )
        raise ValueError("L'audio scaricato supera 2GB.")
    return path


def _send_with_retry(fn, *args, **kwargs):
    def is_transient(exc: Exception) -> bool:
        if isinstance(
            exc,
            (
                requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ReadTimeout,
            ),
        ):
            return True
        msg = str(exc)
        return any(
            s in msg
            for s in [
                "HTTPSConnectionPool",
                "SSLEOFError",
                "EOF occurred in violation of protocol",
                "Read timed out",
                "Connection reset",
                "RemoteDisconnected",
                "Bad Gateway",
                "Gateway Timeout",
                "502",
                "504",
            ]
        )

    last_exc: Optional[Exception] = None
    for attempt in range(1, 6):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            if not is_transient(e) or attempt == 5:
                raise
            if isinstance(e, ChatUnreachable):
                raise
            last_exc = e
            time.sleep(min(10, attempt * 2))
    if last_exc:
        raise last_exc


def _media_tags(title: str, performer: str, source_url: str) -> dict:
    note = BITCOIN_CHANNEL
    sponsors = storage.list_sponsors(DB_PATH)
    if sponsors:
        note += " — Consigliati: " + ", ".join(sponsors)
    if source_url:
        note += f" — {source_url}"

    tags = {"title": title, "album": BITCOIN_CHANNEL, "comment": note, "publisher": BITCOIN_CHANNEL}
    if performer:
        tags["artist"] = performer
        tags["album_artist"] = BITCOIN_CHANNEL
    return tags


def _tag_media(path: str, *, title: str, performer: str = "", source_url: str = "") -> str:
    """Canale e sponsor finiscono nei tag: restano attaccati al file anche fuori da Telegram."""
    ext = os.path.splitext(path)[1].lower()
    tagged = f"{os.path.splitext(path)[0]}_tagged{ext}"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-map", "0", "-c", "copy"]
    if ext in (".mp4", ".m4a"):
        # Sposta l'indice in testa: serve anche a far partire l'anteprima senza scaricare tutto.
        cmd += ["-movflags", "+faststart"]
    for key, value in _media_tags(title, performer, source_url).items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd.append(tagged)

    try:
        subprocess.run(cmd, check=True, timeout=60 * 20)
        if os.path.getsize(tagged) > 0:
            os.replace(tagged, path)
    except Exception as e:
        print(f"Tag non scritti su {os.path.basename(path)}: {e}")
        try:
            os.remove(tagged)
        except OSError:
            pass
    return path


def _reachable_thumbnail(meta: dict, yt_id: str) -> str:
    # yt-dlp's first pick can be a localised cover (vi_lc/..._en-US.jpg) that YouTube answers with 404.
    candidates = [meta.get("thumbnail")] + [t.get("url") for t in reversed(meta.get("thumbnails") or [])][:8]
    candidates = list(dict.fromkeys(c for c in candidates if c))
    candidates.sort(key=lambda u: not urlsplit(u).path.endswith(".jpg"))
    candidates.append(f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg")
    for url in candidates:
        try:
            if requests.head(url, timeout=10, allow_redirects=True).ok:
                return url
        except requests.RequestException:
            pass
    return candidates[0]


def _prepare_thumbnail(thumb_url: str, yt_id: str) -> Optional[str]:
    """Miniatura per sendVideo/sendAudio: Telegram la vuole jpeg, max 320px e sotto i 200KB."""
    if not thumb_url:
        return None
    raw_path = os.path.join(DOWNLOAD_DIR, f"{yt_id}_thumb.jpg")
    small_path = os.path.join(DOWNLOAD_DIR, f"{yt_id}_thumb_small.jpg")
    try:
        if not os.path.exists(raw_path) or os.path.getsize(raw_path) <= 0:
            r = requests.get(thumb_url, timeout=30)
            r.raise_for_status()
            if not r.content:
                return None
            with open(raw_path, "wb") as f:
                f.write(r.content)

        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", raw_path,
             "-vf", "scale=320:-2", "-q:v", "6", small_path],
            check=True, timeout=60,
        )
        if os.path.getsize(small_path) < 200 * 1024:
            return small_path
    except Exception as e:
        print(f"Miniatura non preparata: {e}")
    return None


def _full_thumbnail(yt_id: str) -> Optional[str]:
    # The downloaded cover is often a webp under a .jpg name: by path it must already be a real jpeg.
    raw_path = os.path.join(DOWNLOAD_DIR, f"{yt_id}_thumb.jpg")
    full_path = os.path.join(DOWNLOAD_DIR, f"{yt_id}_thumb_full.jpg")
    if not os.path.exists(raw_path):
        return None
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw_path, "-q:v", "3", full_path],
                       check=True, timeout=60)
        return full_path if os.path.getsize(full_path) > 0 else None
    except Exception as e:
        print(f"Copertina non convertita: {e}")
        return None


def _send_video_or_document(
    chat_id: int,
    file_path: str,
    caption: str,
    *,
    title: str = "video",
    thumb_path: Optional[str] = None,
    duration: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    source_url: str = "",
    source_name: str = "",
):
    caption = _media_caption(caption, for_chat=chat_id, source_url=source_url, source_name=source_name)
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File non trovato: {file_path}")
    size = os.path.getsize(file_path)
    if size <= 0:
        raise ValueError(f"File video vuoto: {file_path}")

    # Usiamo richieste HTTP dirette per avere controllo completo sull'upload.
    last_exc: Optional[Exception] = None
    for attempt in range(1, 6):
        try:
            return _tg_send_video_file(
                chat_id, file_path, caption,
                title=title, thumb_path=thumb_path,
                duration=duration, width=width, height=height,
            )
        except Exception as e:
            if isinstance(e, ChatUnreachable):
                raise
            last_exc = e
            # Se Telegram dice che il file è vuoto, come fallback prova come documento.
            if "file must be non-empty" in str(e):
                break
            if attempt == 5:
                break
            time.sleep(min(10, attempt * 2))

    for attempt in range(1, 6):
        try:
            return _tg_send_document_file(chat_id, file_path, caption, title)
        except Exception as e:
            if isinstance(e, ChatUnreachable):
                raise
            last_exc = e
            if attempt == 5:
                break
            time.sleep(min(10, attempt * 2))

    if last_exc:
        raise last_exc


def _send_audio(
    chat_id: int,
    file_path: str,
    caption: str,
    title: str,
    *,
    thumb_path: Optional[str] = None,
    duration: Optional[int] = None,
    performer: Optional[str] = None,
    source_url: str = "",
    source_name: str = "",
):
    caption = _media_caption(caption, for_chat=chat_id, source_url=source_url, source_name=source_name)
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File non trovato: {file_path}")
    size = os.path.getsize(file_path)
    if size <= 0:
        raise ValueError(f"File audio vuoto: {file_path}")

    last_exc: Optional[Exception] = None
    for attempt in range(1, 6):
        try:
            return _tg_send_audio_file(
                chat_id, file_path, caption, title,
                thumb_path=thumb_path, duration=duration, performer=performer,
            )
        except Exception as e:
            if isinstance(e, ChatUnreachable):
                raise
            last_exc = e
            if attempt == 5:
                break
            time.sleep(min(10, attempt * 2))
    if last_exc:
        raise last_exc


def _send_thumbnail(chat_id: int, thumb_url: str, caption: str, yt_id: str, title: str = "",
                    source_url: str = "", source_name: str = ""):
    caption = _media_caption(caption, for_chat=chat_id, source_url=source_url, source_name=source_name)
    # Prova 1: lascia che Telegram scarichi l'URL (più veloce).
    try:
        return _tg_send_photo(chat_id, thumb_url, caption)
    except Exception as e:
        msg = str(e)
        # Se Telegram non riesce a fetchare l'URL (o riceve 0 byte), fallback: scarichiamo noi.
        if "file must be non-empty" not in msg and "failed to get HTTP URL content" not in msg:
            raise

    r = requests.get(thumb_url, timeout=30)
    r.raise_for_status()
    content = r.content or b""
    if len(content) == 0:
        raise ValueError("Thumbnail scaricata vuota.")
    thumb_path = os.path.join(DOWNLOAD_DIR, f"{yt_id}_thumb.jpg")
    with open(thumb_path, "wb") as f:
        f.write(content)
    last_exc: Optional[Exception] = None
    for attempt in range(1, 6):
        try:
            msg = _tg_send_photo_file(chat_id, thumb_path, caption, title)
            return msg, thumb_path
        except Exception as e:
            if isinstance(e, ChatUnreachable):
                raise
            last_exc = e
            if attempt == 5:
                break
            time.sleep(min(10, attempt * 2))
    if last_exc:
        raise last_exc


DESCRIPTION_MAX = 3000


_UNTITLED_RE = re.compile(r"^(?:(?:Video|Post) by \S+|TikTok \d+)$")


def _rich_bundle_html(title: str, source_url: str, kinds: list[str], for_chat: Any,
                      source_name: str = "", description: str = "") -> str:
    # The video plays right away; the audio stays folded, one tap away.
    tags = {"photo": '<img src="tg://photo?id=photo">',
            "video": '<video src="tg://video?id=video"></video>',
            "audio": '<details><summary>🎵 Audio</summary><audio src="tg://audio?id=audio"></audio></details>'}
    description = description.strip()
    core = " ".join(title.split()).rstrip("…").rstrip()
    # TikTok and Instagram posts have no title: yt-dlp makes one from the caption, or "Video by <user>".
    untitled = (bool(_UNTITLED_RE.match(title)) or bool(core and " ".join(description.split()).startswith(core))
                or bool(re.search(r"(?://|\.)(?:tiktok|instagram)\.com/", source_url or "")))
    caption = description
    if untitled and not caption and not _UNTITLED_RE.match(title):
        caption = title
    if len(caption) > DESCRIPTION_MAX:
        caption = caption[:DESCRIPTION_MAX].rstrip() + "…"
    body = html.escape(caption).replace("\n", "<br>")
    if untitled:
        # Nothing to announce above the post: the video first, its caption under it as on the app.
        parts = []
        if body:
            tags["description"] = f"<p>{body}</p>"
    else:
        parts = [f"<p><b>{html.escape(title)}</b></p>"]
        if body:
            tags["description"] = f"<details><summary>📝 Descrizione</summary><p>{body}</p></details>"
    # The description belongs to the picture: right under the video (or the cover), before the audio.
    order = [k for k in ("photo", "video") if k in kinds] + ["description"] + [k for k in kinds if k == "audio"]
    parts += [tags[k] for k in order if k in tags]
    if source_url:
        parts.append(f"<p>{_source_html(source_url, source_name)}</p>")
    for chunk in _sponsor_tail(for_chat).split("\n\n"):
        if chunk:
            parts.append("<p>" + html.escape(chunk).replace("\n", "<br>") + "</p>")
    return "".join(parts)


def _send_rich_bundle(chat_id: int, *, title: str, source_url: str, source_name: str = "",
                      description: str = "", photo: Optional[dict] = None, video: Optional[dict] = None,
                      audio: Optional[dict] = None) -> Optional[dict]:
    """Preview, video and audio in one rich message, so the sponsor block appears once.

    Each item is an InputMedia without its type: "media" is a file_id; "path", "filename" and a
    "thumbnail" path stand for a local file. None means: send them as separate messages instead.
    """
    # The video shows its own first frame: a cover above it would only repeat it.
    if video:
        photo = None
    items = {k: v for k, v in (("photo", photo), ("video", video), ("audio", audio)) if v}
    if len(items) < 2:
        return None
    # Local files only go by path (file://): without the local server they would need a multipart upload.
    if not LOCAL_FILES and any("path" in v for v in items.values()):
        return None

    link_dir = tempfile.mkdtemp(prefix="rich_", dir=DOWNLOAD_DIR)
    os.chmod(link_dir, 0o755)

    def by_path(path: str, name: str) -> str:
        # The server names the file after the path: the link gives it the name the phone proposes when saving.
        linked = os.path.join(os.path.abspath(link_dir), name)
        # When the mp3 conversion fails the audio keeps the video's extension, hence the video's name too.
        stem, ext = os.path.splitext(linked)
        n = 1
        while os.path.exists(linked):
            n += 1
            linked = f"{stem} ({n}){ext}"
        os.link(path, linked)
        return f"file://{linked}"

    try:
        media = []
        for kind, item in items.items():
            item = {k: v for k, v in item.items() if v is not None}
            path, filename = item.pop("path", None), item.pop("filename", None)
            if path:
                item["media"] = by_path(path, filename or os.path.basename(path))
            if item.get("thumbnail"):
                item["thumbnail"] = by_path(item["thumbnail"], f"{kind}_thumb.jpg")
            media.append({"id": kind, "media": {"type": kind, **item}})
        rich = {"html": _rich_bundle_html(title, source_url, list(items), chat_id, source_name, description), "media": media}
        return _send_with_retry(_tg_post, "sendRichMessage",
                                {"chat_id": str(chat_id), "rich_message": json.dumps(rich)}, timeout_s=60 * 20)
    except Exception as e:
        print(f"Messaggio unico non inviato, passo ai messaggi separati: {e}")
        return None
    finally:
        shutil.rmtree(link_dir, ignore_errors=True)


def _rich_bundle_order(chat_id: int, *, title: str, source_url: str, source_name: str = "",
                       description: str = "", photo: Optional[dict] = None, video: Optional[dict] = None,
                       audio: Optional[dict] = None) -> Optional[dict]:
    """_send_rich_bundle's message for a helper to send: "remote" names a file the helper downloads itself."""
    if video:
        photo = None
    items = {k: v for k, v in (("photo", photo), ("video", video), ("audio", audio)) if v}
    if len(items) < 2:
        return None
    files, media = {}, []

    def attach(name: str, path: str, filename: str) -> str:
        # Covers and thumbnails are small: they travel inside the order.
        with open(path, "rb") as f:
            files[name] = {"b64": base64.b64encode(f.read()).decode(), "filename": filename}
        return f"attach://{name}"

    for kind, item in items.items():
        item = {k: v for k, v in item.items() if v is not None}
        on_helper, path, filename = item.pop("remote", None), item.pop("path", None), item.pop("filename", None)
        if on_helper:
            files[kind] = {"worker_file": on_helper, "filename": filename}
            item["media"] = f"attach://{kind}"
        else:
            item["media"] = attach(kind, path, filename or os.path.basename(path))
        if item.get("thumbnail"):
            item["thumbnail"] = attach(f"{kind}_thumb", item["thumbnail"], f"{kind}_thumb.jpg")
        media.append({"id": kind, "media": {"type": kind, **item}})
    rich = {"html": _rich_bundle_html(title, source_url, list(items), chat_id, source_name, description), "media": media}
    data = {"chat_id": str(chat_id), "rich_message": json.dumps(rich)}
    target = getattr(_topic, "value", None)
    if target and str(chat_id) == str(target[0]):
        data["message_thread_id"] = str(target[1])
    if str(chat_id) in _plain_emoji_chats:
        data = _without_custom_emoji(data)
    return {"method": "sendRichMessage", "data": data, "files": files}


def _delegate(task: "DownloadTask", *, yt_id: str, title: str, source_url: str, source_name: str,
              info: dict, dub_lang: Optional[str], show: dict) -> Optional[dict]:
    """A helper downloads, converts and sends the whole thing; None: none is free or it failed, the Pi does it."""
    chat_id = task.message.chat.id
    if not coordinator or not coordinator.idle_workers() or str(chat_id) in _unreachable_chats:
        return None
    thumb = _prepare_thumbnail(_reachable_thumbnail(info, yt_id), yt_id)
    cover = _full_thumbnail(yt_id) if show["thumb"] else None
    stem = _safe_filename(title)
    duration = int(info.get("duration") or 0) or None
    performer = info.get("channel") or info.get("uploader") or None
    order = _rich_bundle_order(
        chat_id, title=title, source_url=source_url, source_name=source_name,
        description=info.get("description") or "",
        photo={"path": cover} if cover else None,
        video={"remote": "video", "filename": f"{stem}.mp4", "thumbnail": thumb, "duration": duration,
               "supports_streaming": True} if task.mode in ["V", "B"] else None,
        audio={"remote": "audio", "filename": f"{stem}.mp3", "thumbnail": thumb, "title": title,
               "duration": duration, "performer": performer[:64] if performer else None}
        if task.mode in ["A", "B"] else None,
    )
    if not order:
        return None
    job = coordinator.start({"url": task.url, "yt_id": yt_id, "mode": task.mode, "dub_lang": dub_lang,
                             "title": title, "max_bytes": EFFECTIVE_MAX_UPLOAD_BYTES, "order": order,
                             # The sponsors are in the Pi's database: the helper writes the tags it is given.
                             "tags": _media_tags(title, performer or "", task.url),
                             "impersonate": bool(getattr(_impersonate, "on", False))})
    if not job:
        return None

    def show_progress(j: remote.Job) -> None:
        if task.board:
            task.board.set(task.url, f"{j.worker}: {j.status()}", label=title)

    show_progress(job)
    try:
        return job.wait(show_progress)
    finally:
        coordinator.close(job)
        if not job.result and task.board:
            task.board.set(task.url, "lo riprendo io", label=title)


def _rich_file_ids(result: dict) -> dict:
    ids = {}
    blocks = list((result.get("rich_message") or {}).get("blocks") or [])
    while blocks:
        block = blocks.pop()
        blocks += block.get("blocks") or []
        obj = block.get(block.get("type"))
        if isinstance(obj, list) and obj:
            obj = obj[-1]
        if isinstance(obj, dict) and obj.get("file_id"):
            ids[block["type"]] = obj["file_id"]
    return ids


def main_menu_keyboard(user_id: Optional[int] = None):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("➕ Nuova Iscrizione"), types.KeyboardButton("📥 Le mie Iscrizioni"))
    kb.add(types.KeyboardButton("📊 Report Statistiche"), types.KeyboardButton("📣 Broadcast"))
    kb.add(types.KeyboardButton("⚙️ Impostazioni"))
    if user_id == ADMIN_USER_ID:
        kb.add(types.KeyboardButton("💼 Sponsor"))
    elif not _is_ad_free(user_id):
        kb.add(types.KeyboardButton("🚫 Togli la pubblicità"))
    return kb


def _sats(n: int) -> str:
    return f"{n:,}".replace(",", ".")


@bot.message_handler(commands=["adfree"])
def handle_ad_free_offer(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    if _is_ad_free(message.chat.id):
        bot.reply_to(message, "Hai già la versione senza pubblicità. Grazie!")
        return

    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Ho pagato", callback_data="af:paid"))
    bot.send_message(
        message.chat.id,
        f"🚫 Niente più «{SPONSOR_HEADER}» nei messaggi del bot.\n\n"
        f"Costo: {_sats(AD_FREE_PRICE_SATS)} sats una tantum, per sempre.\n"
        f"Paga {AD_FREE_PAYEE} e poi tocca il pulsante qui sotto: "
        "ricevo la tua richiesta e sblocco appena confermo il pagamento.",
        reply_markup=kb,
        reply_to_message_id=_get_msg_id(message),
    )


CHAT_MEDIA_LABELS = {
    "thumb": "🖼 Anteprima", "articles": "📰 Articoli",
}


def _settings_view(chat_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    # One panel for private chats and groups alike: in a group the settings belong to the group.
    current = storage.get_audio_lang(DB_PATH, chat_id)
    show = storage.get_chat_settings(DB_PATH, chat_id)
    kb = types.InlineKeyboardMarkup(row_width=2)
    choices = [("orig", "🌐 Originale")] + list(AUDIO_LANGS.items())
    kb.add(*[
        types.InlineKeyboardButton(
            ("✅ " if (code == "orig" and current is None) or code == current else "") + label,
            callback_data=f"cfg:lang:{code}",
        )
        for code, label in choices
    ])
    kb.add(*[
        types.InlineKeyboardButton(("✅ " if show[key] else "❌ ") + label, callback_data=f"cfg:media:{key}")
        for key, label in CHAT_MEDIA_LABELS.items()
    ])
    current_label = AUDIO_LANGS.get(current, "🌐 Originale") if current else "🌐 Originale"
    is_group = chat_id < 0
    text = (
        f"⚙️ Impostazioni{' del gruppo' if is_group else ''}\n\n"
        f"🎧 Lingua dell'audio: {current_label}\n"
        "Molti video YouTube hanno anche tracce doppiate. Se il video non ha la lingua scelta, "
        "arriva quella originale.\n\n"
        f"📦 Cosa {'invio qui' if is_group else 'ricevi'}: tocca per accendere o spegnere."
        + ("\n\nPossono cambiarle solo gli amministratori." if is_group else "")
    )
    return text, kb


def _is_chat_admin(chat_id: int, user_id: int) -> bool:
    if user_id == ADMIN_USER_ID:
        return True
    try:
        return bot.get_chat_member(chat_id, user_id).status in ("creator", "administrator")
    except Exception:
        return False


@bot.message_handler(commands=["config", "impostazioni"])
@bot.message_handler(func=lambda m: m.text == "⚙️ Impostazioni")
def handle_settings(message: types.Message) -> None:
    if message.chat.type != "private":
        # In a channel, or from an anonymous admin, the chat itself is the sender: only its admins can do that.
        by_chat = message.sender_chat is not None and message.sender_chat.id == message.chat.id
        if by_chat or (message.from_user and _is_chat_admin(message.chat.id, message.from_user.id)):
            text, kb = _settings_view(message.chat.id)
            bot.send_message(message.chat.id, text, reply_markup=kb)
        return
    if not _ensure_authorized(message):
        return
    text, kb = _settings_view(message.chat.id)
    bot.send_message(message.chat.id, text, reply_markup=kb)


# "gcfg:" is what the group panels sent before language and media shared one panel.
@bot.callback_query_handler(func=lambda c: (c.data or "").startswith(("cfg:", "gcfg:")))
def handle_settings_callbacks(call: types.CallbackQuery) -> None:
    parts = (call.data or "").split(":")
    if parts[0] == "gcfg":
        parts = ["cfg", "media"] + parts[1:]
    chat_id = call.message.chat.id
    valid = len(parts) == 3 and (
        (parts[1] == "lang" and (parts[2] == "orig" or parts[2] in AUDIO_LANGS))
        or (parts[1] == "media" and parts[2] in CHAT_MEDIA_LABELS)
    )
    if not valid:
        bot.answer_callback_query(call.id)
        return
    if call.message.chat.type != "private" and not _is_chat_admin(chat_id, call.from_user.id):
        bot.answer_callback_query(call.id, "Solo gli amministratori possono cambiarlo.")
        return
    if parts[1] == "lang":
        storage.set_audio_lang(DB_PATH, chat_id, None if parts[2] == "orig" else parts[2])
    else:
        storage.toggle_chat_setting(DB_PATH, chat_id, parts[2])
    bot.answer_callback_query(call.id, "Salvato")
    text, kb = _settings_view(chat_id)
    try:
        bot.edit_message_text(text, chat_id, call.message.message_id, reply_markup=kb)
    except Exception:
        pass  # same choice as before: Telegram rejects an identical message


@bot.message_handler(func=lambda m: m.text == "🚫 Togli la pubblicità")
def handle_btn_ad_free(message: types.Message) -> None:
    handle_ad_free_offer(message)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("af:"))
def handle_ad_free_callbacks(call: types.CallbackQuery) -> None:
    try:
        parts = (call.data or "").split(":")
        action = parts[1]

        if action == "paid":
            user = call.from_user
            bot.answer_callback_query(call.id, "Richiesta inviata, ti avviso appena confermo.")
            try:
                bot.edit_message_text(
                    "⏳ Richiesta inviata. Ti avviso appena il pagamento è confermato.",
                    call.message.chat.id,
                    call.message.message_id,
                )
            except Exception:
                pass

            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("✅ Confermo", callback_data=f"af:ok:{user.id}"),
                types.InlineKeyboardButton("❌ Non risulta", callback_data=f"af:no:{user.id}"),
            )
            bot.send_message(
                ADMIN_USER_ID,
                f"💸 {_user_label(user)} dice di aver pagato "
                f"{_sats(AD_FREE_PRICE_SATS)} sats per togliere la pubblicità.\nHai ricevuto?",
                reply_markup=kb,
            )
            return

        if call.from_user.id != ADMIN_USER_ID:
            bot.answer_callback_query(call.id, "Non autorizzato.")
            return

        target_id = int(parts[2])
        if action == "ok":
            username = ""
            try:
                username = bot.get_chat(target_id).username or ""
            except Exception:
                pass
            storage.grant_ad_free(DB_PATH, target_id, username)
            bot.answer_callback_query(call.id, "Sbloccato.")
            _edit_or_ignore(call, f"✅ Pubblicità tolta a {target_id}.")
            try:
                bot.send_message(
                    target_id,
                    "✅ Pagamento confermato: niente più pubblicità nei messaggi del bot. Grazie!",
                    reply_markup=main_menu_keyboard(target_id),
                )
            except Exception:
                pass
            return

        if action == "no":
            bot.answer_callback_query(call.id, "Rifiutato.")
            _edit_or_ignore(call, f"❌ Pagamento non confermato per {target_id}.")
            try:
                bot.send_message(target_id, f"❌ Non risulta il pagamento. Scrivi a {AD_FREE_PAYEE}.")
            except Exception:
                pass
            return

        bot.answer_callback_query(call.id, "Azione non valida.")
    except Exception as e:
        try:
            bot.answer_callback_query(call.id, f"Errore: {e}")
        except Exception:
            pass


def _edit_or_ignore(call: types.CallbackQuery, text: str) -> None:
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id)
    except Exception:
        pass


@bot.message_handler(commands=["adfree_add", "adfree_remove", "adfree_list"])
def handle_ad_free_admin(message: types.Message) -> None:
    if not _is_admin(message):
        return

    parts = (message.text or "").split()
    command = parts[0].split("@")[0].lstrip("/")

    if command == "adfree_list":
        rows = storage.list_ad_free(DB_PATH)
        if not rows:
            bot.reply_to(message, "Nessuno ha ancora tolto la pubblicità.")
            return
        lines = "\n".join(
            f"- {uid}" + (f" (@{uname})" if uname else "") + f" dal {_fmt_day(ts)}"
            for uid, uname, ts in rows
        )
        bot.reply_to(message, f"Senza pubblicità:\n{lines}")
        return

    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        bot.reply_to(message, f"Uso: /{command} USER_ID (lo trovi in /report o nella richiesta)")
        return

    target_id = int(parts[1])
    if command == "adfree_add":
        storage.grant_ad_free(DB_PATH, target_id)
        bot.reply_to(message, f"✅ Pubblicità tolta a {target_id}.")
    else:
        removed = storage.revoke_ad_free(DB_PATH, target_id)
        bot.reply_to(message, f"Pubblicità riattivata per {target_id}." if removed else "Non era sbloccato.")

HELP_TEXT = (
    "ℹ️ Cosa so fare\n\n"
    "🎬 Video e audio\n"
    "Mandami un link da YouTube, TikTok, Instagram, Facebook, X, Reddit, Pinterest, LinkedIn e molti altri siti, "
    "o una canzone da Suno: ti mando video e audio nella qualità migliore che Telegram accetta. "
    "Se il video è già in archivio arriva subito, senza domande. Un post di X senza video arriva come testo e foto. "
    "Più link nello stesso messaggio vengono presi tutti.\n\n"
    "📰 Articoli\n"
    "Mandami il link di un articolo: lo trasformo in una pagina Telegraph pulita, senza pubblicità "
    "né tracker, da leggere direttamente in Telegram. Gli altri link (negozi, link accorciati…) "
    "te li restituisco senza tracciamento, mostrando dove portano davvero.\n\n"
    "🔔 Iscrizioni ai canali YouTube\n"
    "/sub link del canale: ricevi in automatico ogni video nuovo\n"
    "/mysubs: le tue iscrizioni\n"
    "/unsub link del canale: togli un'iscrizione\n\n"
    "⚙️ /impostazioni\n"
    "La lingua dell'audio (originale, italiano, inglese, spagnolo o francese, se il video ha il doppiaggio) "
    "e cosa ricevere oltre a video e audio: anteprima, articoli.\n\n"
    "👥 Gruppi e canali\n"
    "Aggiungimi come amministratore: scarico ogni link pubblicato, senza domande e senza messaggi di errore. "
    "Gli amministratori scelgono lingua e cosa inviare con /impostazioni.\n\n"
    "🚫 /adfree\n"
    "Togli la pubblicità per sempre: i tuoi download passano anche davanti nella coda.\n\n"
    "I video nuovi sono al massimo 3 all'ora; quelli già in archivio non contano."
)


@bot.message_handler(commands=["start"])
def handle_start(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    bot.send_message(
        message.chat.id,
        _append_sponsor(
            "👋 Mandami un link: se è un video te lo scarico, se è un articolo lo trasformo in una pagina "
            "pulita, senza pubblicità né tracker.\n\n"
            "Scrivi /help per vedere tutto quello che so fare.",
            limit=TEXT_LIMIT,
            for_chat=message.chat.id,
        ),
        reply_markup=main_menu_keyboard(message.from_user.id),
        reply_to_message_id=_get_msg_id(message)
    )


@bot.message_handler(commands=["help", "aiuto"])
def handle_help(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    private = message.chat.type == "private"
    bot.send_message(
        message.chat.id,
        _append_sponsor(HELP_TEXT, limit=TEXT_LIMIT, for_chat=message.chat.id),
        # The reply keyboard is personal: in a group it would pop up for everyone.
        reply_markup=main_menu_keyboard(message.from_user.id) if private else None,
        reply_to_message_id=_get_msg_id(message),
    )


def _publish_commands() -> None:
    # Set from the code so every bot running it (the old one and @OrtixifyBot) shows the same menu.
    private = [
        ("start", "Inizia"),
        ("help", "Tutto quello che so fare"),
        ("impostazioni", "Lingua dell'audio e cosa ricevere"),
        ("sub", "Iscriviti a un canale YouTube"),
        ("mysubs", "Le tue iscrizioni"),
        ("unsub", "Togli un'iscrizione"),
        ("adfree", "Togli la pubblicità"),
    ]
    groups = [("help", "Tutto quello che so fare"), ("impostazioni", "Cosa invio qui (solo amministratori)")]
    try:
        for commands, scope in (
            (private, types.BotCommandScopeDefault()),
            (private, types.BotCommandScopeAllPrivateChats()),
            (groups, types.BotCommandScopeAllGroupChats()),
        ):
            bot.set_my_commands([types.BotCommand(c, d) for c, d in commands], scope=scope)
    except Exception as e:
        print(f"Menu dei comandi non aggiornato: {e}")


@bot.message_handler(func=lambda m: m.text == "➕ Nuova Iscrizione")
def handle_btn_new_sub(message: types.Message) -> None:
    if not _ensure_authorized(message): return
    msg = bot.reply_to(message, _append_sponsor("Incolla il link di un canale YouTube, oppure di un sito o di un suo articolo: "
                                               "il feed RSS lo trovo io.\nPer portare tutti i feed da un'altra app (es. Feeder), mandami il suo "
                                               "file OPML esportato.\n(Oppure invia /annulla per annullare):",
                                               limit=TEXT_LIMIT, for_chat=message.chat.id), reply_markup=types.ForceReply())
    bot.register_next_step_handler(msg, process_new_sub)

def process_new_sub(message: types.Message) -> None:
    if message.document:
        handle_opml(message)
        return
    if not message.text or message.text.lower() == "/annulla":
        bot.reply_to(message, "Operazione annullata.", reply_markup=main_menu_keyboard(message.from_user.id))
        return
    links = _links_for(message)
    if not links:
        bot.reply_to(message, "Formato URL non valido.", reply_markup=main_menu_keyboard(message.from_user.id))
        return
    message.text = f"/sub {links[0]}"
    handle_sub(message)

@bot.message_handler(func=lambda m: m.text == "📥 Le mie Iscrizioni")
def handle_btn_mysubs(message: types.Message) -> None:
    handle_mysubs(message)

@bot.message_handler(func=lambda m: m.text == "📊 Report Statistiche")
def handle_btn_report(message: types.Message) -> None:
    handle_report(message)
    
@bot.message_handler(func=lambda m: m.text == "📣 Broadcast")
def handle_btn_broadcast_init(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        bot.reply_to(message, _append_sponsor("Non sei autorizzato.", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return
    bot.reply_to(message, _append_sponsor("Invia il comando `/broadcast Il_tuo_messaggio_qui` per inoltrarlo a tutti.", limit=TEXT_LIMIT, for_chat=message.chat.id))


REPORT_PERIODS = {"1": "Oggi", "7": "7 giorni", "30": "30 giorni", "0": "Sempre"}
REPORT_PLACES = {"private": "👤 Privato", "group": "👥 Gruppi", "channel": "📢 Canali", "unknown": "❔ Senza dettaglio"}


def _report_view(period: str) -> tuple[str, types.InlineKeyboardMarkup]:
    if period == "1":
        since = int(time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)))
    else:
        since = int(time.time()) - int(period) * 86400 if period != "0" else 0
    st = storage.get_dashboard_stats(DB_PATH, since)
    pct = lambda n, d: f"{round(100 * n / d)}%" if d else "–"

    lines = [
        f"📊 <b>Statistiche · {REPORT_PERIODS[period]}</b>",
        "",
        "<b>Utenti</b>",
        f"Attivi nel periodo: {st['users_active']}",
        f"Conosciuti in totale: {st['users_known']}",
        f"Che pagano: {st['users_paying']}",
        "",
        "<b>Download</b>",
        f"Totali: {st['downloads']} ({st['distinct_videos']} video diversi)",
        f"Dalla cache: {st['from_cache']} ({pct(st['from_cache'], st['downloads'])})",
    ]
    for place, label in REPORT_PLACES.items():
        if place in st["by_place"]:
            downloads, chats = st["by_place"][place]
            where = f" in {chats} chat" if place in ("group", "channel") else ""
            lines.append(f"{label}: {downloads}{where}")
    lines += [
        "",
        "<b>Archivio e iscrizioni</b>",
        f"Video in cache: {st['cached_videos']}",
        f"Iscrizioni: {st['subscriptions']} a {st['subscribed_channels']} canali",
    ]
    if st["top_videos"]:
        lines += ["", "<b>Più scaricati</b>"]
        lines += [f"{n}× {html.escape((title or 'Video')[:60], quote=False)}" for title, n in st["top_videos"]]
    if st["top_requesters"]:
        lines += ["", "<b>Chi scarica di più</b>"]
        for uid, first_name, username, n in st["top_requesters"]:
            who = f"@{username}" if username else (first_name or ("canale " if uid < 0 else "id ") + str(uid))
            lines.append(f"{n}× {html.escape(who, quote=False)}")

    kb = types.InlineKeyboardMarkup(row_width=4)
    kb.add(*[
        types.InlineKeyboardButton(("• " if key == period else "") + label, callback_data=f"rep:{key}")
        for key, label in REPORT_PERIODS.items()
    ])
    return "\n".join(lines), kb


def _log_error(kind: str, url: str, error: Exception, chat_type: str = "") -> None:
    # Kept to be worked through later: most of these never reach anyone, groups fail silently.
    try:
        storage.log_error(DB_PATH, kind, url, str(error).removeprefix("ERROR: "), chat_type)
    except Exception as e:
        print(f"Errore non registrato: {e}")


@bot.message_handler(commands=["errori"])
def handle_errors(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        return
    rows = storage.recent_errors(DB_PATH)
    if not rows:
        bot.reply_to(message, "Nessun errore registrato.")
        return
    lines = [
        f"<b>{kind}</b> ×{count} · {time.strftime('%d/%m %H:%M', time.localtime(last))}"
        f"{' · ' + chat_type if chat_type else ''}\n{html.escape(url[:120], quote=False)}\n<i>{html.escape(err[:200], quote=False)}</i>"
        for kind, url, err, chat_type, count, last in rows
    ]
    bot.send_message(message.chat.id, "\n\n".join(lines)[:TEXT_LIMIT], parse_mode="HTML", disable_web_page_preview=True)


def _utf16_slice(text: str, start: int, end: Optional[int] = None) -> str:
    # Telegram entity offsets count UTF-16 code units, and an emoji is two of them.
    raw = text.encode("utf-16-le")
    return raw[start * 2:None if end is None else end * 2].decode("utf-16-le")


@bot.message_handler(commands=["aiutanti"])
def handle_workers(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        return
    if not coordinator:
        bot.reply_to(message, "Aiutanti spenti: manca WORKER_TOKEN nel .env del Pi.")
        return
    lines = [f"🟢 {n}: libero" for n in coordinator.idle_workers()]
    lines += [f"⏬ {n}: {u}" for n, u in coordinator.busy_workers().items()]
    done = ", ".join(f"{n} {c}" for n, c in coordinator.done_by.items()) or "nessuno"
    back = ", ".join(f"{n} {c}" for n, c in coordinator.taken_back.items()) or "nessuno"
    bot.reply_to(message, "\n".join(lines or ["Nessun aiutante collegato."])
                 + f"\n\nInviati dagli aiutanti dall'avvio: {done}\nRipresi dal Pi: {back}",
                 disable_web_page_preview=True)


@bot.message_handler(commands=["emoji"])
def handle_emoji(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        return
    text = message.text or ""
    names = {n.lower(): n for n in _PLATFORMS.values()}
    pairs, last = [], len(text.split(maxsplit=1)[0].encode("utf-16-le")) // 2
    for ent in message.entities or []:
        if ent.type != "custom_emoji":
            continue
        words = re.findall(r"\w+", _utf16_slice(text, last, ent.offset))
        last = ent.offset + ent.length
        if not words or words[-1].lower() not in names:
            bot.reply_to(message, f"Prima di ogni emoji scrivi la piattaforma ({', '.join(sorted(names.values()))}).")
            return
        pairs.append((names[words[-1].lower()], ent.custom_emoji_id, _utf16_slice(text, ent.offset, last)))
    if not pairs:
        # "/emoji YouTube" without an emoji removes it.
        for word in re.findall(r"\w+", _utf16_slice(text, last)):
            if word.lower() in names:
                storage.set_kv(DB_PATH, f"emoji:{names[word.lower()]}", "")
                pairs.append(None)
    for pair in pairs:
        if pair:
            storage.set_kv(DB_PATH, f"emoji:{pair[0]}", f"{pair[1]} {pair[2]}")
    current = [f"{_platform_emoji(n)}{n}" for n in sorted(names.values()) if _platform_emoji(n)]
    reply = (("Emoji delle piattaforme:\n" + "\n".join(current)) if current else
             "Nessuna emoji impostata.\nUso: /emoji YouTube 🎬 Instagram 📸 (con le emoji premium); /emoji YouTube la toglie.")
    try:
        bot.send_message(message.chat.id, reply, parse_mode="HTML")
    except Exception as e:
        plain = _TG_EMOJI.sub(r"\1", reply)
        bot.send_message(message.chat.id, f"{plain}\n\n⚠️ Telegram rifiuta le emoji premium: {e}", parse_mode="HTML")


@bot.message_handler(commands=["report"])
def handle_report(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        bot.reply_to(message, _append_sponsor("Non autorizzato.", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return
    text, kb = _report_view("7")
    bot.send_message(message.chat.id, text, parse_mode="HTML", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("rep:"))
def handle_report_period(call: types.CallbackQuery) -> None:
    period = (call.data or "").split(":", 1)[1]
    if call.from_user.id != ADMIN_USER_ID or period not in REPORT_PERIODS:
        bot.answer_callback_query(call.id)
        return
    bot.answer_callback_query(call.id)
    text, kb = _report_view(period)
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass  # same period as before: Telegram rejects an identical message


@bot.message_handler(commands=["broadcast"])
def handle_broadcast(message: types.Message) -> None:
    if message.from_user.id != ADMIN_USER_ID:
        bot.reply_to(message, _append_sponsor("Non autorizzato.", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return
        
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or not raw[1].strip():
        bot.reply_to(message, _append_sponsor("Uso: /broadcast Testo del messaggio", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return
        
    msg_text = raw[1].strip()
    users = storage.get_unique_users(DB_PATH)
    success = 0
    for u in users:
        try:
            bot.send_message(u, f"📣 **Annuncio:**\n\n{msg_text}", parse_mode="Markdown")
            success += 1
        except Exception:
            pass
            
    bot.reply_to(message, _append_sponsor(f"✅ Messaggio inviato con successo a {success}/{len(users)} utenti.", limit=TEXT_LIMIT, for_chat=message.chat.id))

@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("fwd:"))
def handle_fwd_choice(call: types.CallbackQuery) -> None:
    try:
        if call.from_user.id != ADMIN_USER_ID:
            bot.answer_callback_query(call.id, "Non autorizzato.")
            return
            
        parts = call.data.split(":")
        if len(parts) != 3:
            return
        action, fwd_id = parts[1], int(parts[2])
        
        fwd_data = storage.get_pending_forward(DB_PATH, fwd_id)
        if not fwd_data:
            bot.answer_callback_query(call.id, "Approvazione già gestita o scaduta.")
            try:
                bot.delete_message(call.message.chat.id, _get_msg_id(call.message))
            except Exception:
                pass
            return
            
        chat_id, msg_ids_str = fwd_data
        msg_ids = [int(m) for m in msg_ids_str.split(",") if m]
        
        if action == "ok":
            bot.answer_callback_query(call.id, f"Pubblicato su {BITCOIN_CHANNEL}!")
            _publish_to_channel(chat_id, msg_ids)
            try:
                bot.edit_message_text(f"✅ Pubblicato su {BITCOIN_CHANNEL}.", call.message.chat.id, call.message.message_id)
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "Rifiutato.")
            try:
                bot.edit_message_text("❌ Rifiutato.", call.message.chat.id, call.message.message_id)
            except Exception:
                pass
                
        storage.delete_pending_forward(DB_PATH, fwd_id)
    except Exception as e:
        bot.answer_callback_query(call.id, f"Errore: {e}")


@bot.message_handler(commands=["sub"])
def handle_sub(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or not raw[1].strip():
        bot.send_message(message.chat.id, _append_sponsor("Uso: /sub LINK (canale YouTube o sito)", limit=TEXT_LIMIT, for_chat=message.chat.id), reply_to_message_id=_get_msg_id(message))
        return

    url = _extract_supported_url(raw[1]) or raw[1].strip()
    if not _is_youtube(url):
        _subscribe_feed(message, url if url.lower().startswith("http") else f"https://{url}")
        return
        
    title = url
    try:
        with _ydl({"quiet": True, "noplaylist": True, "extract_flat": True, "playlistend": 1}) as ydl:
            c_info = ydl.extract_info(url, download=False) or {}
        title = c_info.get("channel") or c_info.get("title") or url
        cid = c_info.get("channel_id") or (c_info.get("id") if str(c_info.get("id", "")).startswith("UC") else None)
        if cid:
            # One link per channel, whatever was pasted (@handle, ?si=..., one of its videos): no duplicates.
            url = _canonical_channel_url(cid)
            storage.set_channel_id(DB_PATH, url, cid)
        storage.update_channel_state(DB_PATH, url, channel_title=title)
    except Exception as e:
        print(f"Errore recupero titolo canale: {e}")

    if storage.add_subscription(DB_PATH, message.from_user.id, url):
        bot.send_message(message.chat.id, _append_sponsor(f"Iscrizione completata per: {title}\nRiceverai notifiche per i nuovi video.", limit=TEXT_LIMIT, for_chat=message.chat.id), reply_to_message_id=_get_msg_id(message))
    else:
        bot.send_message(message.chat.id, _append_sponsor("Sei già iscritto a questo canale.", limit=TEXT_LIMIT, for_chat=message.chat.id), reply_to_message_id=_get_msg_id(message))

def _canonical_channel_url(channel_id: str) -> str:
    return f"https://www.youtube.com/channel/{channel_id}"


def _merge_channel_links(channel_id: str, channel_urls: list[str]) -> list[str]:
    """Moves every subscription of the channel onto its canonical link; returns the links left to poll."""
    canonical = _canonical_channel_url(channel_id)
    others = [u for u in channel_urls if u != canonical]
    if not others:
        return channel_urls
    if canonical not in channel_urls:
        storage.set_channel_id(DB_PATH, canonical, channel_id)
        # The canonical link inherits a starting point, so its first poll does not re-announce anything.
        first = others[0]
        storage.update_channel_state(DB_PATH, canonical, storage.get_channel_state(DB_PATH, first),
                                     channel_title=storage.get_channel_title(DB_PATH, first))
    for url in others:
        storage.move_subscriptions(DB_PATH, url, canonical)
    return [canonical]


def _is_youtube(url: str) -> bool:
    return bool(re.search(r"(?:^|//|\.)(?:youtube\.com|youtu\.be)/", url, re.IGNORECASE))


def _add_feed(user_id: int, feed_url: str, title: str) -> bool:
    """Subscribes the user to a feed; False if already subscribed. Raises if the feed cannot be read."""
    if storage.get_channel_id(DB_PATH, feed_url) != _FEED:
        # From now on: what the feed already holds is not news.
        feed_title, entries = articles.feed_entries(feed_url)
        storage.set_channel_id(DB_PATH, feed_url, _FEED)
        storage.update_channel_state(DB_PATH, feed_url, entries[0].id if entries else "",
                                     channel_title=title or feed_title or articles.site_of(feed_url))
    return storage.add_subscription(DB_PATH, user_id, feed_url)


_YT_FEED_RE = re.compile(r"youtube\.com/feeds/videos\.xml\?channel_id=(UC[\w-]{22})")


def _telegram_file(file_id: str) -> bytes:
    info = bot.get_file(file_id)
    # The local Bot API server hands back a path on its own disk, mounted read-only here.
    if os.path.isabs(info.file_path) and os.path.exists(info.file_path):
        with open(info.file_path, "rb") as f:
            return f.read()
    return bot.download_file(info.file_path)


@bot.message_handler(content_types=["document"], func=lambda m: m.chat.type == "private" and m.document
                     and (m.document.file_name or "").lower().endswith((".opml", ".xml")))
def handle_opml(message: types.Message) -> None:
    try:
        feeds = articles.parse_opml(_telegram_file(message.document.file_id))
    except Exception as e:
        print(f"OPML non letto: {e}")
        feeds = []
    if not feeds:
        bot.reply_to(message, "In questo file non trovo feed. Mandami l'esportazione OPML del tuo lettore "
                              "(in Feeder: Impostazioni → Esporta feed).")
        return
    bot.reply_to(message, f"📥 Importo {len(feeds)} feed: ci vuole qualche minuto, ti scrivo quando ho finito.")
    threading.Thread(target=_import_feeds, args=(message, feeds), daemon=True).start()


def _import_feeds(message: types.Message, feeds: list[tuple[str, str]]) -> None:
    added, already, failed = 0, 0, []
    for url, title in feeds:
        try:
            youtube = _YT_FEED_RE.search(url)
            if youtube:
                # A channel's feed becomes an ordinary YouTube subscription: its videos get downloaded.
                channel_url = f"https://www.youtube.com/channel/{youtube.group(1)}"
                storage.update_channel_state(DB_PATH, channel_url, channel_title=title or None)
                new = storage.add_subscription(DB_PATH, message.from_user.id, channel_url)
            else:
                new = _add_feed(message.from_user.id, url, title)
            added, already = added + new, already + (not new)
        except Exception as e:
            print(f"Feed non importato ({url}): {e}")
            failed.append(title or url)
    text = f"✅ Import finito: {added} nuove iscrizioni"
    if already:
        text += f", {already} le avevi già"
    if failed:
        text += f".\n❌ Non leggibili ({len(failed)}): " + ", ".join(failed[:15]) + (" …" if len(failed) > 15 else "")
    text += "\n\nPer pubblicarle in un canale: 📥 Le mie Iscrizioni → 📢."
    bot.send_message(message.chat.id, text[:TEXT_LIMIT], disable_web_page_preview=True)


def _subscribe_feed(message: types.Message, url: str) -> None:
    reply = lambda text: bot.send_message(message.chat.id, _append_sponsor(text, limit=TEXT_LIMIT, for_chat=message.chat.id),
                                          reply_to_message_id=_get_msg_id(message), disable_web_page_preview=True)
    try:
        found = articles.discover_feed(articles.expand(url))
    except Exception as e:
        print(f"Feed non trovato per {url}: {e}")
        found = None
    if not found:
        reply("Su questo sito non trovo un feed RSS da seguire.")
        return
    feed_url, title = found
    if _add_feed(message.from_user.id, feed_url, title):
        reply(f"📰 Iscrizione completata: {title}\nTi mando i nuovi articoli appena escono.\n"
              "Per pubblicarli anche in un canale: 📥 Le mie Iscrizioni → 📢.")
    else:
        reply(f"Sei già iscritto a {title}.")


@bot.message_handler(commands=["unsub"])
def handle_unsub(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2 or not raw[1].strip():
        bot.reply_to(message, _append_sponsor("Uso: /unsub URL_CANALE_YOUTUBE", limit=TEXT_LIMIT, for_chat=message.chat.id))
        return
        
    url = raw[1].strip()
    title = storage.get_channel_title(DB_PATH, url) or url
    if storage.remove_subscription(DB_PATH, message.from_user.id, url):
        bot.send_message(message.chat.id, _append_sponsor(f"Iscrizione rimossa per: {title}", limit=TEXT_LIMIT, for_chat=message.chat.id), reply_to_message_id=_get_msg_id(message))
    else:
        bot.send_message(message.chat.id, _append_sponsor("Non risulti iscritto a questo canale.", limit=TEXT_LIMIT, for_chat=message.chat.id), reply_to_message_id=_get_msg_id(message))

@bot.message_handler(commands=["mysubs"])
def handle_mysubs(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return
    render_subs_page(message.chat.id, message.from_user.id, 0)

def _chat_label(chat: str) -> str:
    return storage.get_kv(DB_PATH, f"chat_title:{chat}") or chat


def render_subs_page(chat_id: int, user_id: int, page: int, message_id_to_edit: Optional[int] = None) -> None:
    subs = storage.get_user_subscriptions_with_titles(DB_PATH, user_id)
    if not subs:
        text = "Non hai iscrizioni. Usa ➕ Nuova Iscrizione per seguire un canale YouTube o un sito."
        if message_id_to_edit:
            bot.edit_message_text(text, chat_id, message_id_to_edit)
        else:
            bot.send_message(chat_id, text)
        return

    per_page = 5
    total_pages = (len(subs) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    page_subs = subs[page * per_page:(page + 1) * per_page]

    kb = types.InlineKeyboardMarkup()
    lines = []
    for url, title, publish_to in page_subs:
        url_id = storage.save_url_cache(DB_PATH, url)
        icon = "📰" if storage.get_channel_id(DB_PATH, url) == _FEED else "🎬"
        lines.append(f"{icon} {title}\n     📢 {_chat_label(publish_to) if publish_to else 'solo a te'}")
        kb.row(types.InlineKeyboardButton(f"📢 {title[:22]}", callback_data=f"sub:pub:{url_id}:{page}"),
               types.InlineKeyboardButton("🗑️", callback_data=f"sub:rm:{url_id}:{page}"))

    nav_buttons = []
    if page > 0:
        nav_buttons.append(types.InlineKeyboardButton("⬅️ Preced. ", callback_data=f"sub:pg:{page-1}"))
    if page < total_pages - 1:
        nav_buttons.append(types.InlineKeyboardButton("Successiva ➡️", callback_data=f"sub:pg:{page+1}"))
    if nav_buttons:
        kb.row(*nav_buttons)

    text = (f"Le tue iscrizioni (pag {page+1}/{total_pages}, {len(subs)} in tutto)\n"
            "📢 = dove pubblico in automatico le novità\n\n" + "\n".join(lines))
    try:
        if message_id_to_edit:
            bot.edit_message_text(text, chat_id, message_id_to_edit, reply_markup=kb, disable_web_page_preview=True)
        else:
            bot.send_message(chat_id, text, reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:
        print(f"Lista iscrizioni non mostrata: {e}")


def _render_publish_choice(chat_id: int, user_id: int, url_id: int, page: int, message_id: int) -> None:
    url = storage.get_url_cache(DB_PATH, url_id)
    subs = {u: (t, p) for u, t, p in storage.get_user_subscriptions_with_titles(DB_PATH, user_id)}
    if url not in subs:
        render_subs_page(chat_id, user_id, page, message_id)
        return
    title, current = subs[url]
    known = [p for _, p in subs.values() if p]
    if user_id == ADMIN_USER_ID:
        known.append(BITCOIN_CHANNEL)
    kb = types.InlineKeyboardMarkup(row_width=1)
    for target in dict.fromkeys(known):
        mark = "✅ " if target == current else ""
        kb.add(types.InlineKeyboardButton(f"{mark}📢 {_chat_label(target)}", callback_data=f"sub:set:{url_id}:{page}:{target}"))
    kb.add(types.InlineKeyboardButton("➕ Un altro canale o gruppo", callback_data=f"sub:new:{url_id}:{page}"))
    kb.add(types.InlineKeyboardButton(("✅ " if not current else "") + "🙈 Solo a me", callback_data=f"sub:set:{url_id}:{page}:-"))
    kb.add(types.InlineKeyboardButton("⬅️ Indietro", callback_data=f"sub:pg:{page}"))
    bot.edit_message_text(f"Dove pubblico in automatico le novità di «{title}»?\n"
                          "A te arrivano comunque in privato.", chat_id, message_id, reply_markup=kb)


def _resolve_publish_target(message: types.Message) -> tuple[Optional[types.Chat], str]:
    """The chat named in a reply (@name, t.me link, id or a forwarded post) and what is wrong with it, if anything."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None) or getattr(message, "forward_from_chat", None)
    ref = None
    if chat is None:
        raw = (message.text or "").strip()
        m = re.search(r"(?:t\.me/|@)([A-Za-z]\w{3,})", raw) or re.fullmatch(r"(-?\d+)", raw)
        if not m:
            return None, "Mandami l'@ del canale (es. @nomecanale) o inoltrami un suo messaggio."
        ref = m.group(1) if m.group(1).lstrip("-").isdigit() else f"@{m.group(1)}"
    try:
        chat = bot.get_chat(chat.id if chat is not None else ref)
        me = bot.get_chat_member(chat.id, bot.get_me().id)
    except Exception:
        return None, "Non trovo quella chat, o non ci sono dentro: aggiungimi prima come amministratore."
    can_post = me.status == "administrator" and getattr(me, "can_post_messages", True) is not False
    if chat.type == "channel" and not can_post:
        return None, f"In {chat.title} non posso pubblicare: fammi amministratore con il permesso di pubblicare."
    if chat.type != "channel" and me.status not in ("administrator", "member", "creator"):
        return None, f"Non sono membro di {chat.title}: aggiungimi prima."
    if not _is_chat_admin(chat.id, message.from_user.id):
        return None, f"Solo gli amministratori di {chat.title} possono farmi pubblicare lì."
    return chat, ""


def process_publish_target(message: types.Message, url: str, page: int) -> None:
    if (message.text or "").strip().lower() == "/annulla":
        bot.reply_to(message, "Operazione annullata.")
        return
    chat, problem = _resolve_publish_target(message)
    if chat is None:
        bot.reply_to(message, problem)
        return
    storage.set_kv(DB_PATH, f"chat_title:{chat.id}", chat.title or str(chat.id))
    storage.set_publish_to(DB_PATH, message.from_user.id, url, str(chat.id))
    title = storage.get_channel_title(DB_PATH, url) or url
    bot.reply_to(message, f"✅ Le novità di «{title}» le pubblico anche in {chat.title}.")
    render_subs_page(message.chat.id, message.from_user.id, page)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("sub:"))
def handle_sub_callbacks(call: types.CallbackQuery) -> None:
    try:
        parts = call.data.split(":")
        action = parts[1]
        
        if action == "pub":
            _render_publish_choice(call.message.chat.id, call.from_user.id, int(parts[2]), int(parts[3]),
                                   _get_msg_id(call.message))
            bot.answer_callback_query(call.id)

        elif action == "set":
            url, page, target = storage.get_url_cache(DB_PATH, int(parts[2])), int(parts[3]), ":".join(parts[4:])
            if url:
                storage.set_publish_to(DB_PATH, call.from_user.id, url, "" if target == "-" else target)
            bot.answer_callback_query(call.id, "Salvato")
            render_subs_page(call.message.chat.id, call.from_user.id, page, _get_msg_id(call.message))

        elif action == "new":
            url, page = storage.get_url_cache(DB_PATH, int(parts[2])), int(parts[3])
            bot.answer_callback_query(call.id)
            msg = bot.send_message(call.message.chat.id,
                                   "Mandami l'@ del canale o del gruppo (es. @nomecanale), oppure inoltrami un suo "
                                   "messaggio. Devo esserne amministratore. /annulla per lasciar stare.",
                                   reply_markup=types.ForceReply())
            bot.register_next_step_handler(msg, process_publish_target, url, page)

        elif action == "pg":
            page = int(parts[2])
            render_subs_page(call.message.chat.id, call.from_user.id, page, _get_msg_id(call.message))
            bot.answer_callback_query(call.id)
            
        elif action == "rm":
            url_id = int(parts[2])
            page = int(parts[3])
            url = storage.get_url_cache(DB_PATH, url_id)
            if url:
                title = storage.get_channel_title(DB_PATH, url) or url
                storage.remove_subscription(DB_PATH, call.from_user.id, url)
                bot.answer_callback_query(call.id, f"Iscrizione rimossa: {title}")
            else:
                bot.answer_callback_query(call.id, "Errore: non trovata in cache.")
            
            render_subs_page(call.message.chat.id, call.from_user.id, page, _get_msg_id(call.message))
            
    except Exception as e:
        print(f"Errore nel callback delle iscrizioni: {e}")
        try: bot.answer_callback_query(call.id, "Errore interno.")
        except: pass


_BOARD_DONE = ("✅", "❌", "📅")


def _short_link(url: str) -> str:
    parts = urlsplit(url)
    label = (parts.hostname or "").removeprefix("www.") + parts.path.rstrip("/")
    return label if len(label) <= 45 else label[:44] + "…"


_OPEN_BOARDS_KEY = "open_boards"
_open_boards_lock = threading.Lock()


def _track_board(chat_id: int, message_id: int, is_open: bool) -> None:
    # Kept in the database: after a crash these messages would otherwise say "in coda" forever.
    with _open_boards_lock:
        boards = {tuple(b) for b in json.loads(storage.get_kv(DB_PATH, _OPEN_BOARDS_KEY) or "[]")}
        (boards.add if is_open else boards.discard)((chat_id, message_id))
        storage.set_kv(DB_PATH, _OPEN_BOARDS_KEY, json.dumps(sorted(boards)))


def _close_orphan_boards() -> None:
    boards = json.loads(storage.get_kv(DB_PATH, _OPEN_BOARDS_KEY) or "[]")
    for chat_id, message_id in boards:
        try:
            _tg_post("editMessageText", {"chat_id": str(chat_id), "message_id": str(message_id),
                                         "text": "⚠️ Download interrotto da un riavvio del bot: rimandami il link, per favore."},
                     timeout_s=30)
        except Exception as e:
            print(f"Riepilogo orfano {chat_id}/{message_id} non aggiornato: {e}")
    storage.set_kv(DB_PATH, _OPEN_BOARDS_KEY, "[]")


class StatusBoard:
    """One progress message for all the links of a message, removed once every link is done.

    In a group it is ephemeral: only whoever sent the links sees it, the others only get the content.
    """

    def __init__(self, message: types.Message, *, sealed: bool = False):
        self.chat_id = message.chat.id
        self.private = message.chat.type == "private"
        sender = message.from_user
        # An anonymous admin or a linked channel posts as one of Telegram's bots: nobody can receive an ephemeral for it.
        real_person = sender and not sender.is_bot and not getattr(message, "sender_chat", None)
        self.receiver = sender.id if real_person else None
        self.reply_to = _get_msg_id(message)
        self.thread = _topic_of(message)
        self.items: dict[str, list[str]] = {}
        self.sent_id: Optional[int] = None
        self.sealed = sealed
        self.closed = False
        self.lock = threading.Lock()

    def set(self, url: str, state: str, label: Optional[str] = None) -> None:
        with self.lock:
            item = self.items.setdefault(url, [_short_link(url), state])
            item[1] = state
            if label:
                item[0] = label if len(label) <= 45 else label[:44] + "…"
            self._show()

    def finish(self, url: str, state: str) -> None:
        self.set(url, state)

    def seal(self) -> None:
        # Links are added one by one: until the last one is in, an early finish must not close the board.
        with self.lock:
            self.sealed = True
            self._show()

    def _text(self) -> str:
        done = sum(1 for _, state in self.items.values() if state in _BOARD_DONE)
        if self.closed:
            head = "Download finiti"
        elif len(self.items) > 1:
            head = f"⏳ Download: {done}/{len(self.items)} pronti"
        else:
            head = "⏳ Download in corso"
        lines = [head, ""] + [f"{state} {label}" if state in _BOARD_DONE else f"• {label}: {state}"
                              for label, state in self.items.values()]
        text = "\n".join(lines)
        return _append_sponsor(text, limit=TEXT_LIMIT, for_chat=self.chat_id) if self.private else text[:TEXT_LIMIT]

    def _target(self) -> dict:
        data = {"chat_id": str(self.chat_id)}
        if self.thread:
            data["message_thread_id"] = str(self.thread)
        return data

    def _show(self) -> None:
        if self.closed or not self.items or (not self.private and not self.receiver):
            return
        finished = self.sealed and all(state in _BOARD_DONE for _, state in self.items.values())
        try:
            if finished:
                self.closed = True
                failed = any(state == "❌" for _, state in self.items.values())
                if self.sent_id is None:
                    return
                if failed and not self.private:
                    # In a group failures are not reported otherwise: the sender keeps the outcome, the others see nothing.
                    _tg_post("editEphemeralMessageText", {**self._target(), "receiver_user_id": str(self.receiver),
                                                          "ephemeral_message_id": str(self.sent_id), "text": self._text()},
                             timeout_s=30)
                elif self.private:
                    _tg_post("deleteMessage", {**self._target(), "message_id": str(self.sent_id)}, timeout_s=30)
                    _track_board(self.chat_id, self.sent_id, False)
                else:
                    _tg_post("deleteEphemeralMessage", {**self._target(), "receiver_user_id": str(self.receiver),
                                                        "ephemeral_message_id": str(self.sent_id)}, timeout_s=30)
            elif self.sent_id is None:
                data = {**self._target(), "text": self._text()}
                if self.reply_to and self.reply_to > 0:
                    data["reply_parameters"] = json.dumps({"message_id": self.reply_to, "allow_sending_without_reply": True})
                if not self.private:
                    data["ephemeral_message_parameters"] = json.dumps({"receiver_user_id": self.receiver})
                result = _tg_post("sendMessage", data, timeout_s=30)
                self.sent_id = result.get("message_id") if self.private else result.get("ephemeral_message_id")
                if self.private and self.sent_id:
                    _track_board(self.chat_id, self.sent_id, True)
            elif self.private:
                _tg_post("editMessageText", {**self._target(), "message_id": str(self.sent_id), "text": self._text()},
                         timeout_s=30)
            else:
                _tg_post("editEphemeralMessageText", {**self._target(), "receiver_user_id": str(self.receiver),
                                                      "ephemeral_message_id": str(self.sent_id), "text": self._text()},
                         timeout_s=30)
        except Exception as e:
            if re.search(r"RECEIVER_ID_INVALID|TOPIC_CLOSED|message to edit not found", str(e)):
                self.closed = True  # it cannot be shown at all: stop trying at every link
            elif "message is not modified" not in str(e):
                print(f"Riepilogo download non aggiornato in {self.chat_id}: {e}")


class DownloadTask:
    def __init__(self, message: types.Message, url: str, mode: str = "B", publish_to: str = "",
                 from_subscription: bool = False, article_tried: bool = False,
                 board: Optional[StatusBoard] = None):
        self.message = message
        self.board = board
        self.article_tried = article_tried
        self.url = url
        self.mode = mode
        self.publish_to = publish_to
        self.from_subscription = from_subscription
        self.first_seen = time.time()
        self.postponed = False
        self.priority = 0 if _is_paying(message) else 1
        self.seq = next(_task_seq)

    # PriorityQueue orders tasks by this: payers first, then first come first served.
    def __lt__(self, other: "DownloadTask") -> bool:
        return (self.priority, self.seq) < (other.priority, other.seq)


_task_seq = itertools.count()


def _is_paying(message: types.Message) -> bool:
    # Today paying means the ad-free unlock; a future plan only needs to be added here.
    uid, _ = _requester(message)
    return uid == ADMIN_USER_ID or storage.is_ad_free(DB_PATH, uid) or storage.is_ad_free(DB_PATH, message.chat.id)


def _queue_position(task: DownloadTask) -> int:
    with download_queue.mutex:
        return 1 + sum(1 for t in download_queue.queue if t < task)


download_queue: "queue.PriorityQueue[DownloadTask]" = queue.PriorityQueue()

# The channel feed also lists scheduled lives and premieres: they cannot be downloaded yet,
# and a live in progress would record forever. They are retried until they become a normal video.
LIVE_RETRY_S = 3600
LIVE_GIVE_UP_S = 4 * 24 * 3600
_UPCOMING_RE = re.compile(r"live event will begin|Premieres in|is_upcoming|has not started", re.I)
_postponed: list[tuple[float, "DownloadTask"]] = []
_postponed_guard = threading.Lock()


def _postpone(task: "DownloadTask") -> None:
    if time.time() - task.first_seen > LIVE_GIVE_UP_S:
        print(f"[Polling] Rinuncio a {task.url}: ancora non scaricabile dopo {LIVE_GIVE_UP_S // 86400} giorni")
        return
    if not task.postponed:
        task.postponed = True
        try:
            bot.send_message(
                task.message.chat.id,
                _append_sponsor(f"📅 {task.url} è una diretta o premiere non ancora conclusa: la scarico appena possibile.",
                                limit=TEXT_LIMIT, for_chat=task.message.chat.id),
            )
        except Exception as e:
            print(f"Avviso rinvio fallito: {e}")
    with _postponed_guard:
        _postponed.append((time.time() + LIVE_RETRY_S, task))


def _requeue_due_postponed() -> None:
    now = time.time()
    with _postponed_guard:
        due = [t for at, t in _postponed if at <= now]
        _postponed[:] = [(at, t) for at, t in _postponed if at > now]
    for t in due:
        download_queue.put(t)

BUSY_FILE = "/tmp/ortixify-busy"


def _report_busy() -> None:
    # scripts/deploy.sh waits for 0 here: a restart would drop the links still queued in memory.
    while True:
        try:
            with open(BUSY_FILE, "w") as f:
                f.write(str(download_queue.unfinished_tasks))
        except OSError as e:
            print(f"{BUSY_FILE} non aggiornato: {e}")
        time.sleep(3)


def queue_worker():
    while True:
        task = download_queue.get()
        if task is None:
            break
        try:
            _process_download(task)
        except Exception as e:
            print(f"Errore del worker: {e}")
        finally:
            download_queue.task_done()



def _url_temp_id(url: str) -> Optional[str]:
    # The id comes from the link alone, without calling the site: enough to tell whether it is cached.
    for ie in yt_dlp.extractor.gen_extractor_classes():
        if ie.ie_key() != "Generic" and ie.suitable(url):
            try:
                return ie.get_temp_id(url)
            except Exception:
                return None
    return None


def _has_full_cache(url: str, user_id: int) -> bool:
    yt_id = _url_temp_id(url)
    if not yt_id:
        return False
    # With a chosen language only the dub counts: the original alone might not be what was wanted.
    audio_lang = storage.get_audio_lang(DB_PATH, user_id)
    cached = storage.get_cache(DB_PATH, f"{yt_id}@{audio_lang}" if audio_lang else yt_id)
    return bool(cached and cached.get("video_file_id") and cached.get("audio_file_id"))


_telegraph_guard = threading.Lock()


def _telegraph_token() -> str:
    with _telegraph_guard:
        token = storage.get_kv(DB_PATH, "telegraph_token")
        if not token:
            token = articles.create_account("YTDownloader")
            storage.set_kv(DB_PATH, "telegraph_token", token)
        return token


def _is_hub(chat: types.Chat) -> bool:
    username = f"@{chat.username}".lower() if getattr(chat, "username", None) else ""
    return BITCOIN_HUB.lower() in (str(chat.id), username)


def _send_clean_link(message: types.Message, url: str) -> None:
    text = f'🔗 Link senza tracciamento:\n{html.escape(url, quote=False)}'
    msg_id = _get_msg_id(message)
    bot.send_message(message.chat.id, _with_sponsor_html(text, message.chat.id), parse_mode="HTML",
                     disable_web_page_preview=True,
                     reply_to_message_id=msg_id if msg_id and msg_id > 0 else None)


def _send_tweet(message: types.Message, url: str) -> bool:
    """A post without a video: its text and photos, through fxtwitter since X answers nothing without a login."""
    match = re.search(r"/status(?:es)?/(\d+)", url)
    if not match:
        return False
    resp = requests.get(f"https://api.fxtwitter.com/status/{match.group(1)}", timeout=20,
                        headers={"User-Agent": "OrtixifyBot"})
    tweet = resp.json().get("tweet") if resp.ok else None
    if not tweet:
        return False
    author = tweet.get("author") or {}
    link = tweet.get("url") or url
    head = f'<b>{html.escape(author.get("name") or "", quote=False)}</b> (@{html.escape(author.get("screen_name") or "", quote=False)})'
    text = _with_sponsor_html(
        f'{head}\n\n{html.escape(tweet.get("text") or "", quote=False)}\n\n{_source_html(link, author.get("name") or author.get("screen_name") or "")}',
        message.chat.id,
    )
    photos = [("photo", m["url"]) for m in (tweet.get("media") or {}).get("photos") or [] if m.get("url")]
    _send_post(message, text, photos)
    return True


SLIDESHOW_MAX = 10


def _post_html(text: str, kinds: list[str]) -> str:
    tags = [f'<img src="tg://photo?id=m{i}">' if kind == "photo" else f'<video src="tg://video?id=m{i}"></video>'
            for i, kind in enumerate(kinds)]
    # Several pictures swipe one after the other, as the carousel does on the app; Telegram's app shows
    # no picture at all in a slideshow of more than 10, so a longer carousel becomes several.
    groups = [tags[i:i + SLIDESHOW_MAX] for i in range(0, len(tags), SLIDESHOW_MAX)]
    gallery = "".join(f"<tg-slideshow>{''.join(g)}</tg-slideshow>" if len(g) > 1 else g[0] for g in groups)
    return gallery + "".join(f"<p>{p.strip().replace(chr(10), '<br>')}</p>" for p in text.split("\n\n") if p.strip())


def _send_rich_post(message: types.Message, text: str, media: list) -> Optional[dict]:
    files, items = {}, []
    for i, (kind, content) in enumerate(media):
        ref = f"m{i}"
        if isinstance(content, bytes):
            files[ref] = (f"{ref}.{'jpg' if kind == 'photo' else 'mp4'}", content)
            content = f"attach://{ref}"
        items.append({"id": ref, "media": {"type": kind, "media": content}})
    data = {"chat_id": str(message.chat.id),
            "rich_message": json.dumps({"html": _post_html(text, [k for k, _ in media]), "media": items})}
    msg_id = _get_msg_id(message)
    if msg_id and msg_id > 0:
        data["reply_parameters"] = json.dumps({"message_id": msg_id, "allow_sending_without_reply": True})
    try:
        return _send_with_retry(_tg_post, "sendRichMessage", data, files or None, timeout_s=60 * 10)
    except Exception as e:
        print(f"Post in un messaggio unico non inviato, passo all'album: {e}")
        return None


def _send_post(message: types.Message, text: str, media: list) -> None:
    """media: ("photo" | "video", URL or the file's bytes) pairs, shown as one swipeable carousel."""
    if media and _send_rich_post(message, text, media):
        return
    msg_id = _get_msg_id(message)
    reply_to = msg_id if msg_id and msg_id > 0 else None
    album = [(types.InputMediaPhoto if kind == "photo" else types.InputMediaVideo)(content) for kind, content in media[:10]]
    # A caption holds 1024 characters, a message 4096: a long post goes as text after the photos.
    if album and len(re.sub(r"<[^>]+>", "", text)) <= CAPTION_LIMIT:
        album[0].caption, album[0].parse_mode = text, "HTML"
        bot.send_media_group(message.chat.id, album, reply_to_message_id=reply_to)
    else:
        if album:
            bot.send_media_group(message.chat.id, album, reply_to_message_id=reply_to)
        bot.send_message(message.chat.id, text[:TEXT_LIMIT], parse_mode="HTML", disable_web_page_preview=True,
                         reply_to_message_id=reply_to)


def _send_instagram(message: types.Message, url: str, carousel_only: bool = False) -> bool:
    post = articles.instagram_post(url)
    if not post or (carousel_only and (len(post.media) < 2 or not post.complete)):
        return False
    # Telegram often fails to fetch from Instagram's CDN by URL: the files go up as bytes.
    media = []
    for kind, media_url in post.media:
        resp = requests.get(media_url, timeout=60, headers={"User-Agent": articles.USER_AGENT})
        if resp.ok and resp.content:
            media.append((kind, resp.content))
        elif carousel_only:
            return False
    if not media:
        return False
    author = html.escape(post.author, quote=False)
    head = f"<b>@{author}</b>\n\n" if author else ""
    text = _with_sponsor_html(
        f"{head}{html.escape(post.caption, quote=False)}\n\n{_source_html(url, post.author or 'Instagram')}",
        message.chat.id,
    )
    _send_post(message, text, media)
    return True


_NO_VIDEO_RE = re.compile(r"No video could be found|Unsupported URL|There'?s no video|There is no video|No media found|"
                          r"Requested format is not available|no suitable formats", re.IGNORECASE)


# Sites that rewrite a post into a page Telegram plays inline: the last resort when the file cannot be had.
_EMBED_HOSTS = (
    (re.compile(r"^https?://(?:www\.)?tiktok\.com/"), "https://tnktok.com/"),
    (re.compile(r"^https?://(vm|vt)\.tiktok\.com/"), r"https://\1.tnktok.com/"),
    (re.compile(r"^https?://(?:www\.)?instagram\.com/(?=(?:[\w.]+/)?(?:reels?|p|tv)/)"), "https://www.oginstagram.com/"),
)
_PREVIEW_BOT_UA = {"User-Agent": "TelegramBot (like TwitterBot)"}


def _embed_link(url: str) -> Optional[str]:
    for pattern, host in _EMBED_HOSTS:
        if pattern.search(url):
            embed = pattern.sub(host, url, count=1)
            break
    else:
        return None
    # These services come and go: only a page that really carries a video is worth sending.
    try:
        resp = requests.get(embed, headers=_PREVIEW_BOT_UA, timeout=20)
    except requests.RequestException as e:
        print(f"Link embed {embed} non raggiungibile: {e}")
        return None
    if resp.ok and re.search(r"""<meta[^>]+property=["']og:video""", resp.text):
        return embed
    print(f"Link embed {embed} senza video (HTTP {resp.status_code})")
    return None


def _send_embed(message: types.Message, url: str, msg_id: Optional[int]) -> bool:
    embed = _embed_link(url)
    if not embed:
        return False
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔗 Post originale", url=url))
    try:
        bot.send_message(
            message.chat.id,
            _append_sponsor(f"Non riesco a scaricare il file, ma qui lo guardi senza uscire da Telegram:\n{embed}",
                            limit=TEXT_LIMIT, for_chat=message.chat.id),
            reply_to_message_id=msg_id if msg_id and msg_id > 0 else None,
            reply_markup=markup,
            message_thread_id=_topic_of(message),
            link_preview_options=types.LinkPreviewOptions(url=embed, prefer_large_media=True, show_above_text=True),
        )
    except Exception as e:
        print(f"Link embed {embed} non inviato: {e}")
        return False
    return True


def _no_video(url: str, error: Exception) -> bool:
    # Outside YouTube a broken extractor mostly means a page without video, such as a Substack text post.
    return bool(_NO_VIDEO_RE.search(str(error)) or (
        re.search(r"Unable to extract|No video formats found", str(error))
        and not re.search(r"(?://|\.)(?:youtube\.com|youtu\.be)/", url)))


def _without_video(message: types.Message, url: str, error: Exception) -> bool:
    """What a link with no video still has to give: a post's text and photos, an article, a clean link."""
    if not _no_video(url, error):
        return False
    try:
        if re.search(r"(?://|\.)(?:x|twitter)\.com/", url) and _send_tweet(message, url):
            return True
        if re.search(r"(?://|\.)instagram\.com/", url) and _send_instagram(message, url):
            return True
    except Exception as e:
        print(f"Post non letto ({url}): {e}")
        _log_error("post", url, e, message.chat.type)
    if storage.get_chat_settings(DB_PATH, message.chat.id)["articles"]:
        _send_article(message, url, video_tried=True)
        return True
    return False


class ArticleCard(NamedTuple):
    title: str
    telegraph_url: str
    source: str
    site: str
    image: str
    summary: str
    is_bitcoin: bool


def _article_card(url: str) -> Optional[ArticleCard]:
    """The article behind a link, turned into a Telegraph page once and then reused; None if it is not one."""
    source = articles.clean_url(url)
    known = storage.get_article(DB_PATH, source)
    if known:
        return ArticleCard(known.title, known.telegraph_url, source, known.site or articles.site_of(source),
                           known.image, known.summary, known.is_bitcoin)
    article = articles.fetch_article(url)
    if not article:
        return None
    telegraph_url = articles.create_page(_telegraph_token(), article, source)
    is_bitcoin = bool(_BITCOIN_RE.search(f"{article.title}\n{article.text}"))
    storage.save_article(DB_PATH, source, telegraph_url, article.title, is_bitcoin,
                         site=article.site, image=article.image, summary=article.summary)
    return ArticleCard(article.title, telegraph_url, source, article.site, article.image, article.summary, is_bitcoin)


def _send_article_card(chat_id: Any, card: ArticleCard, reply_to: Optional[int] = None) -> None:
    text = (f'<a href="{html.escape(card.telegraph_url)}">{html.escape(card.title, quote=False)}</a>\n\n'
            f'via <a href="{html.escape(card.source)}">{html.escape(card.site, quote=False)}</a>')
    # The Telegraph preview opens the article in Instant View: shown large and above, its picture leads the message.
    bot.send_message(chat_id, _with_sponsor_html(text, chat_id), parse_mode="HTML",
                     reply_to_message_id=reply_to if reply_to and reply_to > 0 else None,
                     link_preview_options=types.LinkPreviewOptions(url=card.telegraph_url, prefer_large_media=True,
                                                                   show_above_text=True))


def _send_article(message: types.Message, url: str, shortened: bool = False, video_tried: bool = False) -> None:
    in_group = message.chat.type != "private"
    source = articles.clean_url(url)
    try:
        card = _article_card(url)
        if not card:
                # Not an article (a shop, a profile…): still worth handing back without its trackers.
                cleaned = shortened or articles.has_trackers(url)
                if cleaned:
                    _send_clean_link(message, source)
                if in_group and not video_tried:
                    # It may also be a video on a site yt-dlp handles generically.
                    _route_video(message, url, article_tried=True)
                elif not cleaned and not in_group:
                    bot.reply_to(message, "Da questo link non riesco a ricavare né un articolo né un video.")
                return
        _send_article_card(message.chat.id, card, _get_msg_id(message))
        # Bitcoin articles always reach the hub as well, once each, unless they were posted there.
        if card.is_bitcoin and BITCOIN_HUB and not _is_hub(message.chat) and storage.claim_article_for_hub(DB_PATH, source):
            _send_article_card(BITCOIN_HUB, card)
    except Exception as e:
        print(f"Articolo non convertito ({url}): {e}")
        _log_error("article", url, e, message.chat.type)
        if not in_group:
            bot.reply_to(message, "Non riesco a leggere questo articolo.")


@bot.message_handler(
    content_types=["text", "photo", "video", "animation", "document"],
    func=lambda m: bool(_links_for(m)),
)
def handle_download(message: types.Message) -> None:
    if not _ensure_authorized(message):
        return

    board = StatusBoard(message)
    for url in _links_for(message):
        _route_link(message, url, board)
    board.seal()


def _route_link(message: types.Message, url: str, board: Optional[StatusBoard] = None) -> None:
    # A shortened link hides where it leads, and whether it is a video at all.
    expanded = articles.expand(url)
    shortened, url = expanded != url, expanded
    if articles.is_navigation(url):
        return
    if _is_supported_url(url) or _url_temp_id(url) is not None:
        _route_video(message, url, board=board)
    elif storage.get_chat_settings(DB_PATH, message.chat.id)["articles"]:
        threading.Thread(target=_send_article, args=(message, url, shortened), daemon=True).start()
    elif message.chat.type != "private":
        # Articles turned off here: the link may still be a video on a site yt-dlp handles generically.
        _route_video(message, url, board=board)
    else:
        bot.reply_to(message, "Gli articoli sono spenti in ⚙️ Impostazioni: riaccendili per riceverli puliti.")


def _mode_for(url: str) -> str:
    # Suno is music: its video is only the cover art standing still.
    return "A" if re.search(r"(?://|\.)suno\.(?:com|ai)/", url) else "B"


def _route_video(message: types.Message, url: str, article_tried: bool = False,
                 board: Optional[StatusBoard] = None) -> None:
    board = board or StatusBoard(message, sealed=True)
    # In groups everything is downloaded without asking: whoever posts a link wants it there, not in private.
    mode = _mode_for(url)
    if message.chat.type != "private":
        task = DownloadTask(message, url, mode, article_tried=article_tried, board=board)
        board.set(url, f"in coda, posizione {_queue_position(task)}")
        download_queue.put(task)
        return
    # Already cached: send everything right away, without waiting in the queue.
    if _has_full_cache(url, message.chat.id):
        board.set(url, "invio")
        threading.Thread(target=_process_download, args=(DownloadTask(message, url, mode, board=board),),
                         daemon=True).start()
        return

    if message.from_user.id != ADMIN_USER_ID:
        count = storage.get_downloads_last_hour(DB_PATH, message.from_user.id)
        if count >= 3:
            bot.reply_to(message, _append_sponsor("Hai raggiunto il limite di 3 download all'ora. Riprova più tardi.", limit=TEXT_LIMIT, for_chat=message.chat.id))
            return

    task = DownloadTask(message, url, mode, board=board)
    board.set(url, f"in coda, posizione {_queue_position(task)}")
    download_queue.put(task)

_PERMANENT_RE = re.compile(r"Suno non permette|empty media response|HTTP Error 403|members-only|Private video|"
                           r"Video unavailable|has been removed|no longer available|not available|does not exist", re.I)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("retry:"))
def handle_retry(call: types.CallbackQuery) -> None:
    url = storage.get_url_cache(DB_PATH, int(call.data.split(":", 1)[1]))
    original = call.message.reply_to_message
    if not url or not original or not original.from_user:
        bot.answer_callback_query(call.id, "Link scaduto: rimandamelo.")
        return
    bot.answer_callback_query(call.id, "Riprovo…")
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    _route_video(original, url)


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("dl:"))
def handle_dl_choice(call: types.CallbackQuery) -> None:
    try:
        parts = call.data.split(":")
        if len(parts) != 3:
            return
        mode, url_id = parts[1], int(parts[2])
        url = storage.get_url_cache(DB_PATH, url_id)
        if not url:
            bot.answer_callback_query(call.id, "Link scaduto o non trovato.")
            return
            
        bot.answer_callback_query(call.id, "Aggiunto in coda!")
        try:
            bot.delete_message(call.message.chat.id, _get_msg_id(call.message)) # remove keyboard msg
        except Exception:
            pass
            
        original_message = call.message.reply_to_message or call.message
        task = DownloadTask(original_message, url, mode, board=StatusBoard(original_message, sealed=True))
        task.board.set(url, f"in coda, posizione {_queue_position(task)}")
        download_queue.put(task)
    except Exception as e:
        bot.answer_callback_query(call.id, f"Errore: {e}")

CLOSED_TOPIC_TTL_S = 6 * 3600
_closed_topics: dict[tuple[int, Optional[int]], float] = {}


def _topic_closed(chat_id: int, topic: Optional[int]) -> bool:
    return time.time() - _closed_topics.get((chat_id, topic), 0) < CLOSED_TOPIC_TTL_S


def _process_download(task: DownloadTask) -> None:
    message = task.message
    url = task.url
    mode = task.mode
    ok = False
    yt_id = None
    video_path = None
    audio_path = None
    thumb_path = None
    lock = None
    uid, who = _requester(message)
    # Everyone reads groups and channels: only the content goes there, no service messages.
    in_group = message.chat.type != "private"
    show = storage.get_chat_settings(DB_PATH, message.chat.id)
    topic = _topic_of(message)
    # Without it a group with topics gets everything in General, whichever topic the link was posted in.
    _topic.value = (message.chat.id, topic) if topic else None

    try:
        msg_id = _get_msg_id(message)
        if in_group and _topic_closed(message.chat.id, topic):
            # The admins closed this topic: nothing can be posted there, so nothing is worth downloading.
            ok = True
            return
        if task.board:
            task.board.set(url, "sto scaricando")
        # yt-dlp would keep only one video of an Instagram carousel: its photos and videos go as one post.
        if not task.from_subscription and not task.publish_to and re.search(r"(?://|\.)instagram\.com/p/", url):
            try:
                if _send_instagram(message, url, carousel_only=True):
                    ok = True
                    return
            except Exception as e:
                print(f"Carosello Instagram non letto ({url}), provo yt-dlp: {e}")

        preview_opts = {"quiet": True, "noplaylist": True}
        _impersonate.on = False
        try:
            with _ydl(preview_opts) as ydl:
                info_preview = ydl.extract_info(url, download=False)
        except Exception as e:
            if task.from_subscription and _UPCOMING_RE.search(str(e)):
                _postpone(task)
                return
            # Sites behind Cloudflare and the like (Rumble) refuse Python's TLS but let a browser's through.
            if "HTTP Error 403" not in str(e) or re.search(r"(?://|\.)(?:youtube\.com|youtu\.be)/", url):
                raise
            _impersonate.on = True
            with _ydl(preview_opts) as ydl:
                info_preview = ydl.extract_info(url, download=False)
        if not info_preview:
            # yt-dlp returns nothing at all for a post without media, such as a text-only t.me post.
            raise yt_dlp.utils.DownloadError("No video could be found in this link")
        live_status = info_preview.get("live_status")
        if task.from_subscription and live_status in ("is_live", "is_upcoming", "post_live"):
            _postpone(task)
            return
        # A live that just ended downloads as an empty file until YouTube has processed it.
        if live_status == "post_live" and not in_group:
            _postpone(task)
            return

        yt_id = info_preview.get("id") or str(int(time.time()))
        title = info_preview.get("title") or "Video"
        if task.board:
            task.board.set(url, "sto scaricando", label=title)
        # webpage_url is the clean link (watch?v=…), without the sharing parameters.
        source_url = info_preview.get("webpage_url") or url
        source_name = info_preview.get("channel") or info_preview.get("uploader") or ""
        lock = _video_lock(yt_id)
        lock.acquire()
        # The same channel can come from two subscriptions (handle and a video link): once is enough.
        if task.from_subscription and storage.has_downloaded(DB_PATH, uid, yt_id):
            return

        # The language belongs to the chat: in a group it is the group's, not the poster's.
        dub_lang = _dub_lang_for(info_preview, storage.get_audio_lang(DB_PATH, message.chat.id))
        # A dub is a different file: in the cache it cannot take the original's place.
        cache_key = f"{yt_id}@{dub_lang}" if dub_lang else yt_id
        cached = storage.get_cache(DB_PATH, cache_key)
        
        msg_photo = None
        msg_video = None
        msg_audio = None
        msg_rich = None
        # Without the preview the title would only be in the file name: it goes into the caption.
        video_label = f"🎬 {title}"
        audio_label = "🎵 Audio" if show["thumb"] else f"🎵 {title}"

        if cached and cached.get("video_file_id") and cached.get("audio_file_id"):
            msg_rich = _send_rich_bundle(
                message.chat.id, title=title, source_url=source_url, source_name=source_name,
                description=info_preview.get("description") or "",
                photo={"media": cached["thumb_file_id"]} if show["thumb"] and cached.get("thumb_file_id") else None,
                video={"media": cached["video_file_id"]} if mode in ["V", "B"] else None,
                audio={"media": cached["audio_file_id"]} if mode in ["A", "B"] else None,
            )
            if msg_rich is None:
                if show["thumb"] and cached.get("thumb_file_id") and mode == "A":
                    msg_photo = bot.send_photo(
                        message.chat.id,
                        cached["thumb_file_id"],
                        caption=_media_caption(f"📸 {title}", for_chat=message.chat.id, source_url=source_url, source_name=source_name),
                        parse_mode="HTML",
                        message_thread_id=topic,
                    )
                if mode in ["V", "B"]:
                    try:
                        msg_video = _send_with_retry(
                            bot.send_video,
                            message.chat.id,
                            cached["video_file_id"],
                            caption=_media_caption(video_label, for_chat=message.chat.id, source_url=source_url, source_name=source_name),
                            parse_mode="HTML",
                            message_thread_id=topic,
                        )
                    except Exception:
                        msg_video = _send_with_retry(
                            bot.send_document,
                            message.chat.id,
                            cached["video_file_id"],
                            caption=_media_caption(video_label, for_chat=message.chat.id, source_url=source_url, source_name=source_name),
                            parse_mode="HTML",
                            message_thread_id=topic,
                        )
                if mode in ["A", "B"]:
                    msg_audio = _send_with_retry(
                        bot.send_audio,
                        message.chat.id,
                        cached["audio_file_id"],
                        caption=_media_caption(audio_label, for_chat=message.chat.id, source_url=source_url, source_name=source_name),
                        parse_mode="HTML",
                        message_thread_id=topic,
                    )
            
            storage.log_download(DB_PATH, uid, yt_id, yt_title=title, chat_id=message.chat.id,
                                 chat_type=message.chat.type, from_cache=True)
            if uid != ADMIN_USER_ID:
                bot.send_message(
                    ADMIN_USER_ID,
                    f"📥 L'utente {who} ha scaricato (da cache): {url}"
                )
            
        else:
            video_path = None
            audio_path = None
            msg_rich = _delegate(task, yt_id=yt_id, title=title, source_url=source_url, source_name=source_name,
                                 info=info_preview, dub_lang=dub_lang, show=show)
            if msg_rich is None:
                with _local_slots:
                    if mode in ["V", "B"]:
                        video_path, info = _download_video(url, yt_id, dub_lang)
                    if mode in ["A", "B"]:
                        audio_path = _download_audio(url, yt_id, info if 'info' in locals() else info_preview, dub_lang)
                
                meta = info if 'info' in locals() else info_preview
                thumb_url = _reachable_thumbnail(meta, yt_id)
                small_thumb = _prepare_thumbnail(thumb_url, yt_id)
                duration = int(meta.get("duration") or 0) or None
                performer = meta.get("channel") or meta.get("uploader") or None

                for path in (video_path, audio_path):
                    if path:
                        _tag_media(path, title=title, performer=performer or "", source_url=url)

                stem = _safe_filename(title)
                photo_jpg = _full_thumbnail(yt_id) if show["thumb"] else None
                msg_rich = _send_rich_bundle(
                    message.chat.id, title=title, source_url=source_url, source_name=source_name,
                    description=info_preview.get("description") or "",
                    photo={"path": photo_jpg} if photo_jpg else None,
                    video={"path": video_path, "filename": f"{stem}{os.path.splitext(video_path)[1] or '.mp4'}",
                           "thumbnail": small_thumb, "duration": duration, "width": meta.get("width") or None,
                           "height": meta.get("height") or None, "supports_streaming": True}
                    if video_path and mode in ["V", "B"] else None,
                    audio={"path": audio_path, "filename": f"{stem}{os.path.splitext(audio_path)[1] or '.mp3'}",
                           "thumbnail": small_thumb, "title": title, "duration": duration,
                           "performer": performer[:64] if performer else None}
                    if audio_path and mode in ["A", "B"] else None,
                )
                if msg_rich is None:
                    if show["thumb"] and not (video_path and mode in ["V", "B"]):
                        try:
                            thumb_result = _send_thumbnail(message.chat.id, thumb_url, f"📸 {title}", yt_id, title, source_url=source_url, source_name=source_name)
                            if isinstance(thumb_result, tuple):
                                msg_photo, thumb_path = thumb_result
                            else:
                                msg_photo = thumb_result
                        except Exception as e:
                            print(f"Invio thumbnail fallito: {e}")

                    if video_path and mode in ["V", "B"]:
                        try:
                            msg_video = _send_video_or_document(
                                message.chat.id, video_path, video_label,
                                title=title,
                                thumb_path=small_thumb,
                                duration=duration,
                                width=meta.get("width") or None,
                                height=meta.get("height") or None,
                                source_url=source_url,
                                source_name=source_name,
                            )
                        except Exception as e:
                            vsz = os.path.getsize(video_path) if os.path.exists(video_path) else -1
                            print(f"Invio video fallito (size={vsz}): {e}")

                    if audio_path and mode in ["A", "B"]:
                        try:
                            msg_audio = _send_audio(
                                message.chat.id, audio_path, audio_label, title,
                                thumb_path=small_thumb,
                                duration=duration,
                                performer=performer,
                                source_url=source_url,
                                source_name=source_name,
                            )
                        except Exception as e:
                            asz = os.path.getsize(audio_path) if os.path.exists(audio_path) else -1
                            print(f"Invio audio fallito (size={asz}): {e}")

            if msg_rich:
                ids = _rich_file_ids(msg_rich)
            else:
                ids = {
                    "photo": _file_id_from_result(msg_photo, "photo") if msg_photo else "",
                    "video": (_file_id_from_result(msg_video, "video") or _file_id_from_result(msg_video, "document"))
                    if msg_video else "",
                    "audio": _file_id_from_result(msg_audio, "audio") if msg_audio else "",
                }
            # update cache only if we downloaded BOTH
            if mode == "B" and ids.get("video") and ids.get("audio"):
                storage.upsert_cache(
                    DB_PATH,
                    cache_key,
                    title=title,
                    thumb_file_id=ids.get("photo", ""),
                    video_file_id=ids["video"],
                    audio_file_id=ids["audio"],
                )
            
            storage.log_download(DB_PATH, uid, yt_id, yt_title=title, chat_id=message.chat.id,
                                 chat_type=message.chat.type)
            if uid != ADMIN_USER_ID:
                bot.send_message(
                    ADMIN_USER_ID,
                    f"📥 L'utente {who} ha scaricato un nuovo video: {url}"
                )
                
        sent_ids = []
        if msg_rich: sent_ids.append(msg_rich["message_id"])
        if isinstance(msg_photo, dict) and msg_photo.get("message_id"): sent_ids.append(msg_photo["message_id"])
        elif hasattr(msg_photo, "message_id"): sent_ids.append(msg_photo.message_id)

        if isinstance(msg_video, dict) and msg_video.get("message_id"): sent_ids.append(msg_video["message_id"])
        elif hasattr(msg_video, "message_id"): sent_ids.append(msg_video.message_id)

        if isinstance(msg_audio, dict) and msg_audio.get("message_id"): sent_ids.append(msg_audio["message_id"])
        elif hasattr(msg_audio, "message_id"): sent_ids.append(msg_audio.message_id)

        if sent_ids:
            if task.publish_to:
                # The private copy only served to send it there: seen once, in the channel.
                if _publish_to_channel(message.chat.id, sent_ids, target=task.publish_to):
                    for m_id in sent_ids:
                        try:
                            bot.delete_message(message.chat.id, m_id)
                        except Exception as e:
                            print(f"Copia privata {m_id} non cancellata: {e}")
            elif not task.from_subscription:
                # Tutto il resto sul canale ci va solo se lo approvi.
                terms = _bitcoin_terms_in(info if "info" in locals() else info_preview)
                if terms:
                    if uid == ADMIN_USER_ID:
                        # L'admin è chi approverebbe: chiederglielo sarebbe solo un passaggio in più.
                        _publish_to_channel(message.chat.id, sent_ids)
                    else:
                        _propose_channel_publication(message, title, terms, sent_ids)
        ok = True

    except Exception as e:
        if "TOPIC_CLOSED" in str(e):
            _closed_topics[(message.chat.id, topic)] = time.time()
            print(f"Topic {topic} chiuso in {message.chat.title or message.chat.id}: per {CLOSED_TOPIC_TTL_S // 3600} ore non scarico per lì")
            ok = True
            return
        if not task.from_subscription and not task.article_tried and _without_video(message, url, e):
            ok = True
            return
        if task.article_tried and in_group and _no_video(url, e):
            ok = True
            return
        if not _UPCOMING_RE.search(str(e)):
            _log_error("subscription" if task.from_subscription else "download", url, e, message.chat.type)
        msg_id = _get_msg_id(message)
        # yt-dlp's "[extractor] id: " prefix means nothing to the user.
        text = "Errore: " + re.sub(r"^(?:ERROR: )?(?:\[[\w:]+\] [^:\s]+: )?", "", str(e))
        if "empty media response" in str(e):
            text = "Instagram non mostra questo post senza login: è privato o ha limiti di età."
        elif re.search(r"Unable to download (?:webpage|JSON metadata): HTTP Error 403", str(e)):
            text = "Questo sito blocca i programmi automatici come me: non riesco nemmeno ad aprire la pagina."
        if "confirm you" in str(e) and "not a bot" in str(e):
            _alert_bot_check()
            text = "YouTube sta bloccando i download dal server (verifica anti-bot). L'amministratore è avvisato: riprova più tardi."
        if not task.from_subscription and not _UPCOMING_RE.search(str(e)) and _send_embed(message, url, msg_id):
            ok = True
            return
        if in_group:
            # Groups also see links that are not videos: failing there is normal, not an error to report.
            print(f"Download in {message.chat.title or message.chat.id} non riuscito: {url}: {e}")
        else:
            markup = None
            # A retry only helps when the failure may pass: not for a removed video or a site that refuses us.
            if msg_id and msg_id > 0 and not _PERMANENT_RE.search(str(e)):
                markup = types.InlineKeyboardMarkup()
                markup.add(types.InlineKeyboardButton(
                    "🔁 Riprova", callback_data=f"retry:{storage.save_url_cache(DB_PATH, url)}"))
            bot.send_message(
                message.chat.id,
                _append_sponsor(text, limit=TEXT_LIMIT, for_chat=message.chat.id),
                reply_to_message_id=msg_id if msg_id and msg_id > 0 else None,
                reply_markup=markup,
            )
    finally:
        for p in (video_path, audio_path, thumb_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if yt_id:
            _cleanup_partial_downloads(f"{yt_id}_video.")
            _cleanup_partial_downloads(f"{yt_id}_audio.")
            leftovers = [f"{yt_id}_thumb.jpg", f"{yt_id}_thumb_small.jpg", f"{yt_id}_thumb_full.jpg"]
            # writethumbnail lascia la copertina dell'audio se EmbedThumbnail non la consuma.
            leftovers += [
                n for n in os.listdir(DOWNLOAD_DIR)
                if n.startswith(f"{yt_id}_audio.") and n.endswith((".webp", ".jpg", ".png"))
            ]
            for name in leftovers:
                try:
                    os.remove(os.path.join(DOWNLOAD_DIR, name))
                except OSError:
                    pass
        if task.board:
            task.board.finish(url, "✅" if ok else "📅" if task.postponed else "❌")
        _topic.value = None
        if lock:
            lock.release()


_FEED_NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


_NO_CHANNEL = "-"
_FEED = "rss"
_GONE_RE = re.compile(r"Private video|Video unavailable|This video (?:has been removed|is no longer available)|"
                      r"account associated with this video has been terminated|does not exist", re.IGNORECASE)


def _channel_id_for(url: str) -> Optional[str]:
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    if m:
        return m.group(1)
    stored = storage.get_channel_id(DB_PATH, url)
    if stored:
        return None if stored in (_NO_CHANNEL, _FEED) else stored
    # A subscription can be an @handle or the link of one of the channel's videos: resolved only once.
    try:
        with _ydl({"quiet": True, "noplaylist": True, "extract_flat": True, "playlistend": 1}) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception as e:
        if not _GONE_RE.search(str(e)):
            raise
        # A private or deleted video never tells its channel: asking again every 10 minutes only adds errors.
        storage.set_channel_id(DB_PATH, url, _NO_CHANNEL)
        _warn_unfollowable(url)
        return None
    cid = info.get("channel_id") or (info.get("id") if str(info.get("id", "")).startswith("UC") else None)
    if cid:
        storage.set_channel_id(DB_PATH, url, cid)
    return cid


def _warn_unfollowable(url: str) -> None:
    for user_id, channel_url in storage.get_all_subscriptions(DB_PATH):
        if channel_url != url:
            continue
        try:
            bot.send_message(user_id, f"⚠️ Non riesco a seguire questa iscrizione: il video è privato o rimosso, "
                                      f"quindi non so di che canale sia.\n{url}\n"
                                      "Iscriviti di nuovo col link del canale (es. youtube.com/@nome).",
                             disable_web_page_preview=True)
        except Exception as e:
            print(f"Avviso iscrizione non inviato a {user_id}: {e}")


def _feed_video_ids(channel_id: str) -> tuple[list[str], Optional[str]]:
    # The RSS feed is light and skips the bot check that blocks the channel pages.
    try:
        r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", timeout=20)
        r.raise_for_status()
    except requests.RequestException:
        # YouTube's feeds go down for days at a time (404/500 for every channel): the channel page still works.
        return _channel_page_video_ids(channel_id)
    root = ET.fromstring(r.content)
    ids = [e.findtext("yt:videoId", namespaces=_FEED_NS) for e in root.findall("a:entry", _FEED_NS)]
    return [i for i in ids if i], root.findtext("a:title", namespaces=_FEED_NS)


def _channel_page_video_ids(channel_id: str) -> tuple[list[str], Optional[str]]:
    with _ydl({"quiet": True, "extract_flat": True, "playlistend": 10}) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/channel/{channel_id}/videos", download=False) or {}
    ids = [e.get("id") for e in info.get("entries") or [] if e]
    return [i for i in ids if i], info.get("channel") or info.get("uploader")


POLL_DOWN_ALERT_S = 3600
_poll_down_since: Optional[float] = None
_poll_down_alerted = False


def _track_polling_health(polled: int, failed: int, sample: str) -> None:
    """Tells the admin once when every subscription keeps failing (DNS down for 37h in Nov went unnoticed)."""
    global _poll_down_since, _poll_down_alerted
    if polled and failed == polled:
        _poll_down_since = _poll_down_since or time.time()
        if not _poll_down_alerted and time.time() - _poll_down_since >= POLL_DOWN_ALERT_S:
            _poll_down_alerted = True
            _notify_admin(f"⚠️ Iscrizioni ferme da {int((time.time() - _poll_down_since) // 60)} minuti: "
                          f"falliscono tutti i {polled} canali e feed.\nUltimo errore: {sample[:300]}")
        return
    if _poll_down_alerted:
        _notify_admin("✅ Iscrizioni di nuovo funzionanti.")
    _poll_down_since, _poll_down_alerted = None, False


def _notify_admin(text: str) -> None:
    try:
        bot.send_message(ADMIN_USER_ID, text, disable_web_page_preview=True)
    except Exception as e:
        print(f"Avviso all'admin non inviato: {e}")


def poll_subscriptions():
    while True:
        polled, failed, sample = 0, 0, ""
        try:
            # One channel is often subscribed under several links (@handle, ?si=..., one of its videos).
            by_channel: dict[str, list[str]] = {}
            for channel_url in storage.get_distinct_subscribed_channels(DB_PATH):
                try:
                    if storage.get_channel_id(DB_PATH, channel_url) == _FEED:
                        polled += 1
                        _poll_feed(channel_url)
                        continue
                    channel_id = _channel_id_for(channel_url)
                    if channel_id:
                        by_channel.setdefault(channel_id, []).append(channel_url)
                except Exception as e:
                    if storage.get_channel_id(DB_PATH, channel_url) != _FEED:
                        polled += 1
                    failed, sample = failed + 1, str(e)
                    print(f"Errore polling canale {channel_url}: {e}")
                    _log_error("polling", channel_url, e)
            for channel_id, channel_urls in by_channel.items():
                polled += 1
                try:
                    channel_urls = _merge_channel_links(channel_id, channel_urls)
                    _poll_channel(channel_id, channel_urls)
                except Exception as e:
                    failed, sample = failed + 1, str(e)
                    print(f"Errore polling canale {channel_urls[0]}: {e}")
                    _log_error("polling", channel_urls[0], e)
            _track_polling_health(polled, failed, sample)
        except Exception as e:
            print(f"Errore generico polling thread: {e}")

        _requeue_due_postponed()
        time.sleep(600)  # Controlla ogni 10 minuti


SEEN_VIDEOS_KEEP = 100


def _poll_channel(channel_id: str, channel_urls: list[str]) -> None:
    ids, c_title = _feed_video_ids(channel_id)
    if not ids:
        return
    # The RSS feed and the channel page (its fallback) list different videos in a different order: a single
    # "last video" moved back and forth between them, announcing old videos again and missing new ones.
    seen_key = f"seen_videos:{channel_id}"
    seen = (storage.get_kv(DB_PATH, seen_key) or "").split()
    new_ids: list[str] = []
    if seen:
        known = next((k for k, i in enumerate(ids) if i in seen), None)
        new_ids = ids[:known][:3] if known is not None else []
    for channel_url in channel_urls:
        last_saved_id = storage.get_channel_state(DB_PATH, channel_url)
        storage.update_channel_state(DB_PATH, channel_url, ids[0], channel_title=c_title or None)
        # Without a recognisable last video (first time, or old state) only the starting point is set:
        # downloading the whole feed would be a flood.
        if not seen and last_saved_id in ids:
            new_ids += [i for i in ids[:ids.index(last_saved_id)][:3] if i not in new_ids]
    storage.set_kv(DB_PATH, seen_key, " ".join(list(dict.fromkeys(ids + seen))[:SEEN_VIDEOS_KEEP]))
    for vid in reversed([i for i in ids if i in new_ids]):
        print(f"[Polling] Nuovo video per {c_title or channel_urls[0]}: {vid}")
        notify_subscribers(channel_urls, f"https://www.youtube.com/watch?v={vid}", c_title)


def _subscribers(channel_urls: list[str]) -> list[tuple[int, str]]:
    # Whoever already started the new bot gets the news from there: from both it would arrive twice.
    # Someone who never started this bot has no chat with it: the download would end in "chat not found".
    found: dict[int, str] = {}
    for channel_url in channel_urls:
        for u, p in storage.get_subscribers(DB_PATH, channel_url):
            if not found.get(u):
                found[u] = p
    return [(u, p) for u, p in found.items()
            if storage.is_known_user(DB_PATH, u)
            and not (HANDOFF_DB and storage.is_known_user(HANDOFF_DB, u))]


def notify_subscribers(channel_urls: list[str], video_url: str, channel_title: Optional[str] = None):
    published = set()
    for user_id, publish_to in _subscribers(channel_urls):
        # Two subscribers publishing to the same chat would post the video there twice.
        publish_to = "" if publish_to in published else publish_to
        published.add(publish_to)
        try:
            # de_json: Message's constructor changes signature across pyTelegramBotAPI versions.
            fake_message = types.Message.de_json({
                "message_id": 0,
                "from": {"id": user_id, "is_bot": False, "first_name": "Sub", "username": "sub"},
                "date": int(time.time()),
                "chat": {"id": user_id, "type": "private"},
                "text": video_url,
            })
            download_queue.put(DownloadTask(fake_message, video_url, mode=_mode_for(video_url), publish_to=publish_to,
                                            from_subscription=True))
        except Exception as e:
            print(f"Errore nella notifica all'utente {user_id}: {e}")


def _poll_feed(feed_url: str) -> None:
    title, entries = articles.feed_entries(feed_url)
    if not entries:
        return
    ids = [e.id for e in entries]
    last_saved_id = storage.get_channel_state(DB_PATH, feed_url)
    storage.update_channel_state(DB_PATH, feed_url, ids[0], channel_title=title or None)
    # Same rule as the videos: without a recognisable last article only the starting point moves.
    if last_saved_id not in ids:
        return
    for entry in reversed(entries[:ids.index(last_saved_id)][:5]):
        print(f"[Polling] Nuovo articolo per {title or feed_url}: {entry.link}")
        _deliver_feed_entry(feed_url, entry, title or articles.site_of(feed_url))


def _deliver_feed_entry(feed_url: str, entry: "articles.FeedEntry", site: str) -> None:
    try:
        card = _article_card(entry.link)
    except Exception as e:
        print(f"Articolo del feed non convertito ({entry.link}): {e}")
        _log_error("feed", entry.link, e)
        card = None
    text = (f'<a href="{html.escape(entry.link)}">{html.escape(entry.title or entry.link, quote=False)}</a>'
            f"\n\nvia {html.escape(site, quote=False)}")
    targets = []
    for user_id, publish_to in _subscribers([feed_url]):
        targets.append(publish_to or user_id)
    for chat in dict.fromkeys(targets):
        try:
            if card:
                _send_article_card(chat, card)
            else:
                bot.send_message(chat, _with_sponsor_html(text, chat), parse_mode="HTML")
        except Exception as e:
            print(f"Articolo del feed non inviato a {chat}: {e}")
            _log_error("feed", entry.link, e)


def _migrate_publish_targets() -> None:
    # Before the choice existed, every admin subscription went to the bitcoin channel: kept until changed.
    if storage.get_kv(DB_PATH, "publish_to_v1"):
        return
    storage.set_publish_to_where_unset(DB_PATH, ADMIN_USER_ID, BITCOIN_CHANNEL)
    storage.set_kv(DB_PATH, "publish_to_v1", "1")


def main() -> None:
    # Everything with side effects lives here: importing this module (tests, a quick check) must not start a bot.
    _clear_downloads()
    storage.init_db(DB_PATH)
    storage.add_whitelist(DB_PATH, ADMIN_USER_ID, "admin")
    _close_orphan_boards()
    threading.Thread(target=_report_busy, daemon=True).start()
    print(f"Telegram API base: {API_BASE_URL}")
    print(f"Max upload bytes (requested): {MAX_UPLOAD_BYTES}")
    print(f"Max upload bytes (effective): {EFFECTIVE_MAX_UPLOAD_BYTES}")
    global coordinator
    if WORKER_TOKEN:
        coordinator = remote.Coordinator(WORKER_TOKEN, COOKIES_FILE, bot_token=BOT_TOKEN)
        coordinator.serve(WORKER_PORT)
        print(f"Aiutanti: in ascolto sulla porta {WORKER_PORT}")
    # Only LOCAL_DOWNLOADS of these download on the Pi: the others hand their link to a helper or wait.
    for _ in range(DOWNLOAD_THREADS):
        threading.Thread(target=queue_worker, daemon=True).start()
    _migrate_publish_targets()
    threading.Thread(target=poll_subscriptions, daemon=True).start()
    threading.Thread(target=watch_sponsor_deadlines, daemon=True).start()
    print("Bot partito...")
    _publish_commands()
    # Links sent while the bot restarted are still answered.
    bot.infinity_polling(skip_pending=False)


if __name__ == "__main__":
    main()
