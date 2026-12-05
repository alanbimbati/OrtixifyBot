"""Helper device: takes whole downloads from the bot on the Pi, downloads, converts and sends them to Telegram."""
import base64
import json
import os
import shutil
import socket
import tempfile
import threading
import time

PI_URL = os.environ["ORTIXIFY_URL"].rstrip("/")
TOKEN = os.environ["WORKER_TOKEN"]
NAME = os.getenv("WORKER_NAME") or socket.gethostname()
WORK_DIR = tempfile.mkdtemp(prefix="ortixify-worker-")
# main reads these at import: a throwaway token and database, the downloads in our own folder.
os.environ.update(BOT_TOKEN="0:worker", DOWNLOAD_DIR=WORK_DIR, DB_PATH=os.path.join(WORK_DIR, "unused.sqlite3"),
                  COOKIES_FILE=os.path.join(WORK_DIR, "cookies.txt"))

import requests  # noqa: E402

import main  # noqa: E402

# Nothing here should read the bot's database, but a stray read must not crash a finished download.
main.storage.init_db(main.DB_PATH)

# The official Bot API takes uploads up to 50 MB; a local Bot API server on this device (WORKER_BOT_API) up to 2 GB.
BOT_API = os.getenv("WORKER_BOT_API", "https://api.telegram.org").rstrip("/")
UPLOAD_LIMIT = int(os.getenv("WORKER_UPLOAD_LIMIT") or (50 * 2**20 if "api.telegram.org" in BOT_API else 2000 * 2**20))
REPORT_S = 15

session = requests.Session()
session.headers["Authorization"] = f"Bearer {TOKEN}"


class Dropped(Exception):
    """The Pi took the job back: whatever is left must not reach Telegram."""


class Progress:
    def __init__(self, job_id: str):
        self.job_id = job_id
        self.state = {"stage": "avvio"}
        self.dropped = threading.Event()
        self.stop = threading.Event()
        # The upload goes out in one request with no byte count: the seconds show it is still on its way.
        self.uploading_since = 0.0
        threading.Thread(target=self._report, daemon=True).start()

    def set(self, stage: str, done: int = 0) -> None:
        if self.dropped.is_set():
            raise Dropped()
        self.state = {"stage": stage, "bytes": done}

    def _report(self) -> None:
        while not self.stop.wait(REPORT_S):
            state = dict(self.state)
            if self.uploading_since:
                state["seconds"] = int(time.time() - self.uploading_since)
            try:
                r = session.post(f"{PI_URL}/jobs/{self.job_id}/alive", json={"progress": state}, timeout=10)
                if r.ok and r.json().get("drop"):
                    self.dropped.set()
            except requests.RequestException:
                pass


def _refresh_cookies() -> None:
    try:
        r = session.get(f"{PI_URL}/cookies", timeout=20)
        if r.ok and r.content:
            with open(main.COOKIES_FILE, "wb") as f:
                f.write(r.content)
    except requests.RequestException as e:
        print(f"Cookie non aggiornati: {e}")


def _download(job: dict, progress: Progress) -> tuple[dict, dict]:
    url, yt_id, mode, dub = job["url"], job["yt_id"], job["mode"], job.get("dub_lang")
    base_ydl = main._ydl

    def hook(d: dict) -> None:
        progress.set("download", int(d.get("downloaded_bytes") or 0))

    def postprocess(d: dict) -> None:
        progress.set(f"conversione {d.get('postprocessor', '')}".strip())

    # main's downloads go through _ydl: the hooks let the Pi see the bytes grow, and stop them when dropped.
    main._ydl = lambda opts: base_ydl({**opts, "progress_hooks": [hook], "postprocessor_hooks": [postprocess]})
    try:
        main.EFFECTIVE_MAX_UPLOAD_BYTES = int(job["max_bytes"])
        main._impersonate.on = bool(job.get("impersonate"))
        files, info = {}, None
        if mode in ("V", "B"):
            files["video"], info = main._download_video(url, yt_id, dub)
        if mode in ("A", "B"):
            if info is None:
                with main._ydl({"quiet": True, "noplaylist": True}) as ydl:
                    info = ydl.extract_info(url, download=False)
            files["audio"] = main._download_audio(url, yt_id, info, dub)
    finally:
        main._ydl = base_ydl
    progress.set("tag")
    main._media_tags = lambda *a, **k: job.get("tags") or {}
    performer = (info or {}).get("channel") or (info or {}).get("uploader") or ""
    for path in files.values():
        main._tag_media(path, title=job.get("title") or "", performer=performer, source_url=url)
    return files, info or {}


def _fit_order(order: dict, files: dict, info: dict) -> dict:
    """The Pi wrote the message from the preview: the downloaded file's real size and extension go in."""
    data = dict(order["data"])
    rich = json.loads(data["rich_message"])
    for item in rich.get("media") or []:
        media = item["media"]
        if media.get("type") == "video":
            for key in ("width", "height", "duration"):
                if info.get(key):
                    media[key] = int(info[key])
    data["rich_message"] = json.dumps(rich)
    for spec in order["files"].values():
        path = files.get(spec.get("worker_file"))
        if path and spec.get("filename"):
            spec["filename"] = os.path.splitext(spec["filename"])[0] + os.path.splitext(path)[1]
    return data


def _send(job: dict, files: dict, info: dict, progress: Progress) -> dict:
    order = job["order"]
    for path in files.values():
        if os.path.getsize(path) > UPLOAD_LIMIT:
            raise ValueError(f"{os.path.basename(path)} is over the {UPLOAD_LIMIT // 2**20} MB upload limit of {BOT_API}")
    data = _fit_order(order, files, info)
    parts = {}
    try:
        for name, spec in order["files"].items():
            if "worker_file" in spec:
                parts[name] = (spec["filename"], open(files[spec["worker_file"]], "rb"))
            else:
                parts[name] = (spec["filename"], base64.b64decode(spec["b64"]))
        progress.set("invio", sum(os.path.getsize(p) for p in files.values()))
        # Last chance to hear that the Pi took the job back, before the message is out.
        if progress.dropped.is_set():
            raise Dropped()
        progress.uploading_since = time.time()
        r = requests.post(f"{BOT_API}/bot{job['bot_token']}/{order['method']}", data=data, files=parts,
                          timeout=(10, 3600))
    finally:
        progress.uploading_since = 0.0
        for _, part in parts.values():
            if hasattr(part, "close"):
                part.close()
    body = r.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram: {body.get('description') or r.text[:300]}")
    return body["result"]


def handle(job: dict) -> None:
    print(f"Prendo {job['url']} ({job['mode']})", flush=True)
    started = time.time()
    progress = Progress(job["id"])
    try:
        _refresh_cookies()
        files, info = _download(job, progress)
        downloaded = time.time()
        result = _send(job, files, info, progress)
        session.post(f"{PI_URL}/jobs/{job['id']}/sent", json={"result": result}, timeout=30)
        print(f"Inviato: scaricato in {downloaded - started:.0f}s, inviato in {time.time() - downloaded:.0f}s: "
              f"{job['url']}", flush=True)
    except Dropped:
        print(f"Il Pi ha ripreso {job['url']}: lascio perdere", flush=True)
    except Exception as e:
        print(f"Non riuscito {job['url']}: {e}", flush=True)
        try:
            session.post(f"{PI_URL}/jobs/{job['id']}/fail", json={"error": str(e)}, timeout=30)
        except requests.RequestException:
            pass
    finally:
        progress.stop.set()
        for name in os.listdir(WORK_DIR):
            path = os.path.join(WORK_DIR, name)
            if name != "cookies.txt" and os.path.isfile(path):
                os.remove(path)


def run() -> None:
    print(f"Aiutante {NAME} collegato a {PI_URL} (invio da {BOT_API}, fino a {UPLOAD_LIMIT // 2**20} MB)", flush=True)
    while True:
        try:
            r = session.post(f"{PI_URL}/claim", json={"name": NAME}, timeout=40)
        except requests.RequestException as e:
            print(f"Pi non raggiungibile, riprovo tra 15s: {e}", flush=True)
            time.sleep(15)
            continue
        if r.status_code == 204:
            continue
        if not r.ok:
            print(f"Il Pi rifiuta l'aiutante (HTTP {r.status_code}): controlla WORKER_TOKEN", flush=True)
            time.sleep(60)
            continue
        handle(r.json())


if __name__ == "__main__":
    try:
        run()
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)
