import os
import types as pytypes

import pytest
import yt_dlp

import main
from yt_dlp_plugins.extractor import tiktok_fallback

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "fxtiktok_video.html")


@pytest.mark.parametrize("url, embed", [
    ("https://www.tiktok.com/@vincenzo.p/video/7702116227166014752", "https://tnktok.com/@vincenzo.p/video/7702116227166014752"),
    ("https://vm.tiktok.com/ZNdAm6Rjb/", "https://vm.tnktok.com/ZNdAm6Rjb/"),
    ("https://www.instagram.com/reel/DdjUoBbj8QK/?igsh=x", "https://www.oginstagram.com/reel/DdjUoBbj8QK/?igsh=x"),
    ("https://www.instagram.com/someone/p/DdjUoBbj8QK/", "https://www.oginstagram.com/someone/p/DdjUoBbj8QK/"),
    ("https://www.instagram.com/someone/", None),
    ("https://www.youtube.com/watch?v=x", None),
])
def test_embed_link_only_when_the_page_carries_a_video(monkeypatch, url, embed):
    asked = []
    page = '<meta property="og:video" content="https://cdn/v.mp4">'
    monkeypatch.setattr(main.requests, "get", lambda u, **k: asked.append(u) or pytypes.SimpleNamespace(ok=True, text=page, status_code=200))
    assert main._embed_link(url) == embed
    assert asked == ([embed] if embed else [])


def test_embed_service_without_video_is_not_sent(monkeypatch):
    monkeypatch.setattr(main.requests, "get", lambda u, **k: pytypes.SimpleNamespace(ok=True, text="<html></html>", status_code=200))
    assert main._embed_link("https://www.tiktok.com/@a/video/1") is None


def test_fxtiktok_page_gives_a_downloadable_format():
    ie = tiktok_fallback.TikTokIE(yt_dlp.YoutubeDL({"quiet": True}))
    ie._download_webpage = lambda url, video_id, *a, **k: open(FIXTURE, encoding="utf-8").read()
    info = tiktok_fallback._from_fxtiktok(ie, "https://tnktok.com/@i/video/7702116227166014752", "7702116227166014752")
    assert info["id"] == "7702116227166014752"
    assert info["uploader_id"] == "vincenzo.p" and info["uploader"] == "💫Enzo💫"
    assert info["title"].startswith("#Meme")
    assert info["webpage_url"] == "https://www.tiktok.com/@vincenzo.p/video/7702116227166014752"
    fmt, = info["formats"]
    assert fmt["url"] == "https://tnktok.com/generate/video/7702116227166014752.mp4" and (fmt["width"], fmt["height"]) == (576, 1024)


def test_plugin_replaces_the_tiktok_extractor():
    ydl = yt_dlp.YoutubeDL({"quiet": True})
    assert type(ydl.get_info_extractor("TikTok")).__name__ == "_TikTokFallbackIE"
    assert type(ydl.get_info_extractor("TikTokVM")).__name__ == "_TikTokVMFallbackIE"


def test_kktiktok_used_when_fxtiktok_has_no_video():
    ie = tiktok_fallback.TikTokIE(yt_dlp.YoutubeDL({"quiet": True}))
    ie._download_webpage = lambda *a, **k: "<html></html>"
    ie._request_webpage = lambda *a, **k: pytypes.SimpleNamespace(headers={"Content-Type": "video/mp4"})
    info = tiktok_fallback._from_fxtiktok(ie, "https://tnktok.com/@i/video/42", "42")
    assert info["formats"][0]["url"] == "https://kktiktok.com/@i/video/42"


def test_clear_error_when_no_service_has_the_video():
    ie = tiktok_fallback.TikTokIE(yt_dlp.YoutubeDL({"quiet": True}))
    ie._download_webpage = lambda *a, **k: None
    ie._request_webpage = lambda *a, **k: False
    with pytest.raises(yt_dlp.utils.ExtractorError, match="servizi alternativi"):
        tiktok_fallback._from_fxtiktok(ie, "https://tnktok.com/@i/video/42", "42")


def test_linkedin_cookies_are_not_sent(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n"
                       ".linkedin.com\tTRUE\t/\tTRUE\t2147483647\tli_at\tx\n"
                       ".www.linkedin.com\tTRUE\t/\tTRUE\t2147483647\tJSESSIONID\ty\n"
                       ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tz\n")
    monkeypatch.setattr(main, "COOKIES_FILE", str(cookies))
    with main._ydl({"quiet": True}) as ydl:
        assert not ydl.cookiejar.get_cookie_header("https://www.linkedin.com/posts/x-ugcPost-1-a")
        assert not ydl.cookiejar.get_cookie_header("https://linkedin.com/feed/update/1")
        assert ydl.cookiejar.get_cookie_header("https://www.youtube.com/watch?v=x") == "SID=z"
