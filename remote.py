"""Other devices on the LAN (worker.py) take whole downloads: they download, convert and send the message."""
import hmac
import json
import os
import secrets
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

CLAIM_WAIT_S = 25
# A job nobody takes within this stays with the Pi.
OFFER_WAIT_S = 3
# Helpers report every 15 s: this long without news and the helper is gone (off, out of Wi-Fi).
CHECK_S = 15
SILENT_S = 60
# Alive but stuck on the same byte this long (a hung download or upload): the Pi takes the job back.
STALLED_S = 600
_PATH_RE = re.compile(r"^/jobs/(\w+)/(alive|sent|fail)$")


class Job:
    def __init__(self, spec: dict):
        self.id = secrets.token_hex(8)
        self.spec = spec
        self.worker: Optional[str] = None
        self.beat = self.moved = time.time()
        self.progress: dict = {}
        self.finished = threading.Event()
        self.dropped = False
        self.result: Optional[dict] = None
        self.error: Optional[str] = None

    def report(self, progress: dict) -> None:
        self.beat = time.time()
        if progress and progress != self.progress:
            self.progress, self.moved = progress, self.beat

    def status(self) -> str:
        p = self.progress
        mb = f" {p['bytes'] / 2**20:.0f} MB" if p.get("bytes") else ""
        return f"{p.get('stage', 'avvio')}{mb}"

    def wait(self, on_check=None) -> Optional[dict]:
        """The sent message, or None when the helper failed, went silent or got stuck: then the Pi does it."""
        while not self.finished.wait(CHECK_S):
            now = time.time()
            if now - self.beat > SILENT_S:
                self.error = f"no news for {now - self.beat:.0f} s"
            elif now - self.moved > STALLED_S:
                self.error = f"stuck at {self.status()} for {now - self.moved:.0f} s"
            if self.error:
                # Told at its next report, so a late upload does not send the message twice.
                self.dropped = True
                return None
            if on_check:
                on_check(self)
        return self.result


class Coordinator:
    def __init__(self, token: str, cookies_file: str = "", bot_token: str = ""):
        self.token = token
        self.bot_token = bot_token
        self.cookies_file = cookies_file
        self._cond = threading.Condition()
        self._pending: list[Job] = []
        self._jobs: dict[str, Job] = {}
        self._waiting: dict[str, int] = {}
        self.done_by: dict[str, int] = {}
        self.taken_back: dict[str, int] = {}

    def idle_workers(self) -> list[str]:
        with self._cond:
            return [name for name, n in self._waiting.items() if n > 0]

    def busy_workers(self) -> dict[str, str]:
        with self._cond:
            return {j.worker: f"{j.spec.get('url', '')} ({j.status()})" for j in self._jobs.values() if j.worker}

    def start(self, spec: dict) -> Optional[Job]:
        """The job a helper took, or None when none is free."""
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
        # Kept a while once dropped, so the helper still finds it and hears it must stop.
        if not job.dropped:
            with self._cond:
                self._jobs.pop(job.id, None)
        else:
            threading.Timer(SILENT_S * 2, lambda: self._jobs.pop(job.id, None)).start()
        if job.result:
            self.done_by[job.worker] = self.done_by.get(job.worker, 0) + 1
        else:
            self.taken_back[job.worker] = self.taken_back.get(job.worker, 0) + 1
            print(f"Ripreso dal Pi {job.spec.get('url')} (aiutante {job.worker}): {job.error}")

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
                job.worker = name
                job.report({})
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
                if not job:
                    return self._reply(204)
                return self._reply(200, {"id": job.id, **job.spec, "bot_token": coord.bot_token})
            match = _PATH_RE.match(self.path)
            job = coord.job(match.group(1)) if match else None
            if not job or job.dropped:
                return self._reply(200, {"drop": True})
            action, body = match.group(2), self._json()
            if action == "alive":
                job.report(body.get("progress") or {})
            elif action == "sent":
                job.result = body.get("result") or None
                job.finished.set()
            elif action == "fail":
                job.error = str(body.get("error") or "failed")[:500]
                job.finished.set()
            self._reply(200, {"drop": False})

    return Handler
