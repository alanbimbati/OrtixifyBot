import main
import storage


def _subscribe(db, user, url, channel_id="UC1"):
    storage.add_subscription(db, user, url)
    storage.set_channel_id(db, url, channel_id)
    storage.upsert_user(db, user, "u", "")


def test_channel_under_several_links_is_announced_once_to_each_user(fresh_db, monkeypatch):
    _subscribe(fresh_db, 1, "https://youtube.com/@chan?si=x")
    _subscribe(fresh_db, 1, "https://youtu.be/abc")
    _subscribe(fresh_db, 2, "https://youtu.be/abc")
    feeds = [["v3", "v2", "v1"], ["v5", "v4", "v3", "v2", "v1"]]
    monkeypatch.setattr(main, "_feed_video_ids", lambda cid: (feeds.pop(0), "Chan"))
    sent = []
    monkeypatch.setattr(main, "notify_subscribers",
                        lambda urls, url, title: sent.append((url[-2:], sorted(u for u, _ in main._subscribers(urls)))))

    for _ in range(2):
        urls = main._merge_channel_links("UC1", ["https://youtube.com/@chan?si=x", "https://youtu.be/abc"])
        main._poll_channel("UC1", urls)

    assert sent == [("v4", [1, 2]), ("v5", [1, 2])]
    assert storage.get_distinct_subscribed_channels(fresh_db) == ["https://www.youtube.com/channel/UC1"]


def test_fallback_listing_neither_reannounces_nor_loses_videos(fresh_db, monkeypatch):
    _subscribe(fresh_db, 1, "https://www.youtube.com/channel/UC1")
    # RSS feed, then the channel page (different order, older videos), then the feed again with a new video.
    feeds = [["v3", "v2", "v1"], ["v3", "v2", "v0"], ["v6", "v3", "v2"]]
    monkeypatch.setattr(main, "_feed_video_ids", lambda cid: (feeds.pop(0), "Chan"))
    sent = []
    monkeypatch.setattr(main, "notify_subscribers", lambda urls, url, title: sent.append(url[-2:]))
    for _ in range(3):
        main._poll_channel("UC1", ["https://www.youtube.com/channel/UC1"])
    assert sent == ["v6"]


def test_admin_alerted_once_when_every_subscription_fails(monkeypatch):
    notes = []
    monkeypatch.setattr(main, "_notify_admin", notes.append)
    clock = [1000.0]
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    monkeypatch.setattr(main, "_poll_down_since", None)
    monkeypatch.setattr(main, "_poll_down_alerted", False)
    for _ in range(8):
        main._track_polling_health(5, 5, "Failed to resolve 'www.youtube.com'")
        clock[0] += 600
    main._track_polling_health(5, 1, "")
    main._track_polling_health(5, 0, "")
    assert len(notes) == 2 and "ferme" in notes[0] and "di nuovo" in notes[1]


def test_partial_failures_do_not_alert(monkeypatch):
    notes = []
    monkeypatch.setattr(main, "_notify_admin", notes.append)
    monkeypatch.setattr(main, "_poll_down_since", None)
    monkeypatch.setattr(main, "_poll_down_alerted", False)
    for _ in range(20):
        main._track_polling_health(5, 4, "x")
    assert notes == []
