"""Native account sign-in through the Hush dashboard and a loopback callback."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

import requests
from pathlib import Path

_CALLBACK_PAGE = Path(__file__).resolve().parents[1] / "web" / "ui" / "connection.html"
if not _CALLBACK_PAGE.exists():
    _CALLBACK_PAGE = Path(sys.executable).parent.parent / "Resources" / "ui" / "connection.html"


class DesktopAccountError(RuntimeError):
    pass


class DesktopAccount:
    def __init__(self, server_url: str, keychain):
        parsed = urlsplit(server_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise DesktopAccountError("Set the HTTPS Hush Cloud address before signing in.")
        self.server_url = server_url.rstrip("/")
        self._keychain = keychain
        self._lock = threading.Lock()
        self._connecting = False
        self._token = ""
        self._expires_at = 0
        self._message = ""
        saved = keychain.read()
        if saved:
            token, _, expiry = saved.partition(".")
            if expiry.isascii() and expiry.isdigit() and len(expiry) < 14 and len(token) == 43:
                self._token, self._expires_at = token, int(expiry)

    def status(self) -> dict:
        with self._lock:
            return {
                "connected": bool(self._token and self._expires_at > time.time()),
                "connecting": self._connecting,
                "expires_at": self._expires_at,
                "message": self._message,
            }

    def recording_token(self, minimum_seconds: float) -> str:
        with self._lock:
            if self._token and self._expires_at - time.time() >= minimum_seconds:
                return self._token
        raise DesktopAccountError("Sign in from the Hush dashboard before recording. Your session may have expired.")

    def cloud_api(self, method: str, path: str, params: dict | None = None) -> tuple[int, object]:
        """Call one Hush Cloud endpoint as the signed-in account.

        The session token stays inside this object: callers get only the
        status code and the decoded JSON body. Raises when there is no usable
        session or the service cannot be reached.
        """
        with self._lock:
            token = self._token if self._expires_at - time.time() > 30 else ""
        if not token:
            raise DesktopAccountError("Sign in from the Hush dashboard to see your history.")
        try:
            response = requests.request(
                method, self.server_url + path, params=params, timeout=(3, 6),
                allow_redirects=False,
                # Changing requests are accepted only with a same-host Origin.
                headers={"Authorization": f"Bearer {token}", "Origin": self.server_url},
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            return response.status_code, body
        except requests.RequestException:
            raise DesktopAccountError("Could not reach Hush Cloud. Try again when the service is available.") from None

    def connect(self) -> None:
        with self._lock:
            if self._connecting:
                return
            self._connecting = True
            self._message = "Complete sign-in in your browser."
        threading.Thread(target=self._connect, daemon=True).start()

    def disconnect(self) -> None:
        with self._lock:
            if self._connecting:
                raise DesktopAccountError("Finish the sign-in attempt before signing out.")
            self._revoke(self._token)
            self._keychain.clear()
            self._token, self._expires_at = "", 0
            self._message = "Signed out."

    def _revoke(self, token):
        if token:
            self._cloud_request("DELETE", "/account/desktop/session", headers={"Authorization": f"Bearer {token}"})

    def _cloud_request(self, method, path, **kwargs):
        try:
            response = requests.request(
                method, self.server_url + path, timeout=(3, 8), allow_redirects=False, **kwargs,
            )
            if response.status_code == 200:
                return response.json()
        except (ValueError, requests.RequestException):
            raise DesktopAccountError("Could not reach Hush Cloud. Try again when the service is available.") from None
        raise DesktopAccountError("Hush Cloud could not complete the request. Try signing in again.")

    def _connect(self):
        new_token = ""
        try:
            verifier = secrets.token_urlsafe(32)
            state = secrets.token_urlsafe(32)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            code = self._browser_code(challenge, state)
            response = self._cloud_request("POST", "/account/desktop/exchange", json={"code": code, "verifier": verifier})
            token, expiry = response.get("token"), response.get("expires_at")
            if not isinstance(token, str) or len(token) != 43 or not isinstance(expiry, int) or expiry <= time.time():
                raise DesktopAccountError("Hush Cloud returned an invalid desktop session.")
            new_token = token
            self._keychain.write(f"{token}.{expiry}")
            with self._lock:
                previous = self._token
                self._token, self._expires_at = token, expiry
                self._message = "Signed in."
            if previous:
                self._revoke(previous)
        except DesktopAccountError as exc:
            with self._lock:
                self._message = str(exc)
        except Exception:
            with self._lock:
                self._message = "Could not finish sign-in. Check your Keychain and try again."
            if new_token:
                try:
                    self._revoke(new_token)
                except DesktopAccountError:
                    pass
        finally:
            with self._lock:
                self._connecting = False

    def _browser_code(self, challenge: str, state: str) -> str:
        code = []

        class Callback(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(3)
                super().setup()

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                received = query.get("state", [""])[0]
                candidate = query.get("code", [""])[0]
                valid = (
                    self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
                    and parsed.path == "/callback" and received.isascii()
                    and secrets.compare_digest(received, state)
                    and len(candidate) == 43 and candidate.isascii()
                )
                if valid:
                    code.append(candidate)
                self.send_response(200 if valid else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(
                    _CALLBACK_PAGE.read_bytes()
                    if valid else b"<!doctype html><title>Hush connection</title><p>This connection link is invalid. Start sign-in again from Hush.</p>"
                )

            def log_message(self, *_args):
                pass

        with HTTPServer(("127.0.0.1", 0), Callback) as server:
            server.timeout = 1
            query = urlencode({"port": server.server_port, "state": state, "challenge": challenge})
            if not webbrowser.open(self.server_url + "/account#" + query):
                raise DesktopAccountError("Could not open your browser for Hush sign-in.")
            deadline = time.monotonic() + 300
            while not code and time.monotonic() < deadline:
                server.handle_request()
        if code:
            return code[0]
        raise DesktopAccountError("Sign-in timed out. Start again from the Hush dashboard.")
