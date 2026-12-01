import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse

import requests
from coincurve import PrivateKey, PublicKey, PublicKeyXOnly
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
from websockets.sync.client import connect

from .. import config
from ..media import Video
from ..notify import notify

_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def available() -> bool:
    return bool(config.NOSTR_NSEC or (config.NOSTR_BUNKER and config.NOSTR_CLIENT_KEY))


def _bech32_decode(value: str) -> bytes:
    data = [_CHARSET.index(c) for c in value.lower().rsplit("1", 1)[1][:-6]]
    acc, bits, out = 0, 0, bytearray()
    for v in data:
        acc = (acc << 5) | v
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    return bytes(out)


def _polymod(values: list[int]) -> int:
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if (top >> i) & 1 else 0
    return chk


def bech32_encode(hrp: str, data: bytes) -> str:
    acc, bits, words = 0, 0, []
    for b in data:
        acc = (acc << 8) | b
        bits += 8
        while bits >= 5:
            bits -= 5
            words.append((acc >> bits) & 31)
    if bits:
        words.append((acc << (5 - bits)) & 31)
    expanded = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    pm = _polymod(expanded + words + [0] * 6) ^ 1
    checksum = [(pm >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_CHARSET[w] for w in words + checksum)


def parse_key(value: str) -> PrivateKey:
    return PrivateKey(_bech32_decode(value) if value.startswith("nsec1") else bytes.fromhex(value))


def _event(kind: int, content: str, tags: list[list[str]], pubkey: str, created_at: int | None = None) -> dict:
    created_at = created_at or int(time.time())
    payload = json.dumps([0, pubkey, created_at, kind, tags, content], separators=(",", ":"), ensure_ascii=False)
    return {"id": hashlib.sha256(payload.encode()).hexdigest(), "pubkey": pubkey, "created_at": created_at,
            "kind": kind, "tags": tags, "content": content}


def sign_local(kind: int, content: str, tags: list[list[str]], key: PrivateKey) -> dict:
    event = _event(kind, content, tags, key.public_key_xonly.format().hex())
    event["sig"] = key.sign_schnorr(bytes.fromhex(event["id"]), os.urandom(32)).hex()
    return event


def verify(event: dict) -> bool:
    expected = _event(event["kind"], event["content"], event["tags"], event["pubkey"], event["created_at"])["id"]
    return expected == event["id"] and PublicKeyXOnly(bytes.fromhex(event["pubkey"])).verify(
        bytes.fromhex(event["sig"]), bytes.fromhex(event["id"]))


# NIP-44 v2: the encryption NIP-46 uses between the publisher and the remote signer.
def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out, i = out + block, i + 1
    return out[:length]


def conversation_key(key: PrivateKey, pubkey_hex: str) -> bytes:
    shared_x = PublicKey(b"\x02" + bytes.fromhex(pubkey_hex)).multiply(key.secret).format()[1:]
    return hmac.new(b"nip44-v2", shared_x, hashlib.sha256).digest()


def _padded_len(n: int) -> int:
    if n <= 32:
        return 32
    next_power = 1 << (n - 1).bit_length()
    chunk = 32 if next_power <= 256 else next_power // 8
    return chunk * ((n - 1) // chunk + 1)


def _chacha(key: bytes, nonce: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.ChaCha20(key, b"\0\0\0\0" + nonce), mode=None).encryptor().update(data)


def nip44_encrypt(plaintext: str, conv_key: bytes, nonce: bytes | None = None) -> str:
    nonce = nonce or os.urandom(32)
    keys = _hkdf_expand(conv_key, nonce, 76)
    raw = plaintext.encode()
    padded = len(raw).to_bytes(2, "big") + raw + b"\0" * (_padded_len(len(raw)) - len(raw))
    ciphertext = _chacha(keys[:32], keys[32:44], padded)
    mac = hmac.new(keys[44:], nonce + ciphertext, hashlib.sha256).digest()
    return base64.b64encode(b"\x02" + nonce + ciphertext + mac).decode()


def nip44_decrypt(payload: str, conv_key: bytes) -> str:
    data = base64.b64decode(payload)
    if data[0] != 2:
        raise ValueError(f"NIP-44 version {data[0]} not supported")
    nonce, ciphertext, mac = data[1:33], data[33:-32], data[-32:]
    keys = _hkdf_expand(conv_key, nonce, 76)
    if not hmac.compare_digest(mac, hmac.new(keys[44:], nonce + ciphertext, hashlib.sha256).digest()):
        raise ValueError("NIP-44: invalid MAC")
    padded = _chacha(keys[:32], keys[32:44], ciphertext)
    return padded[2:2 + int.from_bytes(padded[:2], "big")].decode()


def parse_bunker(uri: str) -> tuple[str, list[str], str]:
    """bunker://<signer pubkey>?relay=wss://...&secret=... -> (pubkey, relays, secret)."""
    parsed = urllib.parse.urlparse(uri)
    query = urllib.parse.parse_qs(parsed.query)
    return parsed.netloc, query.get("relay", []), (query.get("secret") or [""])[0]


class RemoteSigner:
    """NIP-46 client: the user's key stays in the signer app (Amber, nsec.app...), the publisher keeps only a client key."""

    def __init__(self, uri: str, client_key: PrivateKey, timeout: float = 120):
        self.signer, self.relays, self.secret = parse_bunker(uri)
        self.key, self.timeout = client_key, timeout
        self.client_pubkey = client_key.public_key_xonly.format().hex()
        self.conv = conversation_key(client_key, self.signer)
        self.ws = None

    def __enter__(self):
        errors = []
        for relay in self.relays:
            try:
                self.ws = connect(relay, open_timeout=15, close_timeout=5, max_size=None)
                break
            except Exception as e:
                errors.append(f"{relay}: {e}")
        if not self.ws:
            raise RuntimeError(f"nessun relay del bunker raggiungibile ({'; '.join(errors) or 'nessun relay'})")
        self.ws.send(json.dumps(["REQ", "nip46", {"kinds": [24133], "#p": [self.client_pubkey],
                                                   "since": int(time.time()) - 10}]))
        return self

    def __exit__(self, *exc):
        self.ws.close()

    def request(self, method: str, params: list[str]) -> str:
        rid = secrets.token_hex(8)
        body = json.dumps({"id": rid, "method": method, "params": params})
        event = sign_local(24133, nip44_encrypt(body, self.conv), [["p", self.signer]], self.key)
        self.ws.send(json.dumps(["EVENT", event]))
        deadline, warned = time.time() + self.timeout, False
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise RuntimeError(f"il firmatario Nostr non ha risposto a {method} entro {self.timeout:.0f}s "
                                   "(app aperta? permessi concessi?)")
            try:
                msg = json.loads(self.ws.recv(timeout=left))
            except TimeoutError:
                continue
            if msg[0] != "EVENT" or msg[2].get("pubkey") != self.signer:
                continue
            try:
                reply = json.loads(nip44_decrypt(msg[2]["content"], self.conv))
            except Exception:
                continue
            if reply.get("id") != rid:
                continue
            if reply.get("result") == "auth_url":
                if not warned:
                    notify(f"🔑 Il firmatario Nostr chiede un'approvazione: {reply.get('error')}")
                    deadline, warned = time.time() + 600, True
                continue
            if reply.get("error"):
                raise RuntimeError(f"firmatario Nostr, {method}: {reply['error']}")
            return reply.get("result", "")

    def sign(self, kind: int, content: str, tags: list[list[str]]) -> dict:
        template = {"kind": kind, "content": content, "tags": tags, "created_at": int(time.time())}
        event = json.loads(self.request("sign_event", [json.dumps(template, ensure_ascii=False)]))
        if not verify(event) or event["kind"] != kind or event["content"] != content:
            raise RuntimeError("il firmatario Nostr ha restituito un evento non valido")
        return event


class LocalSigner:
    def __init__(self, key: PrivateKey):
        self.key = key

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def sign(self, kind: int, content: str, tags: list[list[str]]) -> dict:
        return sign_local(kind, content, tags, self.key)


def signer() -> LocalSigner | RemoteSigner:
    """The bunker wins when both are configured: no reason to keep the nsec on the Pi then."""
    if config.NOSTR_BUNKER and config.NOSTR_CLIENT_KEY:
        return RemoteSigner(config.NOSTR_BUNKER, parse_key(config.NOSTR_CLIENT_KEY))
    return LocalSigner(parse_key(config.NOSTR_NSEC))


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def blossom_upload(path: str, mime: str, signer) -> dict:
    digest = _sha256(path)
    auth = signer.sign(24242, f"Upload {os.path.basename(path)}",
                       [["t", "upload"], ["x", digest], ["expiration", str(int(time.time()) + 3600)]])
    with open(path, "rb") as f:
        r = requests.put(f"{config.BLOSSOM_SERVER}/upload", data=f, timeout=3600, headers={
            "Authorization": "Nostr " + base64.b64encode(json.dumps(auth).encode()).decode(),
            "Content-Type": mime,
            "Content-Length": str(os.path.getsize(path)),
            "X-SHA-256": digest,
        })
    if r.status_code >= 400:
        raise RuntimeError(f"Blossom upload: HTTP {r.status_code} {r.headers.get('X-Reason', r.text[:200])}")
    blob = r.json()
    blob.setdefault("sha256", digest)
    return blob


def _imeta(video: Video, blob: dict, image: str = "") -> list[str]:
    tag = ["imeta", f"url {blob['url']}", "m video/mp4", f"x {blob['sha256']}", f"dim {video.dim}",
           f"duration {video.duration:.1f}"]
    if image:
        tag.append(f"image {image}")
    return tag


def publish(events: list[dict]) -> list[str]:
    """Sends every event to every relay; returns the relays that accepted all of them."""
    accepted = []
    for relay in config.NOSTR_RELAYS:
        try:
            with connect(relay, open_timeout=15, close_timeout=5) as ws:
                ok = True
                for ev in events:
                    ws.send(json.dumps(["EVENT", ev]))
                    while True:
                        msg = json.loads(ws.recv(timeout=30))
                        if msg[0] == "OK" and msg[1] == ev["id"]:
                            ok = ok and bool(msg[2])
                            break
                if ok:
                    accepted.append(relay)
        except Exception as e:
            print(f"Relay {relay}: {e}")
    if not accepted:
        raise RuntimeError("no relay accepted the events")
    return accepted


def _hashtags(texts: dict) -> list[str]:
    return [h.lstrip("#").lower() for h in texts.get("hashtags", [])]


def post_video(horizontal: Video, texts: dict, thumb: str | None, upload_path) -> str:
    """Horizontal video in the feed: kind 21 (NIP-71) plus the same video as a kind 1 note.
    upload_path(video) gives the file to upload (a smaller copy when the original exceeds the server's limit)."""
    hashtags = _hashtags(texts)
    title, text = texts["title"], texts["text"]
    with signer() as s:
        image = blossom_upload(thumb, "image/jpeg", s)["url"] if thumb else ""
        blob = blossom_upload(upload_path(horizontal), "video/mp4", s)
        tags = [["title", title], ["published_at", str(int(time.time()))], ["alt", title], _imeta(horizontal, blob, image)]
        video = s.sign(21, text, tags + [["t", h] for h in hashtags])
        # Most clients only show kind 1 notes: the same video as a plain note reaches them too.
        note = f"{text}\n\n{blob['url']}" + ("\n\n" + " ".join(f"#{h}" for h in hashtags) if hashtags else "")
        events = [video, s.sign(1, note, [_imeta(horizontal, blob, image)] + [["t", h] for h in hashtags])]
    relays = publish(events)
    return f"https://njump.me/{bech32_encode('note', bytes.fromhex(events[-1]['id']))} ({len(relays)} relay)"


def post_story(vertical: Video, caption: str, hashtags: list[str], thumb: str | None, upload_path) -> str:
    """Vertical video as a story: kind 22 only (short-video clients), no kind 1 note in the feed,
    and a NIP-40 expiration like a Telegram story unless NOSTR_STORY_HOURS is 0."""
    with signer() as s:
        image = blossom_upload(thumb, "image/jpeg", s)["url"] if thumb else ""
        blob = blossom_upload(upload_path(vertical), "video/mp4", s)
        tags = [["title", caption], ["published_at", str(int(time.time()))], ["alt", caption], _imeta(vertical, blob, image)]
        if config.NOSTR_STORY_HOURS:
            tags.append(["expiration", str(int(time.time()) + config.NOSTR_STORY_HOURS * 3600)])
        event = s.sign(22, caption, tags + [["t", h.lstrip("#").lower()] for h in hashtags])
    relays = publish([event])
    return f"https://njump.me/{bech32_encode('note', bytes.fromhex(event['id']))} ({len(relays)} relay)"
