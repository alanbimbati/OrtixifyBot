import os
import threading
import time

import requests

import remote


def _coordinator(tmp_path, monkeypatch, port):
    monkeypatch.setattr(remote, "OFFER_WAIT_S", 2)
    coord = remote.Coordinator("secret", str(tmp_path))
    server = coord.serve(port)
    return coord, server, f"http://127.0.0.1:{port}"


def test_without_helpers_the_pi_downloads_itself(tmp_path):
    assert remote.Coordinator("secret", str(tmp_path)).run({"url": "u", "yt_id": "x"}) is None


def test_helper_downloads_and_hands_the_file_back(tmp_path, monkeypatch):
    coord, server, base = _coordinator(tmp_path, monkeypatch, 18766)
    auth = {"Authorization": "Bearer secret"}

    def helper():
        job = requests.post(f"{base}/claim", json={"name": "pc"}, headers=auth, timeout=30).json()
        requests.put(f"{base}/jobs/{job['id']}/file/video?ext=mp4", data=b"VIDEO", headers=auth, timeout=10).raise_for_status()
        requests.post(f"{base}/jobs/{job['id']}/done", json={"info": {"width": 720}}, headers=auth, timeout=10)

    threading.Thread(target=helper, daemon=True).start()
    while not coord.idle_workers():
        time.sleep(0.05)
    try:
        job = coord.run({"url": "u", "yt_id": "abc", "mode": "V"})
        assert job.worker == "pc" and job.info == {"width": 720}
        assert job.files == {"video": os.path.join(str(tmp_path), "abc_video.mp4")}
        assert open(job.files["video"], "rb").read() == b"VIDEO"
        assert requests.post(f"{base}/claim", json={}, timeout=5).status_code == 401
    finally:
        server.shutdown()


def test_silent_helper_gives_the_job_back(tmp_path, monkeypatch):
    coord, server, base = _coordinator(tmp_path, monkeypatch, 18767)
    monkeypatch.setattr(remote, "SILENT_S", 1)
    threading.Thread(target=lambda: requests.post(f"{base}/claim", json={"name": "tablet"},
                                                  headers={"Authorization": "Bearer secret"}, timeout=30), daemon=True).start()
    while not coord.idle_workers():
        time.sleep(0.05)
    try:
        assert coord.run({"url": "u", "yt_id": "abc", "mode": "V"}) is None
    finally:
        server.shutdown()
