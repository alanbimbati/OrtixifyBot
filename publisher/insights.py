"""Sunday evening, privately to the author: the next topic to cover, chosen by Claude from the week's numbers."""
import html
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
import requests

from . import config
from .notify import notify
from .platforms import youtube

API = "https://www.googleapis.com/youtube/v3"
STATE = os.path.join(os.path.dirname(config.WORK_DIR), "insights_last_week.txt")
HISTORY = os.path.join(os.path.dirname(config.WORK_DIR), "insights_history.json")

SYSTEM = """You are the content strategist of an Italian YouTube + Telegram channel (Alan Bimbati: Bitcoin,
freedom, libertarian ideas, self-custody, free tech), made of long videos with 2 shorts each.
From the numbers you get, pick the ONE next topic for a new long video. Reason from the data: which
themes, angles, title styles and formats got views, watch time and subscribers per day since publishing
(a new video has had less time), and what the Telegram channel reacts to. Prefer a topic that extends
what works over repeating a video already made; never propose a topic already covered or already
proposed in previous weeks unless the data clearly asks for a follow-up. Say plainly when the numbers
are too few to be sure. Write in Italian, plain text for a Telegram message, at most 1500 characters:
- first line: «🎯 Prossimo argomento: <working title>»
- «Perché»: 2-3 lines citing the numbers that justify it
- «Aggancio»: the first sentence of the video
- «Short»: 2 short ideas from it, one line each
- «Alternative»: 2 other topics, one line each
- one line on what to change in titles or editing, if the data shows something."""


def _get(path: str, token: str, **params) -> dict:
    r = requests.get(f"{API}/{path}", params=params, timeout=60, headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    return r.json()


def youtube_numbers(token: str) -> tuple[dict, list[dict]]:
    channel = _get("channels", token, part="statistics,contentDetails", mine="true")["items"][0]
    uploads = channel["contentDetails"]["relatedPlaylists"]["uploads"]
    ids = [i["contentDetails"]["videoId"] for i in
           _get("playlistItems", token, part="contentDetails", maxResults=50, playlistId=uploads)["items"]]
    now = datetime.now(ZoneInfo("UTC"))
    videos = []
    for v in _get("videos", token, part="snippet,statistics,contentDetails,status", id=",".join(ids))["items"]:
        published = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
        if v["status"].get("privacyStatus") != "public" or published > now:
            continue
        s = v["statistics"]
        videos.append({
            "id": v["id"], "title": v["snippet"]["title"], "short": "#shorts" in v["snippet"]["title"].lower(),
            "published": published.date().isoformat(), "days_online": max((now - published).days, 1),
            "duration": v["contentDetails"]["duration"], "views": int(s.get("viewCount", 0)),
            "likes": int(s.get("likeCount", 0)), "comments": int(s.get("commentCount", 0)),
            "description_start": v["snippet"]["description"][:200],
        })
    return channel["statistics"], videos


def analytics(token: str, videos: list[dict]) -> str:
    """Watch time, retention and subscribers per video; empty until the login includes yt-analytics.readonly."""
    end = datetime.now().date()
    r = requests.get("https://youtubeanalytics.googleapis.com/v2/reports", timeout=60,
                     headers={"Authorization": f"Bearer {token}"}, params={
                         "ids": "channel==MINE", "startDate": (end - timedelta(days=90)).isoformat(),
                         "endDate": end.isoformat(), "dimensions": "video", "sort": "-views", "maxResults": 50,
                         "metrics": "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained"})
    if r.status_code == 403:
        return ""
    r.raise_for_status()
    body = r.json()
    names = [h["name"] for h in body.get("columnHeaders", [])]
    titles = {v["id"]: v["title"] for v in videos}
    rows = [dict(zip(names, row)) | {"title": titles.get(row[0], "")} for row in body.get("rows", [])]
    return json.dumps(rows, ensure_ascii=False)


def _views(text: str) -> int:
    m = re.match(r"([\d.,]+)\s*([KM]?)", text.strip())
    if not m:
        return 0
    n = float(m.group(1).replace(",", "."))
    return int(n * {"K": 1000, "M": 1_000_000}.get(m.group(2), 1))


def telegram_numbers() -> list[dict]:
    """Last ~20 channel posts with their views, from the public web preview (bots cannot read the history)."""
    page = requests.get(f"https://t.me/s/{config.TELEGRAM_CHANNEL.lstrip('@')}", timeout=60,
                        headers={"User-Agent": "Mozilla/5.0"}).text
    out = []
    for block in re.split(r'(?=<div class="tgme_widget_message_wrap)', page)[1:]:
        when = re.search(r'<time datetime="([^"]+)"', block)
        views = re.search(r'<span class="tgme_widget_message_views">([^<]+)</span>', block)
        body = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", " ", body.group(1))).strip() if body else ""
        if when and views:
            out.append({"date": when.group(1)[:10], "views": _views(views.group(1)), "text": text[:120]})
    return out


def _history() -> list[dict]:
    try:
        with open(HISTORY) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def suggest() -> str:
    token = youtube._access_token()
    channel, videos = youtube_numbers(token)
    deep = analytics(token, videos)
    user = (f"Today: {datetime.now(ZoneInfo(config.TIMEZONE)).date()}\n\n"
            f"<channel>{json.dumps(channel)}</channel>\n\n"
            f"<youtube_videos>{json.dumps(videos, ensure_ascii=False)}</youtube_videos>\n\n"
            + (f"<youtube_analytics_90_days>{deep}</youtube_analytics_90_days>\n\n" if deep else
               "(YouTube Analytics not authorised yet: only public counts.)\n\n")
            + f"<telegram_posts>{json.dumps(telegram_numbers(), ensure_ascii=False)}</telegram_posts>\n\n"
            f"<previous_suggestions>{json.dumps(_history()[-8:], ensure_ascii=False)}</previous_suggestions>")
    response = anthropic.Anthropic().beta.messages.create(
        model=config.CLAUDE_MODEL, max_tokens=8000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        system=SYSTEM, output_config={"effort": "high"}, messages=[{"role": "user", "content": user}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined: {response.stop_details}")
    text = next(b.text for b in response.content if b.type == "text").strip()
    history = _history() + [{"date": datetime.now().date().isoformat(), "suggestion": text.splitlines()[0]}]
    with open(HISTORY, "w") as f:
        json.dump(history[-52:], f, ensure_ascii=False)
    return text


def maybe_send(now: datetime | None = None) -> bool:
    """Sunday from 20:00 (Italian time), once a week."""
    if not youtube.available():
        return False
    now = now or datetime.now(ZoneInfo(config.TIMEZONE))
    week = now.strftime("%G-W%V")
    if now.weekday() != 6 or now.hour < 20 or (os.path.exists(STATE) and open(STATE).read().strip() == week):
        return False
    with open(STATE, "w") as f:
        f.write(week)
    notify(suggest())
    return True
