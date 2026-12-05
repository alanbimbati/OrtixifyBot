import html
import json
import re
import subprocess

import requests

from .. import config
from ..media import Video

CHANNEL_URL = "https://t.me/AlanBimbatiBlog"
YOUTUBE_LINK = re.compile(r"https://(?:youtu\.be/|(?:www\.)?youtube\.com/(?:watch\?v=|shorts/))[\w-]+")


def available() -> bool:
    return bool(config.BOT_TOKEN and config.TELEGRAM_CHANNEL)


def _credits(lines: list[str]) -> str:
    # CC licences need attribution even in a channel post; public domain does not, and the YouTube block is too long.
    photos, music, quotes = [], "", ""
    for line in lines:
        m = re.match(r"-\s*(.+?)\s+–\s+(.+?)\s+–\s+(.+)$", line.strip())
        if m and not re.search(r"public domain|pubblico dominio|cc0", m.group(3), re.I):
            author = re.sub(r" \(.*\)$", "", m.group(2))
            if f"{author} ({m.group(3)})" not in photos:
                photos.append(f"{author} ({m.group(3)})")
        elif line.lower().startswith("musica:"):
            music = "🎵 Musica: " + line.split(":", 1)[1].strip()
        elif line.lower().startswith("citazioni:"):
            quotes = "💬 Citazioni: " + line.split(":", 1)[1].strip()
    return "\n".join(x for x in (music, "📷 Foto (Wikimedia Commons): " + ", ".join(photos) if photos else "", quotes) if x)


def parts(title: str, description: str) -> tuple[str, str, str]:
    """The Shorts text reshaped for the channel: title, body (Telegram HTML) and credits (plain lines)."""
    lines = description.splitlines()
    intro = []
    for line in lines:
        if line.startswith(("🔗", "Fonti", "Crediti")):
            break
        intro.append(line)
    credits = lines[lines.index("Crediti") + 1:] if "Crediti" in lines else []
    tags = " ".join(t for t in (lines[-1].split() if lines and lines[-1].startswith("#") else []) if t.lower() != "#shorts")
    title = re.sub(r"\s*#shorts\b", "", title, flags=re.I).strip()
    body = "\n\n".join(p for p in (html.escape("\n".join(intro).strip()), tags) if p)
    return title, body, _credits(credits)


def split_text(text: str) -> tuple[str, str]:
    """A hand-written channel text: its first line is the title, the rest the body."""
    lines = text.strip().splitlines()
    title = html.unescape(re.sub(r"<[^>]+>", "", lines[0])).strip() if lines else ""
    return title, "\n".join(lines[1:]).strip()


_LABELLED = re.compile(r"^([^\w\n]*)([^\n:<>]*\w[^\n:<>]*?):\s*(https?://[^\s<]+)[ \t]*$", re.M)
_BARE = re.compile(r"(?<![\"'>=])(https?://[^\s<]+)")


def _label(url: str) -> str:
    if YOUTUBE_LINK.match(url):
        return "Guarda su YouTube"
    host = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
    return host


def linkify(text: str) -> str:
    """Never a raw URL in a channel post: «Label: URL» becomes a linked label, any other URL a linked site name."""
    text = _LABELLED.sub(lambda m: f'{m.group(1)}<a href="{m.group(3)}">{m.group(2).strip()}</a>', text)
    return _BARE.sub(lambda m: f'<a href="{m.group(1)}">{_label(m.group(1))}</a>', text)


def with_youtube(text: str, youtube_url: str) -> tuple[str, str]:
    """The caption with the YouTube link in it, and the link the button opens (the long video when the text names it)."""
    found = YOUTUBE_LINK.search(text)
    if found:
        return text, found.group(0)
    if not youtube_url:
        return text, ""
    return f'{text}\n\n▶️ <a href="{youtube_url}">Guarda il video completo su YouTube</a>', youtube_url


def _buttons(youtube_url: str, nostr_url: str = "") -> str:
    rows = [[{"text": "▶️ Guarda su YouTube", "url": youtube_url}]] if youtube_url else []
    rows += [[{"text": "🟣 Guarda su Nostr", "url": nostr_url}]] if nostr_url else []
    return json.dumps({"inline_keyboard": rows + [[{"text": "📲 Seguimi sul canale", "url": CHANNEL_URL}]]})


def set_buttons(message_url: str, youtube_url: str, nostr_url: str) -> None:
    """Rewrites the buttons of a post already on the channel (sent by this bot)."""
    r = requests.post(f"{config.API_BASE_URL}/bot{config.BOT_TOKEN}/editMessageReplyMarkup", timeout=60, data={
        "chat_id": config.TELEGRAM_CHANNEL, "message_id": int(message_url.rstrip("/").rsplit("/", 1)[1]),
        "reply_markup": _buttons(youtube_url, nostr_url)})
    body = r.json()
    if not body.get("ok") and "not modified" not in (body.get("description") or ""):
        raise RuntimeError(f"Telegram: {body.get('description') or r.text[:300]}")


def rich_html(title: str, body: str, credits: str, video_id: str = "v") -> str:
    """Video, bold title, a paragraph opening with an emoji, then the credits in a dropdown closed by default."""
    paras = [x.strip() for x in re.split(r"\n\s*\n", body) if x.strip()]
    if paras and re.match(r"[\w«\"'(]", re.sub(r"<[^>]+>", "", paras[0])):
        paras[0] = "🎬 " + paras[0]
    out = [f'<video src="tg://video?id={video_id}"></video>', f"<p><b>{html.escape(title)}</b></p>"]
    out += [f"<p>{x.replace(chr(10), '<br>')}</p>" for x in paras]
    if credits:
        out.append("<details><summary>📜 Crediti</summary>"
                   + "".join(f"<p>{html.escape(c)}</p>" for c in credits.splitlines() if c.strip()) + "</details>")
    return "\n".join(out)


def post(video: Video, title: str, body: str, credits: str = "", youtube_url: str = "", cover: str | None = None,
         nostr_url: str = "") -> str:
    """A rich message, so the credits can sit in a dropdown; `cover` avoids the black first frame as preview."""
    body, button_url = with_youtube(body, youtube_url)
    media = {"type": "video", "media": "attach://video", "width": video.width, "height": video.height,
             "duration": round(video.duration), "supports_streaming": True}
    files = {"video": open(video.path, "rb")}
    if cover:
        # Telegram only makes its own small thumbnail for short files: a long video stays black until downloaded.
        thumb = cover.rsplit(".", 1)[0] + "-thumb.jpg"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", cover, "-vf",
                        "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "4", thumb], check=True)
        media.update(cover="attach://cover", thumbnail="attach://thumb")
        files.update(cover=open(cover, "rb"), thumb=open(thumb, "rb"))
    rich = {"html": rich_html(title, linkify(body), credits), "media": [{"id": "v", "media": media}]}
    try:
        r = requests.post(f"{config.API_BASE_URL}/bot{config.BOT_TOKEN}/sendRichMessage", timeout=600, data={
            "chat_id": config.TELEGRAM_CHANNEL, "rich_message": json.dumps(rich), "reply_markup": _buttons(button_url, nostr_url),
        }, files=files)
    finally:
        for f in files.values():
            f.close()
    body = r.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram: {body.get('description') or r.text[:300]}")
    chat = body["result"]["chat"]
    return f"https://t.me/{chat.get('username') or 'c/' + str(chat['id'])[4:]}/{body['result']['message_id']}"
