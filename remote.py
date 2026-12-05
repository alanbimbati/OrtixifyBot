"""Other devices on the LAN (worker.py) download, convert and send for the bot; the Pi keeps queue and message."""
import hmac
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

CLAIM_WAIT_S = 25
# A job nobody takes within this goes back to the Pi.
OFFER_WAIT_S = 3
# A worker that stops beating is gone (switched off, out of Wi-Fi): the Pi does the job itself.
SILENT_S = 90
# How long a worker waits for the Pi to say what to do with the downloaded files.
ORDER_WAIT_S = 300
_PATH_RE = re.compile(r"^/jobs/(\w+)/(alive|downloaded|sent|done|fail|file/(video|audio))$")


class Job:
    def __init__(self, spec: dict):
        self.id = secrets.token_hex(8)
        self.spec = spec
        self.worker: Optional[str] = None
        self.beat = time.time()
        self.downloaded = threading.Event()
        self.ordered = threading.Event()
        self.sent = threading.Event()
        self.finished = threading.Event()
        self.order: dict = {}
        self.info: Optional[dict] = None
        self.sizes: dict[str, int] = {}
        self.exts: dict[str, str] = {}
        self.result: Optional[dict] = None
        self.files: dict[str, str] = {}
        self.error: Optional[str] = None

    def _wait(self, event: threading.Event, timeout_s: float = 3 * 3600) -> bool:
        started = time.time()
        while not event.wait(min(10, SILENT_S)):
            if self.error or time.time() - self.beat > SILENT_S or time.time() - started > timeout_s:
                self.error = self.error or f"worker {self.worker} silent"
                return False
        return not self.error

    def wait_downloaded(self) -> bool:
        return self._wait(self.downloaded)

    def send(self, data: dict, files: dict) -> Optional[dict]:
        """Has the worker upload its files and send `data`; None if it could not (then fetch() the files)."""
        self.order = {"send": {"data": data, "files": files}}
        self.ordered.set()
        if not self._wait(self.sent):
            return None
        return self.result

    def fetch(self) -> dict[str, str]:
        """The files on the Pi, for the Pi to send them: empty if the worker could not hand them over."""
        if not self.ordered.is_set():
            self.order = {"upload": True}
            self.ordered.set()
        return self.files if self._wait(self.finished) else {}


class Coordinator:
    def __init__(self, token: str, download_dir: str, cookies_file: str = "", bot_token: str = ""):
        self.token = token
        self.bot_token = bot_token
        self.download_dir = download_dir
        self.cookies_file = cookies_file
        self._cond = threading.Condition()
        self._pending: list[Job] = []
        self._jobs: dict[str, Job] = {}
        self._waiting: dict[str, int] = {}
        self.done_by: dict[str, int] = {}

    def idle_workers(self) -> list[str]:
        with self._cond:
            return [name for name, n in self._waiting.items() if n > 0]

    def busy_workers(self) -> dict[str, str]:
        with self._cond:
            return {j.worker: j.spec.get("url", "") for j in self._jobs.values() if j.worker}

    def start(self, spec: dict) -> Optional[Job]:
        """The job a worker took, or None when none is free: then the caller does it locally."""
        with self._cond:
            if not any(self._waiting.values()):
                return None
            job = Job(spec)
            self._pending.append(job)
            self._jobs[job.id] = job
            self._cond.notify_all()
            deadline = time.time() + OFFER_WAIT_S
            while job.worker is None and time.time() < deadline:
                self._cond.wait(deadline - time.time())
            if job.worker is None:
                self._pending.remove(job)
                del self._jobs[job.id]
                return None
            return job

    def close(self, job: Job) -> None:
        with self._cond:
            self._jobs.pop(job.id, None)
        if job.error:
            print(f"Lavoro remoto {job.spec.get('url')} su {job.worker} non riuscito: {job.error}")
        elif job.result or job.files:
            self.done_by[job.worker] = self.done_by.get(job.worker, 0) + 1
        # Stops a worker still waiting for its order.
        if not job.ordered.is_set():
            job.order = {"drop": True}
            job.ordered.set()

    def claim(self, name: str) -> Optional[Job]:
        with self._cond:
            self._waiting[name] = self._waiting.get(name, 0) + 1
            try:
                deadline = time.time() + CLAIM_WAIT_S
                while not self._pending and time.time() < deadline:
                    self._cond.wait(deadline - time.time())
                if not self._pending:
                    return None
                job = self._pending.pop(0)
                job.worker, job.beat = name, time.time()
                self._cond.notify_all()
                return job
            finally:
                self._waiting[name] -= 1
                if not self._waiting[name]:
                    del self._waiting[name]

    def job(self, job_id: str) -> Optional[Job]:
        with self._cond:
            return self._jobs.get(job_id)

    def serve(self, port: int) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("0.0.0.0", port), _handler(self))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


def _handler(coord: Coordinator):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, code: int, body: Optional[dict] = None, raw: Optional[bytes] = None) -> None:
            data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if raw is None else "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if hmac.compare_digest(given.encode(), coord.token.encode()):
                return True
            self._reply(401, {"error": "bad token"})
            return False

        def _json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}") if length else {}

        def do_GET(self):
            if not self._authorized():
                return
            if self.path == "/cookies" and coord.cookies_file and os.path.isfile(coord.cookies_file):
                with open(coord.cookies_file, "rb") as f:
                    return self._reply(200, raw=f.read())
            self._reply(404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return
            if self.path == "/claim":
                name = str(self._json().get("name") or self.client_address[0])[:40]
                job = coord.claim(name)
                return self._reply(200, {"id": job.id, **job.spec}) if job else self._reply(204)
            match = _PATH_RE.match(self.path)
            job = coord.job(match.group(1)) if match else None
            if not job:
                return self._reply(404, {"error": "no such job"})
            action, body = match.group(2), self._json()
            job.beat = time.time()
            if action == "downloaded":
                job.info, job.sizes, job.exts = body.get("info") or {}, body.get("sizes") or {}, body.get("exts") or {}
                job.downloaded.set()
                deadline = time.time() + ORDER_WAIT_S
                while not job.ordered.wait(5) and time.time() < deadline:
                    job.beat = time.time()
                order = job.order if job.ordered.is_set() else {"upload": True}
                if "send" in order:
                    order = {"send": {**order["send"], "bot_token": coord.bot_token}}
                return self._reply(200, order)
            if action == "sent":
                job.result = body.get("result")
                if not job.result:
                    print(f"Invio da {job.worker} non riuscito, passo i file al Pi: {body.get('error')}")
                job.sent.set()
            elif action == "done":
                job.finished.set()
            elif action == "fail":
                job.error = str(body.get("error") or "failed")[:500]
                for event in (job.downloaded, job.sent, job.finished):
                    event.set()
            self._reply(200, {"ok": True})

        def do_PUT(self):
            if not self._authorized():
                return
            match = _PATH_RE.match(self.path.split("?", 1)[0])
            job = coord.job(match.group(1)) if match and match.group(3) else None
            ext = (re.search(r"[?&]ext=([a-z0-9]{1,5})\b", self.path) or [None, "bin"])[1]
            if not job:
                return self._reply(404, {"error": "no such job"})
            kind = match.group(3)
            path = os.path.join(coord.download_dir, f"{job.spec['yt_id']}_{kind}.{ext}")
            left = int(self.headers.get("Content-Length") or 0)
            with open(path, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
                    job.beat = time.time()
            if left:
                os.remove(path)
                return self._reply(400, {"error": "upload cut short"})
            job.files[kind] = path
            self._reply(200, {"ok": True})

    return Handler
