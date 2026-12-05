import os
import threading
import time

import pytest
import requests

import remote

AUTH = {"Authorization": "Bearer secret"}


@pytest.fixture
def pi(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "OFFER_WAIT_S", 2)
    coord = remote.Coordinator("secret", str(tmp_path), bot_token="123:bot")
    server = coord.serve(0)
    yield coord, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _helper(base, *, send_ok: bool, orders: list):
    def run():
        job = requests.post(f"{base}/claim", json={"name": "pc"}, headers=AUTH, timeout=30).json()
        order = requests.post(f"{base}/jobs/{job['id']}/downloaded", headers=AUTH, timeout=30,
                              json={"info": {"width": 720}, "sizes": {"video": 5}, "exts": {"video": ".mp4"}}).json()
        orders.append(order)
        if "send" in order and send_ok:
            requests.post(f"{base}/jobs/{job['id']}/sent", json={"result": {"message_id": 7}}, headers=AUTH, timeout=10)
            return
        if "send" in order:
            requests.post(f"{base}/jobs/{job['id']}/sent", json={"error": "too big"}, headers=AUTH, timeout=10)
        requests.put(f"{base}/jobs/{job['id']}/file/video?ext=mp4", data=b"VIDEO", headers=AUTH, timeout=10).raise_for_status()
        requests.post(f"{base}/jobs/{job['id']}/done", headers=AUTH, timeout=10)
    threading.Thread(target=run, daemon=True).start()


def _claimed(coord):
    while not coord.idle_workers():
        time.sleep(0.05)
    return coord.start({"url": "u", "yt_id": "abc", "mode": "V"})


def test_without_helpers_the_pi_downloads_itself(tmp_path):
    assert remote.Coordinator("secret", str(tmp_path)).start({"url": "u", "yt_id": "x"}) is None


def test_helper_sends_the_message_itself_with_the_bot_token(pi):
    coord, base = pi
    orders = []
    _helper(base, send_ok=True, orders=orders)
    job = _claimed(coord)
    assert job.wait_downloaded() and job.info == {"width": 720} and job.exts == {"video": ".mp4"}
    assert job.send({"chat_id": "5"}, {"video": {"worker_file": "video"}}) == {"message_id": 7}
    assert orders[0]["send"]["bot_token"] == "123:bot" and orders[0]["send"]["data"] == {"chat_id": "5"}
    coord.close(job)
    assert coord.done_by == {"pc": 1}
    assert requests.post(f"{base}/claim", json={}, timeout=5).status_code == 401


def test_files_reach_the_pi_when_the_helper_cannot_send(pi, tmp_path):
    coord, base = pi
    _helper(base, send_ok=False, orders=[])
    job = _claimed(coord)
    assert job.wait_downloaded()
    assert job.send({"chat_id": "5"}, {}) is None
    files = job.fetch()
    assert files == {"video": os.path.join(str(tmp_path), "abc_video.mp4")}
    assert open(files["video"], "rb").read() == b"VIDEO"


def test_silent_helper_gives_the_job_back(pi, monkeypatch):
    coord, base = pi
    monkeypatch.setattr(remote, "SILENT_S", 1)
    threading.Thread(target=lambda: requests.post(f"{base}/claim", json={"name": "tablet"}, headers=AUTH, timeout=30),
                     daemon=True).start()
    job = _claimed(coord)
    assert not job.wait_downloaded()
