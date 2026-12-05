"""Helper device: takes downloads from the bot on the Pi, downloads and converts them here, sends the files back."""
import base64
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

# Bulky and only needed to pick the format, which happens here: the Pi needs title, size, thumbnails.
_HEAVY_KEYS = ("formats", "requested_formats", "requested_downloads", "automatic_captions", "subtitles",
               "heatmap", "fragments", "http_headers", "_format_sort_fields")

session = requests.Session()
session.headers["Authorization"] = f"Bearer {TOKEN}"


def _slim(info: dict) -> dict:
    return {k: v for k, v in (info or {}).items() if k not in _HEAVY_KEYS and isinstance(v, (str, int, float, bool, list, dict, type(None)))}


def _beat(job_id: str, stop: threading.Event) -> None:
    while not stop.wait(15):
        try:
            session.post(f"{PI_URL}/jobs/{job_id}/alive", timeout=10)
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


# The official Bot API takes uploads up to 50 MB; a local Bot API server on this device (WORKER_BOT_API) up to 2 GB.
BOT_API = os.getenv("WORKER_BOT_API", "https://api.telegram.org").rstrip("/")
UPLOAD_LIMIT = int(os.getenv("WORKER_UPLOAD_LIMIT") or (50 * 1024 * 1024 if "api.telegram.org" in BOT_API else 2000 * 1024 * 1024))


def _send_direct(order: dict, files: dict[str, str]) -> dict:
    """The message sent from here with the bot's token: the files never travel to the Pi."""
    parts = {}
    for name, spec in order["files"].items():
        if "worker_file" in spec:
            path = files[spec["worker_file"]]
            if os.path.getsize(path) > UPLOAD_LIMIT:
                raise ValueError(f"{os.path.basename(path)} over the {UPLOAD_LIMIT // 2**20} MB upload limit of {BOT_API}")
            parts[name] = (spec.get("filename") or os.path.basename(path), open(path, "rb"))
        else:
            parts[name] = (spec.get("filename") or name, base64.b64decode(spec["b64"]))
    try:
        r = requests.post(f"{BOT_API}/bot{order['bot_token']}/{order.get('method', 'sendRichMessage')}",
                          data=order["data"], files=parts, timeout=(10, 3600))
    finally:
        for part in parts.values():
            if hasattr(part[1], "close"):
                part[1].close()
    body = r.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram: {body.get('description') or r.text[:300]}")
    return body["result"]


def _upload(job_id: str, files: dict[str, str]) -> None:
    for kind, path in files.items():
        ext = os.path.splitext(path)[1].lstrip(".").lower() or "bin"
        with open(path, "rb") as f:
            session.put(f"{PI_URL}/jobs/{job_id}/file/{kind}?ext={ext}", data=f, timeout=(10, 3600)).raise_for_status()
    session.post(f"{PI_URL}/jobs/{job_id}/done", timeout=30).raise_for_status()


def handle(job: dict) -> None:
    url, yt_id, mode, dub = job["url"], job["yt_id"], job["mode"], job.get("dub_lang")
    print(f"Scarico {url} ({mode})", flush=True)
    started = time.time()
    stop = threading.Event()
    threading.Thread(target=_beat, args=(job["id"], stop), daemon=True).start()
    try:
        _refresh_cookies()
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
        performer = (info or {}).get("channel") or (info or {}).get("uploader") or ""
        for path in files.values():
            main._tag_media(path, title=job.get("title") or "", performer=performer, source_url=url)
        downloaded = time.time()
        order = session.post(f"{PI_URL}/jobs/{job['id']}/downloaded", timeout=(10, 400), json={
            "info": _slim(info), "sizes": {k: os.path.getsize(p) for k, p in files.items()},
            "exts": {k: os.path.splitext(p)[1].lower() for k, p in files.items()}}).json()
        if "send" in order:
            try:
                result = _send_direct(order["send"], files)
                session.post(f"{PI_URL}/jobs/{job['id']}/sent", json={"result": result}, timeout=30)
                print(f"Inviato da qui: scaricato in {downloaded - started:.0f}s, inviato in "
                      f"{time.time() - downloaded:.0f}s: {url}", flush=True)
                return
            except Exception as e:
                print(f"Invio diretto non riuscito, passo i file al Pi: {e}", flush=True)
                session.post(f"{PI_URL}/jobs/{job['id']}/sent", json={"error": str(e)}, timeout=30)
        if "drop" not in order:
            _upload(job["id"], files)
            print(f"File passati al Pi in {time.time() - started:.0f}s: {url}", flush=True)
    except Exception as e:
        print(f"Non riuscito {url}: {e}", flush=True)
        try:
            session.post(f"{PI_URL}/jobs/{job['id']}/fail", json={"error": str(e)}, timeout=30)
        except requests.RequestException:
            pass
    finally:
        stop.set()
        for name in os.listdir(WORK_DIR):
            path = os.path.join(WORK_DIR, name)
            if name != "cookies.txt" and os.path.isfile(path):
                os.remove(path)


def run() -> None:
    print(f"Worker {NAME} collegato a {PI_URL}", flush=True)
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
            print(f"Il Pi rifiuta il worker (HTTP {r.status_code}): controlla WORKER_TOKEN", flush=True)
            time.sleep(60)
            continue
        handle(r.json())


if __name__ == "__main__":
    try:
        run()
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)
