"""Publishes a horizontal + vertical video pair dropped in a Syncthing folder, after the author approves Claude's texts."""
import os
import re
import shutil
import time
import traceback
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, insights, media, post_file, recap, texts
from .media import Video
from .notify import notify
from .platforms import instagram, nostr, telegram, telegram_story, youtube

ORDER = ["youtube", "shorts", "nostr", "nostr_storia", "instagram", "instagram_storia", "telegram", "storia"]
# No scheduled posts on these: they wait here until `programma`.
WAIT_FOR_SCHEDULE = ("nostr", "nostr_storia", "instagram", "instagram_storia", "telegram", "storia")
# Alan's rule: one video a day on the channel (post and/or its story), nothing at weekends or on holidays;
# on Sunday only the weekly recap goes out.
ONE_PER_DAY = ("telegram", "storia")
# Italian public holidays besides Easter Monday.
HOLIDAYS = {(1, 1), (1, 6), (4, 25), (5, 1), (6, 2), (8, 15), (11, 1), (12, 8), (12, 25), (12, 26)}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_sizes: dict[str, tuple[int, float]] = {}


def _videos(folder: str) -> list[str] | None:
    """The folder's videos once they have stopped growing; None while Syncthing is still writing."""
    names = os.listdir(folder)
    if any(".syncthing." in n or n.endswith(".tmp") for n in names if not n.startswith(".post") and not n.startswith(".stato")):
        return None
    paths = [os.path.join(folder, n) for n in names
             if not n.startswith(".") and os.path.splitext(n)[1].lower() in media.VIDEO_EXTS]
    now = time.time()
    ready = bool(paths)
    for p in paths:
        size = os.path.getsize(p)
        last = _sizes.get(p)
        if not last or last[0] != size:
            _sizes[p] = (size, now)
            ready = False
        elif now - last[1] < config.STABLE_SECONDS:
            ready = False
    return paths if ready else None


def _pick(paths: list[str]) -> tuple[Video | None, Video | None]:
    probed = [media.probe(p) for p in paths]
    horizontal = max((v for v in probed if not v.vertical), key=lambda v: v.size, default=None)
    vertical = max((v for v in probed if v.vertical), key=lambda v: v.size, default=None)
    return horizontal, vertical


def _workdir(folder: str) -> str:
    path = os.path.join(config.WORK_DIR, os.path.basename(folder))
    os.makedirs(path, exist_ok=True)
    return path


AVAILABLE = {"youtube": lambda: youtube.available(), "shorts": lambda: youtube.available(),
             "nostr": lambda: nostr.available(), "nostr_storia": lambda: nostr.available(),
             "instagram": lambda: instagram.available(), "instagram_storia": lambda: instagram.available(),
             "telegram": lambda: telegram.available(), "storia": lambda: telegram_story.available()}


def _applicable(horizontal: Video | None, vertical: Video | None) -> list[str]:
    # Listed even without credentials: the author sees what is missing, and a retry picks it up once added.
    wanted = {
        "youtube": horizontal is not None,
        "shorts": vertical is not None and vertical.duration <= config.SHORTS_MAX_SECONDS,
        "nostr": horizontal is not None,
        "nostr_storia": vertical is not None,
        "instagram": (vertical or horizontal) is not None,
        "instagram_storia": vertical is not None and vertical.duration <= instagram.STORY_SECONDS[1],
        # Opt-in: the channel gets only what the author adds to `piattaforme` by hand.
        "telegram": False,
        "storia": False,
    }
    return [p for p in ORDER if wanted.get(p, True)]


def prepare(folder: str, paths: list[str]) -> None:
    name = os.path.basename(folder)
    post_file.write_state(folder, {"fase": "trascrizione"})
    horizontal, vertical = _pick(paths)
    source = horizontal or vertical
    transcript, language = post_file.read_subtitles(folder)
    if not transcript:
        audio = media.extract_audio(source.path, os.path.join(_workdir(folder), "audio.wav"), config.WHISPER_MAX_SECONDS)
        from .transcribe import transcribe  # heavy import, only when there is something to transcribe
        transcript, language = transcribe(audio)
    post_file.write_transcript(folder, transcript)
    post_file.write_state(folder, {"fase": "testi", "lingua": language})
    durations = {("vertical" if v.vertical else "horizontal"): v.duration for v in (horizontal, vertical) if v}
    written = texts.write_posts(transcript, language, post_file.read_notes(folder), durations)
    platforms = _applicable(horizontal, vertical)
    post_file.write_post(folder, platforms, written)
    post_file.write_state(folder, {"fase": "in_approvazione", "lingua": language, "piattaforme": {}})
    found = ", ".join(f"{'verticale' if v.vertical else 'orizzontale'} {v.dim} {v.duration:.0f}s"
                      for v in (horizontal, vertical) if v)
    notify(f"📝 {name}: testi pronti ({found}).\nControlla {name}/post.yaml e metti `pubblica: si`.\n"
                    f"Piattaforme: {', '.join(f'{p}' + ('' if AVAILABLE[p]() else ' (senza credenziali)') for p in platforms)}\n\n"
                    f"YouTube: {written['youtube']['title']}")


def _publish_at(post: dict) -> str:
    when = str(post.get("programma") or "").strip()
    if not when:
        return ""
    local = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(config.TIMEZONE))
    if local.timestamp() <= time.time() + 600:
        return ""
    return local.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


def _due(post: dict) -> bool:
    when = str(post.get("programma") or "").strip()
    return not when or datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(config.TIMEZONE)).timestamp() <= time.time()


def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _quiet_day(day: date) -> bool:
    return day.weekday() >= 5 or (day.month, day.day) in HOLIDAYS or day == _easter(day.year) + timedelta(days=1)


def _used_today(folder: str) -> bool:
    today = time.strftime("%Y-%m-%d")
    for root in (config.WATCH_DIR, config.DONE_DIR):
        for n in os.listdir(root) if os.path.isdir(root) else []:
            other = os.path.join(root, n)
            if other == folder or n.startswith(("_", ".")) or not os.path.isdir(other):
                continue
            done = post_file.read_state(other).get("piattaforme") or {}
            if any((done.get(p) or {}).get("url") and str(done[p].get("quando", "")).startswith(today) for p in ONE_PER_DAY):
                return True
    return False


def _held(platform: str, folder: str, post: dict) -> bool:
    """A channel post or story waits for the first free working day, at the time of day of its `programma`."""
    if platform not in ONE_PER_DAY:
        return False
    now = datetime.now(ZoneInfo(config.TIMEZONE))
    when = str(post.get("programma") or "").strip()
    early = bool(when) and now.strftime("%H:%M") < when[-5:]
    return early or _quiet_day(now.date()) or _used_today(folder)


def _waiting(folder: str, post: dict, pending: list[str]) -> list[str]:
    return [p for p in pending if p in WAIT_FOR_SCHEDULE and (not _due(post) or _held(p, folder, post))]


def _thumbnail_image(folder: str) -> str | None:
    images = [n for n in sorted(os.listdir(folder)) if n.lower().endswith(IMAGE_EXTS) and not n.startswith(".")]
    return media.jpeg(os.path.join(folder, images[0]), os.path.join(_workdir(folder), "miniatura.jpg")) if images else None


def _shorts_description(description: str, long_url: str) -> str:
    lines = [l.replace("{video_lungo}", long_url) for l in description.splitlines()
             if long_url or "{video_lungo}" not in l]
    return "\n".join(lines)


def _short_title(post: dict) -> str:
    return re.sub(r"\s*#shorts\b", "", (post.get("shorts") or {}).get("title", ""), flags=re.I).strip()


def _nostr_upload(video: Video, work: str) -> str:
    return media.shrink(video, os.path.join(work, f"nostr-{'v' if video.vertical else 'h'}.mp4"), config.BLOSSOM_MAX_BYTES)


def _instagram_upload(video: Video, work: str, max_bytes: int) -> str:
    return media.shrink(video, os.path.join(work, f"instagram-{'v' if video.vertical else 'h'}-{max_bytes >> 20}.mp4"), max_bytes)


def _instagram_text(post: dict) -> str:
    p = post.get("instagram") or {}
    if p.get("text"):
        return instagram.caption(p["text"], p.get("hashtags") or [])
    n = post.get("nostr") or {}
    if n.get("text"):
        return instagram.caption(n["text"], p.get("hashtags") or n.get("hashtags") or [])
    return instagram.caption(_short_title(post) or (post.get("youtube") or {}).get("title", ""), [])


def _telegram_texts(post: dict, done: dict) -> tuple[str, str, str, str]:
    p = post.get("telegram") or {}
    shorts = post.get("shorts") or {}
    title, body, credits = telegram.parts(shorts.get("title", ""), shorts.get("description", ""))
    if p.get("text"):
        title, body = telegram.split_text(p["text"])
    if not credits:
        credits = telegram.parts("", (post.get("youtube") or {}).get("description", ""))[2]
    return title, body, credits, (done.get("youtube") or done.get("shorts") or {}).get("url", "")


def _youtube_id(url: str) -> str:
    return re.split(r"[/=]", url.split("?si=")[0].rstrip("/"))[-1] if url else ""


def _nostr_url(done: dict, youtube_url: str) -> str:
    """The folder's own Nostr note, else the one of the published video the YouTube button points to.
    Stories (nostr_storia) expire, so they are never linked."""
    own = (done.get("nostr") or {}).get("url", "")
    if own or not youtube_url:
        return own.split()[0] if own else ""
    for root in (config.WATCH_DIR, config.DONE_DIR):
        for entry in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            other = post_file.read_state(os.path.join(root, entry)).get("piattaforme") or {}
            if _youtube_id((other.get("youtube") or {}).get("url", "")) == _youtube_id(youtube_url):
                url = (other.get("nostr") or {}).get("url", "")
                if url:
                    return url.split()[0]
    return ""


def refresh_telegram_buttons(only: str = "", apply: bool = True) -> list[tuple[str, str, str]]:
    """Adds the Nostr button to the channel posts whose video reached Nostr after them (`only`: just that note).
    Returns (folder, Telegram post, Nostr link) for each post it touched."""
    touched = []
    for root in (config.WATCH_DIR, config.DONE_DIR):
        for entry in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            folder = os.path.join(root, entry)
            post, done = post_file.read_post(folder), post_file.read_state(folder).get("piattaforme") or {}
            message = (done.get("telegram") or {}).get("url", "")
            if not post or not message:
                continue
            _, body, _, youtube_url = _telegram_texts(post, done)
            button_url = telegram.with_youtube(body, youtube_url)[1]
            nostr_url = _nostr_url(done, button_url)
            if nostr_url and (not only or nostr_url == only):
                try:
                    if apply:
                        telegram.set_buttons(message, button_url, nostr_url)
                except RuntimeError as e:
                    # A post deleted from the channel by hand (then usually posted again) has nothing left to edit.
                    if "message to edit not found" not in str(e):
                        raise
                    nostr_url = "post cancellato dal canale"
                touched.append((entry, message, nostr_url))
    return touched


def _publish_one(platform: str, folder: str, post: dict, language: str, done: dict,
                 horizontal: Video | None, vertical: Video | None) -> tuple[str, list[str]]:
    if not AVAILABLE[platform]():
        raise RuntimeError("credenziali mancanti nel .env del Pi")
    work = _workdir(folder)
    if platform == "youtube":
        p = post["youtube"]
        return youtube.publish(
            horizontal.path, title=p["title"], description=p["description"], tags=p.get("tags") or [],
            category=str(p.get("category") or "22"), language=language, publish_at=_publish_at(post),
            srt=post_file.srt_for(folder, horizontal.duration), thumbnail=_thumbnail_image(folder),
            playlist=str(post.get("playlist") or "").strip(),
        )
    if platform == "shorts":
        p = post["shorts"]
        title = p["title"] if "#shorts" in p["title"].lower() else f"{p['title']} #Shorts"
        description = _shorts_description(p["description"], (done.get("youtube") or {}).get("url", ""))
        return youtube.publish(
            vertical.path, title=title, description=description, tags=post["youtube"].get("tags") or [],
            category=str(post["youtube"].get("category") or "22"), language=language,
            publish_at=_publish_at(post), srt=post_file.srt_for(folder, vertical.duration),
        )
    if platform == "nostr":
        if not horizontal:
            raise RuntimeError("nessun video orizzontale nella cartella (per il verticale c'è nostr_storia)")
        thumb = media.thumbnail(horizontal, os.path.join(work, "thumb-h.jpg"))
        return nostr.post_video(horizontal, post["nostr"], thumb, lambda v: _nostr_upload(v, work)), []
    if platform == "nostr_storia":
        if not vertical:
            raise RuntimeError("nessun video verticale nella cartella")
        p = post.get("nostr_storia") or {}
        caption = p.get("text") or _short_title(post) or post["nostr"]["title"]
        hashtags = p.get("hashtags") or (post.get("nostr") or {}).get("hashtags") or []
        thumb = media.thumbnail(vertical, os.path.join(work, "thumb-v.jpg"))
        return nostr.post_story(vertical, caption, hashtags, thumb, lambda v: _nostr_upload(v, work)), []
    if platform == "instagram":
        # Instagram is vertical first: the 9:16 cut when there is one.
        return instagram.post_reel(vertical or horizontal, _instagram_text(post),
                                   lambda v, limit: _instagram_upload(v, work, limit)), []
    if platform == "instagram_storia":
        if not vertical:
            raise RuntimeError("nessun video verticale nella cartella")
        return instagram.post_story(vertical, lambda v, limit: _instagram_upload(v, work, limit)), []
    if platform == "telegram":
        title, body, credits, youtube_url = _telegram_texts(post, done)
        video = vertical or horizontal
        cover = _thumbnail_image(folder) or media.thumbnail(video, os.path.join(work, "cover.jpg"))
        nostr_url = _nostr_url(done, telegram.with_youtube(body, youtube_url)[1])
        return telegram.post(video, title, body, credits, youtube_url, cover, nostr_url), []
    if platform == "storia":
        p = post.get("storia") or {}
        caption = p.get("text") or _short_title(post)
        return telegram_story.post(vertical, caption), []
    raise ValueError(f"piattaforma sconosciuta: {platform}")


def publish(folder: str, post: dict, state: dict, paths: list[str]) -> None:
    name = os.path.basename(folder)
    done = state.setdefault("piattaforme", {})
    pending = [p for p in post.get("piattaforme") or [] if not (done.get(p) or {}).get("url")]
    waiting = _waiting(folder, post, pending)
    pending = [p for p in pending if p not in waiting]
    horizontal, vertical = _pick(paths)
    state["fase"] = "pubblicazione"
    state["tentativo_su_post_salvato_il"] = post_file.post_mtime(folder)
    post_file.write_state(folder, state)
    for platform in pending:
        try:
            url, warnings = _publish_one(platform, folder, post, state.get("lingua", "it"), done, horizontal, vertical)
            done[platform] = {"url": url, "quando": time.strftime("%Y-%m-%d %H:%M")}
            if platform == "nostr":
                post_file.write_state(folder, state)
                try:
                    refresh_telegram_buttons(url.split()[0])
                except Exception as e:
                    done[platform]["avvisi"] = [f"bottone Nostr sui post Telegram: {e}"]
            if warnings:
                done[platform]["avvisi"] = warnings
        except Exception as e:
            traceback.print_exc()
            done[platform] = {"errore": str(e)[:500], "quando": time.strftime("%Y-%m-%d %H:%M")}
        post_file.write_state(folder, state)

    failed = [p for p in pending if "errore" in done[p]]
    lines = [f"{'✅' if 'url' in done[p] else '❌'} {p}: {done[p].get('url') or done[p].get('errore')}"
             + "".join(f"\n   ⚠️ {w}" for w in done[p].get("avvisi", []))
             for p in post.get("piattaforme") or [] if p in done]
    if failed:
        state["fase"] = "errori"
        post_file.write_state(folder, state)
        notify(f"⚠️ {name}: pubblicazione parziale\n" + "\n".join(lines)
                        + "\n\nSalva di nuovo post.yaml per riprovare solo quelle fallite.")
        return
    if waiting:
        state["fase"] = "programmato"
        post_file.write_state(folder, state)
        if pending:
            notify(f"🕒 {name}: {', '.join(waiting)} alle {post['programma']}\n" + "\n".join(lines))
        return
    state["fase"] = "pubblicato"
    post_file.write_state(folder, state)
    os.makedirs(config.DONE_DIR, exist_ok=True)
    target = os.path.join(config.DONE_DIR, name)
    if os.path.exists(target):
        target += time.strftime("-%Y%m%d-%H%M%S")
    shutil.move(folder, target)
    shutil.rmtree(_workdir(folder), ignore_errors=True)
    notify(f"🚀 {name}: pubblicato\n" + "\n".join(lines))


def handle(folder: str) -> None:
    paths = _videos(folder)
    if paths is None:
        return
    post = post_file.read_post(folder)
    state = post_file.read_state(folder)
    if post is None:
        if state.get("fase") != "errore":
            prepare(folder, paths)
        return
    if not post_file.approved(post):
        return
    # A failure is retried only when the author saves post.yaml again, never in a loop.
    if state.get("fase") in ("errori", "errore", "pubblicazione") and state.get("tentativo_su_post_salvato_il", 0) >= post_file.post_mtime(folder):
        return
    if state.get("fase") == "programmato" and state.get("tentativo_su_post_salvato_il", 0) >= post_file.post_mtime(folder):
        done = state.get("piattaforme") or {}
        pending = [p for p in post.get("piattaforme") or [] if not (done.get(p) or {}).get("url")]
        if len(_waiting(folder, post, pending)) == len(pending):
            return
    publish(folder, post, state, paths)


def main() -> None:
    os.makedirs(config.WORK_DIR, exist_ok=True)
    print(f"Watching {config.WATCH_DIR}; platforms: youtube={youtube.available()} "
          f"nostr={nostr.available()} instagram={instagram.available()} telegram={telegram.available()}")
    while True:
        try:
            instagram.keep_alive()
        except Exception as e:
            traceback.print_exc()
            notify(f"❌ Rinnovo token Instagram: {e}")
        try:
            link = recap.maybe_post()
            if link:
                notify(f"📌 Riepilogo settimanale pubblicato: {link}")
        except Exception as e:
            traceback.print_exc()
            notify(f"❌ Riepilogo settimanale: {e}")
        try:
            insights.maybe_send()
        except Exception as e:
            traceback.print_exc()
            notify(f"❌ Prossimo argomento della settimana: {e}")
        for entry in sorted(os.listdir(config.WATCH_DIR)):
            folder = os.path.join(config.WATCH_DIR, entry)
            if entry.startswith(("_", ".")) or not os.path.isdir(folder):
                continue
            try:
                handle(folder)
            except Exception as e:
                traceback.print_exc()
                retry = f"Cancella {entry}/stato.yaml per riprovare."
                if os.path.isdir(folder):
                    # Merged, not replaced: the links of what is already published must survive.
                    state = post_file.read_state(folder)
                    state.update(fase="errore", errore=str(e)[:1000])
                    if post_file.read_post(folder) is not None:
                        state["tentativo_su_post_salvato_il"] = post_file.post_mtime(folder)
                        retry = f"Salva di nuovo {entry}/post.yaml per riprovare."
                    post_file.write_state(folder, state)
                notify(f"❌ {entry}: {e}\n{retry}")
        time.sleep(config.POLL_SECONDS)


if __name__ == "__main__":
    main()
