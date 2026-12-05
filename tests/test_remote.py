import json
import threading
import time
import types as pytypes

import pytest
import requests

import main
import remote

AUTH = {"Authorization": "Bearer secret"}


@pytest.fixture
def pi(monkeypatch):
    monkeypatch.setattr(remote, "OFFER_WAIT_S", 2)
    monkeypatch.setattr(remote, "CHECK_S", 0.2)
    coord = remote.Coordinator("secret", bot_token="123:bot")
    server = coord.serve(0)
    yield coord, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _post(base, path, body=None):
    return requests.post(f"{base}{path}", json=body or {}, headers=AUTH, timeout=30)


def _helper(base, steps):
    """Takes a job, then for each step posts it: ("alive", progress) / ("sent", result) / ("sleep", s)."""
    replies = []

    def run():
        job = _post(base, "/claim", {"name": "pc"}).json()
        replies.append(job)
        for action, arg in steps:
            if action == "sleep":
                time.sleep(arg)
            elif action == "alive":
                replies.append(_post(base, f"/jobs/{job['id']}/alive", {"progress": arg}).json())
            else:
                replies.append(_post(base, f"/jobs/{job['id']}/{action}", {action == "sent" and "result" or "error": arg}).json())
    threading.Thread(target=run, daemon=True).start()
    return replies


def _claimed(coord, spec=None):
    while not coord.idle_workers():
        time.sleep(0.05)
    return coord.start(spec or {"url": "u", "yt_id": "abc", "mode": "V", "order": {"method": "sendRichMessage"}})


def test_without_helpers_the_pi_does_it_itself():
    assert remote.Coordinator("secret").start({"url": "u"}) is None


def test_helper_gets_the_whole_job_and_sends_it(pi):
    coord, base = pi
    replies = _helper(base, [("alive", {"stage": "download", "bytes": 10}), ("sent", {"message_id": 7})])
    job = _claimed(coord)
    assert job.wait() == {"message_id": 7}
    assert replies[0]["bot_token"] == "123:bot" and replies[0]["order"] == {"method": "sendRichMessage"}
    coord.close(job)
    assert coord.done_by == {"pc": 1} and requests.post(f"{base}/claim", json={}, timeout=5).status_code == 401


def test_silent_helper_is_dropped_and_told_so(pi, monkeypatch):
    coord, base = pi
    monkeypatch.setattr(remote, "SILENT_S", 0.5)
    replies = _helper(base, [("sleep", 1.2), ("alive", {"stage": "invio"})])
    job = _claimed(coord)
    assert job.wait() is None and "no news" in job.error
    coord.close(job)
    time.sleep(1.5)
    assert replies[-1] == {"drop": True} and coord.taken_back == {"pc": 1}


def test_helper_alive_but_stuck_is_dropped(pi, monkeypatch):
    coord, base = pi
    monkeypatch.setattr(remote, "STALLED_S", 0.6)
    _helper(base, [("alive", {"stage": "download", "bytes": 5})] + [("sleep", 0.2), ("alive", {"stage": "download", "bytes": 5})] * 4)
    job = _claimed(coord)
    assert job.wait() is None and job.error.startswith("stuck at download")


def test_helper_failure_hands_the_job_back(pi):
    coord, base = pi
    _helper(base, [("fail", "over the 50 MB upload limit")])
    job = _claimed(coord)
    assert job.wait() is None and "50 MB" in job.error


def test_order_carries_the_message_and_names_the_helper_files(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_sponsor_tail", lambda chat: "")
    thumb = tmp_path / "t.jpg"
    thumb.write_bytes(b"JPG")
    order = main._rich_bundle_order(5, title="T", source_url="",
                                    video={"remote": "video", "filename": "T.mp4", "thumbnail": str(thumb)},
                                    audio={"remote": "audio", "filename": "T.mp3"})
    rich = json.loads(order["data"]["rich_message"])
    assert [m["media"]["media"] for m in rich["media"]] == ["attach://video", "attach://audio"]
    assert rich["media"][0]["media"]["thumbnail"] == "attach://video_thumb"
    assert order["files"]["video"] == {"worker_file": "video", "filename": "T.mp4"}
    assert order["files"]["video_thumb"]["b64"] == "SlBH"
    assert '<video src="tg://video?id=video"></video>' in rich["html"]
