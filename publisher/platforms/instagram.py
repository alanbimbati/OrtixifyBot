import json
import os
import time

import requests

from .. import config
from ..media import Video

# Instagram API with Instagram Login: a professional account, no Facebook Page needed.
API = f"https://graph.instagram.com/{config.INSTAGRAM_API_VERSION}"
UPLOAD = f"https://rupload.facebook.com/ig-api-upload/{config.INSTAGRAM_API_VERSION}"
CAPTION_MAX = 2200
HASHTAGS_MAX = 30
REEL_SECONDS = (3, 15 * 60)
STORY_SECONDS = (3, 60)
REEL_MAX_BYTES = 300 * 1024 * 1024
STORY_MAX_BYTES = 100 * 1024 * 1024
# Long-lived tokens last 60 days and can only be refreshed while still valid: the refreshed one lives in
# the data volume, since the .env on the Pi is never rewritten.
TOKEN_FILE = os.path.join(os.path.dirname(config.WORK_DIR), "instagram_token.json")
REFRESH_AFTER = 7 * 86400
_next_try = 0.0


def available() -> bool:
    return bool(config.INSTAGRAM_TOKEN and config.INSTAGRAM_USER_ID)


def _stored() -> dict:
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    # A token pasted in the .env after a new login wins over the one refreshed from the old login.
    return data if data.get("from_env") == config.INSTAGRAM_TOKEN else {}


def _token() -> str:
    return _stored().get("token") or config.INSTAGRAM_TOKEN


def keep_alive() -> None:
    """Refreshes the token once a week, so it never reaches its 60 days even without anything to publish."""
    global _next_try
    if not available() or time.time() < _next_try:
        return
    stored = _stored()
    if not stored:
        # First run with this token: the API refuses to refresh tokens younger than 24 hours.
        _save(config.INSTAGRAM_TOKEN, time.time() - REFRESH_AFTER + 86400)
        return
    if time.time() - stored["refreshed"] < REFRESH_AFTER:
        return
    # A failure is reported once every 6 hours, not at every poll.
    _next_try = time.time() + 6 * 3600
    r = _check(requests.get("https://graph.instagram.com/refresh_access_token", timeout=30,
                            params={"grant_type": "ig_refresh_token", "access_token": _token()}), "rinnovo token")
    _save(r.json()["access_token"], time.time())


def _save(token: str, refreshed: float) -> None:
    tmp = TOKEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"token": token, "refreshed": refreshed, "from_env": config.INSTAGRAM_TOKEN}, f)
    os.replace(tmp, TOKEN_FILE)


def _check(r: requests.Response, what: str) -> requests.Response:
    if r.status_code >= 400:
        try:
            error = r.json()["error"]
            detail = error.get("error_user_msg") or error.get("message")
        except (ValueError, KeyError, AttributeError):
            detail = r.text[:300]
        raise RuntimeError(f"Instagram, {what}: HTTP {r.status_code} {detail}")
    return r


def caption(text: str, hashtags: list[str]) -> str:
    tags = " ".join(f"#{h.lstrip('#')}" for h in hashtags[:HASHTAGS_MAX])
    body = text.strip()
    room = CAPTION_MAX - (len(tags) + 2 if tags else 0)
    if len(body) > room:
        body = body[:room - 1].rstrip() + "…"
    return f"{body}\n\n{tags}" if tags else body


def _publish(video: Video, media_type: str, text: str, upload_path) -> str:
    token = _token()
    params = {"media_type": media_type, "upload_type": "resumable", "access_token": token}
    if media_type == "REELS":
        params.update(caption=text, share_to_feed="true")
    container = _check(requests.post(f"{API}/{config.INSTAGRAM_USER_ID}/media", data=params, timeout=60),
                       "creazione contenitore").json()["id"]
    path = upload_path(video)
    with open(path, "rb") as f:
        _check(requests.post(f"{UPLOAD}/{container}", data=f, timeout=3600, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(os.path.getsize(path))}), "upload")
    # Instagram transcodes on its side before the container can be published.
    deadline = time.time() + 20 * 60
    while True:
        status = _check(requests.get(f"{API}/{container}", timeout=30, params={
            "fields": "status_code,status", "access_token": token}), "stato").json()
        if status.get("status_code") == "FINISHED":
            break
        if status.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram ha rifiutato il video: {status.get('status') or status['status_code']}")
        if time.time() > deadline:
            raise RuntimeError("Instagram non ha finito di elaborare il video entro 20 minuti")
        time.sleep(15)
    media_id = _check(requests.post(f"{API}/{config.INSTAGRAM_USER_ID}/media_publish", timeout=60, data={
        "creation_id": container, "access_token": token}), "pubblicazione").json()["id"]
    try:
        link = requests.get(f"{API}/{media_id}", timeout=30, params={"fields": "permalink", "access_token": token}).json()
        return link.get("permalink") or f"media {media_id}"
    except Exception:
        return f"media {media_id}"


def _fits(video: Video, limits: tuple[int, int], what: str) -> None:
    if not limits[0] <= video.duration <= limits[1]:
        raise RuntimeError(f"{what} Instagram: da {limits[0]} a {limits[1]} s, il video ne dura {video.duration:.0f}")


def post_reel(video: Video, text: str, upload_path) -> str:
    """upload_path(video, max_bytes) gives the file to upload: a smaller copy when the original is too big."""
    _fits(video, REEL_SECONDS, "Reel")
    return _publish(video, "REELS", text, lambda v: upload_path(v, REEL_MAX_BYTES))


def post_story(video: Video, upload_path) -> str:
    # Stories published through the API take no caption.
    _fits(video, STORY_SECONDS, "Storia")
    return _publish(video, "STORIES", "", lambda v: upload_path(v, STORY_MAX_BYTES))
