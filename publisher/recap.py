"""Weekly recap on the Telegram channel, Sunday at noon: each video of the week with its shorts nested under it."""
import html
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from . import config, post_file

HEADER = "📌 Riepilogo della settimana"
HASHTAG = "#RiepilogoSettimanale"
STATE = os.path.join(os.path.dirname(config.WORK_DIR), "recap_last_week.txt")
# Readers are already in the channel: the button points to Nostr instead.
NOSTR_PROFILE = "https://njump.me/alan@alanbimbati.dev"
# Same cover every week (source: design/riepilogo.py, DesignCraft).
COVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "riepilogo.jpg")
MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"]
KIND = {"video": "📹 Video", "photo": "🖼 Foto", "document": "📎 File", "poll": "📊 Sondaggio", "voice": "🎙 Audio"}


def _channel() -> str:
    return config.TELEGRAM_CHANNEL.lstrip("@")


def _page(before: int | None) -> str:
    # Bots cannot read a channel's history; the public web preview of the channel can.
    url = f"https://t.me/s/{_channel()}" + (f"?before={before}" if before else "")
    return requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"}).text


def _title(text: str, kind: str) -> str:
    line = next((l.strip() for l in text.splitlines() if l.strip()), "") or KIND.get(kind, "Post")
    return line if len(line) <= 70 else line[:70].rsplit(" ", 1)[0] + "…"


def posts_since(start: datetime) -> list[tuple[int, datetime, str]]:
    out, before = {}, None
    while True:
        page = _page(before)
        blocks = re.split(r'(?=<div class="tgme_widget_message_wrap)', page)[1:]
        ids = []
        for b in blocks:
            pid, when = re.search(rf'data-post="{_channel()}/(\d+)"', b), re.search(r'<time datetime="([^"]+)"', b)
            if not (pid and when):
                continue
            ids.append(int(pid.group(1)))
            at = datetime.fromisoformat(when.group(1))
            body = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', b, re.S)
            text = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", body.group(1)))) if body else ""
            kind = next((k for k in KIND if f"tgme_widget_message_{k}" in b), "")
            if at >= start and not text.startswith(HEADER):
                # Rich messages may have no text block in the web preview: their title comes from the publisher.
                out[int(pid.group(1))] = (at, _title(text, kind) if text.strip() or kind else "")
        times = [datetime.fromisoformat(t) for t in re.findall(r'<time datetime="([^"]+)"', page)]
        if not ids or min(ids) <= 1 or not times or min(times) < start:
            break
        before = min(ids)
    return [(pid, at, title) for pid, (at, title) in sorted(out.items())]


YT_ID = re.compile(r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/))([\w-]{11})")


def _folders() -> list[str]:
    roots = [config.WATCH_DIR, os.path.join(config.WATCH_DIR, "_pubblicati")]
    return [os.path.join(r, n) for r in roots if os.path.isdir(r) for n in sorted(os.listdir(r))
            if not n.startswith((".", "_")) and os.path.isdir(os.path.join(r, n))]


def catalogue() -> tuple[dict[str, tuple[str, int | None]], dict[int, tuple[str, str]]]:
    """From the publisher's folders: long videos by YouTube id (title, channel post), and per channel post
    the long video it belongs to plus its title. A folder without its own YouTube video is a short of the
    long video its text links to."""
    longs, posts = {}, {}
    for folder in _folders():
        post, done = post_file.read_post(folder) or {}, post_file.read_state(folder).get("piattaforme") or {}
        tg = re.search(r"/(\d+)$", (done.get("telegram") or {}).get("url") or "")
        own = YT_ID.search((done.get("youtube") or {}).get("url") or "")
        if own:
            title = (post.get("youtube") or {}).get("title") or ""
            longs[own.group(1)] = (title, int(tg.group(1)) if tg else None)
            if tg:
                posts[int(tg.group(1))] = (own.group(1), "")
            continue
        if not tg:
            continue
        shorts, text = post.get("shorts") or {}, (post.get("telegram") or {}).get("text") or ""
        short_id = YT_ID.search((done.get("shorts") or {}).get("url") or "")
        linked = [i for i in YT_ID.findall(shorts.get("description", "") + "\n" + text)
                  if not short_id or i != short_id.group(1)]
        title = re.sub(r"\s*#shorts\b", "", shorts.get("title", ""), flags=re.I).strip()
        if not title and text:
            title = html.unescape(re.sub(r"<[^>]+>", "", text.strip().splitlines()[0])).strip()
        posts[int(tg.group(1))] = (linked[0] if linked else "", title)
    return longs, posts


def _range(start: datetime, end: datetime) -> str:
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS[end.month - 1]}"
    return f"{start.day} {MONTHS[start.month - 1]} – {end.day} {MONTHS[end.month - 1]}"


def _link(pid: int, title: str) -> str:
    return f'<a href="https://t.me/{_channel()}/{pid}">{html.escape(title)}</a>'


def message(posts: list[tuple[int, datetime, str]], start: datetime, end: datetime, longs: dict | None = None,
            known: dict | None = None) -> str:
    """Rich-message HTML: one item per video (linked to its channel post, even an older one), its shorts nested."""
    longs, known = longs or {}, known or {}
    groups, others = {}, []
    for pid, _, scraped in posts:
        video, title = known.get(pid, ("", ""))
        if video:
            groups.setdefault(video, [])
            if title:
                groups[video].append(_link(pid, title))
        elif title or scraped:
            others.append(_link(pid, title or scraped))
    items = []
    for video, shorts in groups.items():
        title, pid = longs.get(video, ("", None))
        head = _link(pid, f"📹 {title or 'Video'}") if pid else \
            f'<a href="https://youtu.be/{video}">📹 {html.escape(title or "Video su YouTube")}</a>'
        sub = f"<ul>{''.join(f'<li>{s}</li>' for s in shorts)}</ul>" if shorts else ""
        items.append(f"<li>{head}{sub}</li>")
    out = [f"<p><b>{HEADER}</b> ({_range(start, end)})</p>",
           "<p>Te li sei persi? Ecco i video di questa settimana, ognuno con i suoi short:</p>" if items else
           "<p>Te li sei persi? Ecco tutti i post di questa settimana:</p>"]
    if items:
        out.append(f"<ul>{''.join(items)}</ul>")
    if others:
        out += ["<p><b>Altri post</b></p>" if items else "", f"<ul>{''.join(f'<li>{o}</li>' for o in others)}</ul>"]
    out.append(f"<p>{HASHTAG}</p>")
    return "\n".join(x for x in out if x)


def maybe_post(now: datetime | None = None) -> str:
    """Sunday from 12:00 (Italian time), once a week; returns the post link or ''."""
    if not (config.BOT_TOKEN and config.TELEGRAM_CHANNEL):
        return ""
    tz = ZoneInfo(config.TIMEZONE)
    now = now or datetime.now(tz)
    week = now.strftime("%G-W%V")
    if now.weekday() != 6 or now.hour < 12 or (os.path.exists(STATE) and open(STATE).read().strip() == week):
        return ""
    start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    posts = posts_since(start)
    with open(STATE, "w") as f:
        f.write(week)
    if not posts:
        return ""
    longs, known = catalogue()
    text = message(posts, start, now, longs, known)
    body = _send(text, with_cover=os.path.exists(COVER))
    if not body.get("ok") and os.path.exists(COVER):
        print(f"riepilogo settimanale: copertina rifiutata ({body.get('description')}), lo mando senza")
        body = _send(text, with_cover=False)
    if not body.get("ok"):
        raise RuntimeError(f"riepilogo settimanale: {body.get('description') or body}")
    return f"https://t.me/{_channel()}/{body['result']['message_id']}"


def _send(text: str, with_cover: bool, chat: str = "") -> dict:
    rich, files = {"html": text}, None
    if with_cover:
        rich = {"html": '<img src="tg://photo?id=cover">' + text,
                "media": [{"id": "cover", "media": {"type": "photo", "media": "attach://cover"}}]}
        with open(COVER, "rb") as f:
            files = {"cover": ("riepilogo.jpg", f.read(), "image/jpeg")}
    r = requests.post(f"{config.API_BASE_URL}/bot{config.BOT_TOKEN}/sendRichMessage", timeout=120, files=files, data={
        "chat_id": chat or config.TELEGRAM_CHANNEL, "rich_message": json.dumps(rich),
        "reply_markup": json.dumps({"inline_keyboard": [[{"text": "🟣 Seguimi su Nostr", "url": NOSTR_PROFILE}]]}),
    })
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": r.text[:300]}
