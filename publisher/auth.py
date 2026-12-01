"""One-off logins: python -m publisher.auth youtube|nostr [bunker://...]|instagram [token]. Prints the .env lines."""
import http.server
import os
import secrets
import sys
import time
import urllib.parse
import webbrowser

import requests

REDIRECT = "http://localhost:8765/callback"


def _wait_for_code(url: str, state: str) -> str:
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.end_headers()
            self.wfile.write("Fatto, puoi chiudere questa scheda.".encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("localhost", 8765), Handler)
    print(f"Apri questo link se il browser non parte:\n{url}\n")
    webbrowser.open(url)
    while "code" not in result and "error" not in result:
        server.handle_request()
    if result.get("state") != state or "code" not in result:
        sys.exit(f"Login fallito: {result}")
    return result["code"]


def _need(name: str) -> str:
    value = os.getenv(name) or input(f"{name}: ").strip()
    if not value:
        sys.exit(f"{name} mancante")
    return value


def youtube() -> None:
    client_id, secret = _need("YOUTUBE_CLIENT_ID"), _need("YOUTUBE_CLIENT_SECRET")
    state = secrets.token_urlsafe(16)
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code", "state": state,
        # force-ssl on top of upload: captions, thumbnails, playlists and the channel's own handle.
        "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.force-ssl https://www.googleapis.com/auth/yt-analytics.readonly",
        "access_type": "offline", "prompt": "consent",
    })
    code = _wait_for_code(url, state)
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "code": code, "client_id": client_id, "client_secret": secret,
        "redirect_uri": REDIRECT, "grant_type": "authorization_code",
    })
    r.raise_for_status()
    print(f"\nYOUTUBE_CLIENT_ID={client_id}\nYOUTUBE_CLIENT_SECRET={secret}\nYOUTUBE_REFRESH_TOKEN={r.json()['refresh_token']}")


def nostr() -> None:
    """Pairs a NIP-46 signer (Amber, nsec.app...): with a bunker:// URI as argument it connects to it, otherwise it
    prints a nostrconnect:// URI to paste or scan in the signer app. The nsec never leaves the app."""
    import subprocess

    from coincurve import PrivateKey

    from .platforms import nostr as n

    client = PrivateKey()
    client_pubkey = client.public_key_xonly.format().hex()
    secret = secrets.token_hex(16)
    if len(sys.argv) > 2 and sys.argv[2].startswith("bunker://"):
        signer_pubkey, relays, bunker_secret = n.parse_bunker(sys.argv[2])
        uri = n.urllib.parse.urlunparse(("bunker", signer_pubkey, "", "", n.urllib.parse.urlencode({"relay": relays}, doseq=True), ""))
        with n.RemoteSigner(uri, client, timeout=300) as s:
            s.request("connect", [signer_pubkey, bunker_secret, PERMS])
            user = s.request("get_public_key", [])
    else:
        relays = (os.environ.get("NOSTR_CONNECT_RELAYS") or "wss://relay.nsec.app,wss://nos.lol").split(",")
        link = f"nostrconnect://{client_pubkey}?" + urllib.parse.urlencode(
            {"relay": relays, "secret": secret, "perms": PERMS, "name": "Ortixify publisher"}, doseq=True)
        print(f"Incolla (o scansiona) questo link nell'app che custodisce la chiave (Amber, nsec.app...):\n\n{link}\n")
        try:
            subprocess.run(["qrencode", "-t", "ansiutf8", link], check=True)
        except Exception:
            pass
        signer_pubkey = _wait_nostrconnect(n, client, relays, secret)
        uri = n.urllib.parse.urlunparse(("bunker", signer_pubkey, "", "", n.urllib.parse.urlencode({"relay": relays}, doseq=True), ""))
        with n.RemoteSigner(uri, client, timeout=300) as s:
            user = s.request("get_public_key", [])
    print(f"\nCollegato: {n.bech32_encode('npub', bytes.fromhex(user))}\n\n"
          f"NOSTR_BUNKER={uri}\nNOSTR_CLIENT_KEY={client.secret.hex()}\nNOSTR_NSEC=")


def instagram() -> None:
    """Takes the long-lived token that the Meta app dashboard generates for the account (Instagram API with
    Instagram Login > Generate token) and prints the .env lines; the publisher refreshes it from then on."""
    token = sys.argv[2] if len(sys.argv) > 2 else _need("INSTAGRAM_TOKEN")
    r = requests.get("https://graph.instagram.com/me", timeout=30,
                     params={"fields": "user_id,username,account_type", "access_token": token})
    if r.status_code >= 400:
        sys.exit(f"Token rifiutato: {r.text[:300]}")
    me = r.json()
    if me.get("account_type") not in ("BUSINESS", "MEDIA_CREATOR"):
        print(f"Attenzione: @{me.get('username')} è {me.get('account_type')}, serve un account professionale (creator o business).")
    print(f"\nCollegato: @{me.get('username')}\n\nINSTAGRAM_TOKEN={token}\nINSTAGRAM_USER_ID={me['user_id']}")


PERMS = "sign_event:1,sign_event:21,sign_event:22,sign_event:24242,get_public_key"


def _wait_nostrconnect(n, client, relays: list[str], secret: str, timeout: float = 600) -> str:
    """Waits for the signer's connect reply on any of the relays; returns the remote signer's pubkey."""
    import json
    import threading

    client_pubkey = client.public_key_xonly.format().hex()
    found: dict = {}

    def listen(relay: str) -> None:
        try:
            with n.connect(relay, open_timeout=15, close_timeout=5) as ws:
                ws.send(json.dumps(["REQ", "pair", {"kinds": [24133], "#p": [client_pubkey], "since": int(time.time()) - 10}]))
                while not found:
                    try:
                        msg = json.loads(ws.recv(timeout=2))
                    except TimeoutError:
                        continue
                    if msg[0] != "EVENT":
                        continue
                    try:
                        reply = json.loads(n.nip44_decrypt(msg[2]["content"], n.conversation_key(client, msg[2]["pubkey"])))
                    except Exception:
                        continue
                    if reply.get("result") == secret:
                        found["pubkey"] = msg[2]["pubkey"]
        except Exception as e:
            print(f"Relay {relay}: {e}")

    for relay in relays:
        threading.Thread(target=listen, args=(relay,), daemon=True).start()
    deadline = time.time() + timeout
    while not found and time.time() < deadline:
        time.sleep(0.5)
    if not found:
        sys.exit("Nessuna risposta dal firmatario entro 10 minuti.")
    return found["pubkey"]


if __name__ == "__main__":
    {"youtube": youtube, "nostr": nostr, "instagram": instagram}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: sys.exit(__doc__))()
