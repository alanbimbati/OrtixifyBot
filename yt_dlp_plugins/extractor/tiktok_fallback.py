# TikTok asks this server's IP to log in even for public videos: fxTikTok (tnktok.com) still hands out the file.
import re
import urllib.parse

from yt_dlp.extractor.tiktok import TikTokIE, TikTokVMIE
from yt_dlp.utils import ExtractorError, int_or_none

# fxTikTok answers link-preview bots with the video's meta tags, and browsers with a redirect to TikTok.
_FX_HEADERS = {"User-Agent": "TelegramBot (like TwitterBot)"}


def _from_fxtiktok(ie, page_url, video_id):
    page = ie._download_webpage(page_url, video_id, "Asking fxTikTok for the video", headers=_FX_HEADERS)

    def meta(name):
        return ie._html_search_meta(name, page, default=None)

    video = meta("og:video")
    if not video:
        raise ExtractorError("TikTok chiede il login e nemmeno fxTikTok ha questo video", expected=True)
    canonical = meta("og:url") or page_url
    video_id = ie._search_regex(r"/video/(\d+)", canonical, "video id", default=video_id)
    # "Name (@handle)"
    author = re.match(r"(?P<name>.*?)\s*\(@(?P<handle>[^)]+)\)\s*$", meta("og:title") or "")
    caption = (meta("og:description") or "").strip()
    return {
        "id": video_id,
        "title": caption[:100] or (f"TikTok di @{author['handle']}" if author else f"TikTok {video_id}"),
        "description": caption,
        "uploader": author["name"] if author else None,
        "uploader_id": author["handle"] if author else None,
        "webpage_url": canonical,
        "formats": [{
            "url": video, "format_id": "fxtiktok", "ext": "mp4", "vcodec": "h264", "acodec": "aac",
            "width": int_or_none(meta("og:video:width")), "height": int_or_none(meta("og:video:height")),
            "http_headers": _FX_HEADERS,
        }],
    }


class _TikTokFallbackIE(TikTokIE, plugin_name="fxtiktok"):
    def _real_extract(self, url):
        try:
            return super()._real_extract(url)
        except ExtractorError as e:
            if "requiring login" not in str(e):
                raise
        video_id = self._match_id(url)
        self.report_warning("TikTok requires a login from this IP: taking the video from fxTikTok", video_id)
        # fxTikTok accepts any handle in front of the id.
        return _from_fxtiktok(self, f"https://tnktok.com/@i/video/{video_id}", video_id)


class _TikTokVMFallbackIE(TikTokVMIE, plugin_name="fxtiktok"):
    def _real_extract(self, url):
        try:
            result = super()._real_extract(url)
        except ExtractorError:
            result = None
        target = (result or {}).get("url") or ""
        if result and urllib.parse.urlparse(target).path.rstrip("/") != "/login":
            return result
        # The login page still names the video it stands in front of.
        wanted = urllib.parse.parse_qs(urllib.parse.urlparse(target).query).get("redirect_url", [""])[0]
        if TikTokIE.suitable(wanted):
            return self.url_result(wanted, TikTokIE)
        code = self._match_id(url)
        sub = urllib.parse.urlparse(url).netloc.split(".")[0]
        page = f"https://{sub}.tnktok.com/{code}/" if sub in ("vm", "vt") else f"https://tnktok.com/t/{code}/"
        return _from_fxtiktok(self, page, code)
