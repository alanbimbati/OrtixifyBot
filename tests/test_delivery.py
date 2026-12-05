import json
import types as pytypes

import pytest

import articles
import main


def _message(kind="private", chat_id=5, sender_id=5, is_bot=False, sender_chat=None):
    return pytypes.SimpleNamespace(chat=pytypes.SimpleNamespace(id=chat_id, type=kind, title="G"),
                                   from_user=pytypes.SimpleNamespace(id=sender_id, is_bot=is_bot), sender_chat=sender_chat,
                                   message_id=9, is_topic_message=False)


@pytest.mark.parametrize("kind", ["private", "supergroup"])
def test_one_board_per_message_closed_after_the_last_link(monkeypatch, kind):
    calls = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, **k: calls.append((method, data))
                        or {"message_id": 11, "ephemeral_message_id": 77})
    monkeypatch.setattr(main, "_append_sponsor", lambda text, **k: text)
    board = main.StatusBoard(_message(kind, 5 if kind == "private" else -100))
    urls = [f"https://rumble.com/v{i}.html" for i in range(3)]
    for u in urls:
        board.set(u, "in coda")
    board.finish(urls[0], "✅")  # before seal: must not close
    board.seal()
    board.finish(urls[1], "✅")
    board.finish(urls[2], "✅")
    board.set(urls[2], "late")  # after close: ignored

    methods = [m for m, _ in calls]
    assert methods[0] == "sendMessage" and methods.count("sendMessage") == 1
    if kind == "private":
        assert methods[-1] == "deleteMessage"
    else:
        assert json.loads(calls[0][1]["ephemeral_message_parameters"]) == {"receiver_user_id": 5}
        assert methods[-1] == "deleteEphemeralMessage"


def test_group_board_keeps_the_outcome_when_a_link_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, **k: calls.append((method, data))
                        or {"ephemeral_message_id": 77})
    board = main.StatusBoard(_message("supergroup", -100), sealed=True)
    board.set("https://a.com/x", "in coda")
    board.finish("https://a.com/x", "❌")
    assert calls[-1][0] == "editEphemeralMessageText" and calls[-1][1]["text"].startswith("Download finiti")


def test_blocked_chat_stops_further_sends(monkeypatch):
    posts = []

    class Resp:
        status_code = 403

        def json(self):
            return {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}

    monkeypatch.undo()  # the real _tg_post, with a fake HTTP layer
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: posts.append(1) or Resp())
    monkeypatch.setattr(main, "_unreachable_chats", set())
    for _ in range(3):
        with pytest.raises(main.ChatUnreachable):
            main._tg_post("sendVideo", {"chat_id": 42}, timeout_s=5)
    assert posts == [1] and not main._plain_emoji_chats & {"42"}


@pytest.mark.parametrize("error, url, no_video", [
    ("ERROR: [Instagram] X: There is no video in this post", "https://www.instagram.com/p/X/", True),
    ("ERROR: [Instagram] X: No video formats found!", "https://www.instagram.com/p/X/", True),
    ("ERROR: [youtube] X: No video formats found!", "https://www.youtube.com/watch?v=X", False),
    ("ERROR: [Instagram] X: Instagram sent an empty media response", "https://www.instagram.com/reel/X/", False),
])
def test_no_video_detection(error, url, no_video):
    assert main._no_video(url, Exception(error)) is no_video


@pytest.mark.parametrize("error, permanent", [
    ("ERROR: [suno] x: Suno non permette più di scaricare questa canzone", True),
    ("Unable to download webpage: HTTP Error 403: Forbidden", True),
    ("ERROR: [youtube] x: Video unavailable", True),
    ("HTTPSConnectionPool(host='rr1.googlevideo.com'): Read timed out.", False),
])
def test_retry_offered_only_for_transient_errors(error, permanent):
    assert bool(main._PERMANENT_RE.search(error)) is permanent


def test_page_with_malformed_charset_is_still_read():
    resp = pytypes.SimpleNamespace(encoding="utf-8,.x%7bposition%3aabsolute%7d", content="perché".encode())
    assert articles._page_text(resp) == "perché"


def test_instagram_carousel_read_from_embed_json(monkeypatch):
    media = {"__typename": "GraphSidecar", "owner": {"username": "orbita.post"},
             "edge_media_to_caption": {"edges": [{"node": {"text": "Mafia e politica"}}]},
             "edge_sidecar_to_children": {"edges": [
                 {"node": {"is_video": False, "display_url": "https://cdn/1.jpg"}},
                 {"node": {"is_video": True, "display_url": "https://cdn/2.jpg"}},
                 {"node": {"is_video": False, "display_url": "https://cdn/3.jpg"}}]}}
    context = json.dumps({"context": {"type": "GraphSidecar"}, "gql_data": {"shortcode_media": media}})
    page = '<script>{"isSidecar":true,"contextJSON":' + json.dumps(context) + ',"x":1}</script>'
    monkeypatch.setattr(articles, "_fetch", lambda url: pytypes.SimpleNamespace(ok=True, text=page))
    post = articles.instagram_post("https://www.instagram.com/p/DgXWvjNF_ft/?img_index=3")
    assert post == articles.InstagramPost("orbita.post", "Mafia e politica",
                                          [("photo", "https://cdn/1.jpg"), ("photo", "https://cdn/3.jpg")], complete=False)


def test_instagram_carousel_keeps_its_videos_in_order(monkeypatch):
    media = {"owner": {"username": "a"}, "edge_sidecar_to_children": {"edges": [
        {"node": {"is_video": True, "display_url": "https://cdn/v.jpg", "video_url": "https://cdn/v.mp4"}},
        {"node": {"is_video": False, "display_url": "https://cdn/p.jpg"}}]}}
    page = '"contextJSON":' + json.dumps(json.dumps({"gql_data": {"shortcode_media": media}}))
    monkeypatch.setattr(articles, "_fetch", lambda url: pytypes.SimpleNamespace(ok=True, text=page))
    post = articles.instagram_post("https://www.instagram.com/p/X/")
    assert post.media == [("video", "https://cdn/v.mp4"), ("photo", "https://cdn/p.jpg")] and post.complete


def _post_message():
    return pytypes.SimpleNamespace(chat=pytypes.SimpleNamespace(id=5, type="private"), message_id=9)


def test_post_with_several_pictures_is_one_swipeable_rich_message(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, files=None, **k: sent.append((method, data, files)) or {"message_id": 1})
    main._send_post(_post_message(), "<b>@a</b>\n\nriga 1\nriga 2", [("photo", b"P"), ("video", b"V"), ("photo", "https://x/3.jpg")])
    (method, data, files), = sent
    rich = json.loads(data["rich_message"])
    assert method == "sendRichMessage" and json.loads(data["reply_parameters"])["message_id"] == 9
    assert rich["html"] == ('<tg-slideshow><img src="tg://photo?id=m0"><video src="tg://video?id=m1"></video>'
                            '<img src="tg://photo?id=m2"></tg-slideshow><p><b>@a</b></p><p>riga 1<br>riga 2</p>')
    assert [m["media"]["media"] for m in rich["media"]] == ["attach://m0", "attach://m1", "https://x/3.jpg"]
    assert sorted(files) == ["m0", "m1"]


def test_long_carousel_is_split_into_slideshows_of_ten_in_one_message():
    html = main._post_html("testo", ["photo"] * 23)
    shows = html.split("<tg-slideshow>")[1:]
    assert [s.count("<img") for s in shows] == [10, 10, 3]
    assert html.count("tg://photo?id=m22") == 1 and html.endswith("<p>testo</p>")
    assert main._post_html("", ["photo"] * 11).endswith('</tg-slideshow><img src="tg://photo?id=m10">')


def test_single_picture_post_has_no_slideshow(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, files=None, **k: sent.append(data) or {"message_id": 1})
    main._send_post(_post_message(), "testo", [("photo", "https://x/1.jpg")])
    assert json.loads(sent[0]["rich_message"])["html"] == '<img src="tg://photo?id=m0"><p>testo</p>'


def test_post_falls_back_to_an_album_when_telegram_refuses_the_rich_message(monkeypatch):
    def refuse(method, data, files=None, **k):
        raise RuntimeError("Bad Request: can't parse rich message")
    albums = []
    monkeypatch.setattr(main, "_tg_post", refuse)
    monkeypatch.setattr(main.bot, "send_media_group", lambda chat, media, **k: albums.append(media))
    main._send_post(_post_message(), "testo", [("photo", f"https://x/{i}.jpg") for i in range(12)])
    album, = albums
    assert len(album) == 10 and album[0].caption == "testo"


def test_instagram_single_photo_read_from_html(monkeypatch):
    page = ('<div><span class="UsernameText">idealistait</span>'
            '<img class="EmbeddedMediaImage" src="https://cdn/a.jpg?x=1&amp;y=2">'
            '<div class="Caption"><a class="CaptionUsername">idealistait</a>Best of the World<br/>2027'
            '<div class="CaptionComments">View all</div></div></div>')
    monkeypatch.setattr(articles, "_fetch", lambda url: pytypes.SimpleNamespace(ok=True, text=page))
    post = articles.instagram_post("https://www.instagram.com/p/DfpBUcxAvgl/")
    assert post == articles.InstagramPost("idealistait", "Best of the World\n2027", [("photo", "https://cdn/a.jpg?x=1&y=2")])


def test_private_board_left_open_by_a_restart_is_corrected_at_startup(monkeypatch, fresh_db):
    calls = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, **k: calls.append((method, data)) or {"message_id": 11})
    monkeypatch.setattr(main, "_append_sponsor", lambda text, **k: text)
    done = main.StatusBoard(_message("private", 5), sealed=True)
    done.set("https://a.com/1", "in coda")
    done.finish("https://a.com/1", "✅")
    assert main.storage.get_kv(fresh_db, "open_boards") == "[]"

    main.StatusBoard(_message("private", 6), sealed=True).set("https://a.com/2", "in coda")  # bot dies here
    calls.clear()
    main._close_orphan_boards()
    assert [(m, d["chat_id"], d["message_id"]) for m, d in calls] == [("editMessageText", "6", "11")]
    assert "rimandami il link" in calls[0][1]["text"]
    main._close_orphan_boards()
    assert len(calls) == 1


def test_rich_message_plays_the_video_and_folds_only_the_audio(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, **k: sent.append(json.loads(data["rich_message"])) or {"message_id": 1})
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    main._send_rich_bundle(5, title="T", source_url="", photo={"media": "P"}, video={"media": "V"}, audio={"media": "A"})
    rich, = sent
    assert [m["id"] for m in rich["media"]] == ["video", "audio"]
    assert "<img" not in rich["html"] and "<summary>🎬" not in rich["html"]
    assert '<video src="tg://video?id=video"></video>' in rich["html"]
    assert "<summary>🎵 Audio</summary>" in rich["html"]


def test_audio_only_keeps_the_cover(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_tg_post", lambda method, data, **k: sent.append(json.loads(data["rich_message"])) or {"message_id": 1})
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    main._send_rich_bundle(5, title="T", source_url="", photo={"media": "P"}, audio={"media": "A"})
    assert [m["id"] for m in sent[0]["media"]] == ["photo", "audio"]


@pytest.mark.parametrize("title, description, shown", [
    ("#Meme #MemeCut #neiperte", "#Meme #MemeCut  #neiperte ", False),
    ("Un video lungo con la didascalia tagliata…", "Un video lungo con la didascalia tagliata a metà", False),
    ("Intervista", "Oggi parliamo di Bitcoin", True),
])
def test_description_hidden_when_it_only_repeats_the_title(monkeypatch, title, description, shown):
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    html = main._rich_bundle_html(title, "", ["video", "audio"], 5, description=description)
    assert ("📝 Descrizione" in html) is shown


def test_description_sits_between_the_video_and_the_audio(monkeypatch):
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    html = main._rich_bundle_html("Intervista", "", ["video", "audio"], 5, description="Oggi parliamo di Bitcoin")
    assert html.index("<video") < html.index("📝 Descrizione") < html.index("🎵 Audio")


@pytest.mark.parametrize("title, description, caption", [
    ("not cherry picking but i was really hoping for ama…", "not cherry picking but i was really hoping for amazing", "not cherry picking but i was really hoping for amazing"),
    ("Video by tlenvladlen", "Ciao a tutti", "Ciao a tutti"),
    ("Video by tlenvladlen", "", None),
    ("#Meme #MemeCut", "", "#Meme #MemeCut"),
])
def test_post_without_a_title_opens_on_the_video_with_its_caption_under_it(monkeypatch, title, description, caption):
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    monkeypatch.setattr(main, "_source_html", lambda url, name: "fonte")
    html = main._rich_bundle_html(title, "https://www.tiktok.com/@a/video/1", ["video", "audio"], 5, description=description)
    assert html.startswith("<video") and "<b>" not in html and "📝" not in html
    if caption:
        assert html.index("<video") < html.index(f"<p>{caption}</p>") < html.index("🎵 Audio")
    else:
        assert html.startswith('<video src="tg://video?id=video"></video><details><summary>🎵 Audio')


def test_titled_video_keeps_title_above_and_folded_description(monkeypatch):
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    html = main._rich_bundle_html("Intervista", "", ["video", "audio"], 5, description="Oggi parliamo di Bitcoin")
    assert html.startswith("<p><b>Intervista</b></p><video")


@pytest.mark.parametrize("sender", [dict(sender_id=1087968824, is_bot=True), dict(sender_chat=pytypes.SimpleNamespace(id=-1))])
def test_no_ephemeral_board_for_anonymous_admins_or_channels(monkeypatch, sender):
    board = main.StatusBoard(_message("supergroup", -100, **sender), sealed=True)
    board.set("https://a.com/x", "in coda")  # the fixture fails the test on any Telegram call


def test_board_gives_up_when_telegram_refuses_the_receiver(monkeypatch):
    calls = []

    def refuse(method, data, **k):
        calls.append(method)
        raise RuntimeError("Telegram API error 400: Bad Request: RECEIVER_ID_INVALID")
    monkeypatch.setattr(main, "_tg_post", refuse)
    board = main.StatusBoard(_message("supergroup", -100))
    for i in range(3):
        board.set(f"https://a.com/{i}", "in coda")
    assert calls == ["sendMessage"]


CARD = main.ArticleCard("Titolo", "https://telegra.ph/T", "https://site.it/a", "Site", "https://site.it/i.jpg",
                        "Le prime righe.", False)


def test_article_opens_telegraph_with_a_large_picture_above(monkeypatch):
    sent = []
    monkeypatch.setattr(main.bot, "send_message", lambda chat, text, **k: sent.append((chat, text, k)))
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    main._send_article_card(5, CARD, reply_to=9)
    (chat, text, k), = sent
    assert text.startswith('<a href="https://telegra.ph/T">Titolo</a>') and 'href="https://site.it/a"' in text
    p = k["link_preview_options"]
    assert (p.url, p.prefer_large_media, p.show_above_text) == ("https://telegra.ph/T", True, True)
    assert k["reply_to_message_id"] == 9


def test_saved_article_keeps_image_and_summary(fresh_db):
    main.storage.save_article(fresh_db, "https://s/a", "https://telegra.ph/x", "T", True, site="S", image="https://i", summary="riass")
    assert main.storage.get_article(fresh_db, "https://s/a") == ("https://telegra.ph/x", "T", True, "S", "https://i", "riass")


def test_summary_prefers_the_site_blurb_and_cuts_at_a_sentence():
    import articles
    assert articles._summary("Un riassunto scritto dal sito che è abbastanza lungo da bastare da solo, davvero.", "x") \
        .startswith("Un riassunto")
    text = ("Prima frase dell'articolo, piuttosto lunga per riempire. " * 6) + "Seconda parte. " * 30
    out = articles._summary("", text)
    assert len(out) <= articles.SUMMARY_CHARS and out.endswith(".")


def test_closed_topic_is_not_downloaded_again(monkeypatch):
    msg = _message("supergroup", -100)
    monkeypatch.setattr(main, "_topic_of", lambda m: 7)
    monkeypatch.setattr(main, "_closed_topics", {(-100, 7): main.time.time()})
    monkeypatch.setattr(main.storage, "get_chat_settings", lambda db, chat: {"thumb": True, "articles": True})
    task = main.DownloadTask(msg, "https://www.youtube.com/watch?v=x")
    main._process_download(task)  # returns before any yt-dlp or Telegram call
