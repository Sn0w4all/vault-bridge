"""Password, session cookie and login throttle.

Standard library only: `python3 -m web passwd` runs on the server's own Python.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

ITERATIONS = 600_000
SCHEME = "pbkdf2_sha256"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    """`scheme:iterations:salt:hash`. No `$` in it: compose would take it for a variable."""
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{SCHEME}:{iterations}:{_b64(salt)}:{_b64(key)}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, want = stored.split(":")
        if scheme != SCHEME:
            return False
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(key, _unb64(want))
    except ValueError:  # also a broken base64
        return False


class Sessions:
    """A signed cookie `<expiry>.<nonce>.<signature>`, nothing kept on the server.

    The key mixes in the password hash, so a new password ends every session. Logging out
    removes the cookie from the browser; a copied cookie lives until it expires.
    """

    def __init__(self, secret: str, password_hash: str, days: int) -> None:
        self._key = hmac.new(secret.encode(), password_hash.encode(), "sha256").digest()
        self.max_age = days * 86400

    def _sign(self, text: str) -> str:
        return _b64(hmac.new(self._key, text.encode(), "sha256").digest())

    def issue(self, now: float | None = None) -> str:
        body = f"{int((now or time.time()) + self.max_age)}.{secrets.token_hex(8)}"
        return f"{body}.{self._sign(body)}"

    def valid(self, cookie: str, now: float | None = None) -> bool:
        try:
            expiry, nonce, signature = cookie.split(".")
            alive = int(expiry) > (now or time.time())
        except ValueError:
            return False
        return alive and hmac.compare_digest(signature, self._sign(f"{expiry}.{nonce}"))

    def csrf(self, cookie: str) -> str:
        """The token every form sends back: another site can neither read nor guess it."""
        return self._sign(f"csrf:{cookie}")


class Throttle:
    """After LIMIT failed logins within WINDOW seconds, no login is checked until it passes."""

    LIMIT = 5
    WINDOW = 900

    def __init__(self) -> None:
        self._failures: list[float] = []

    def wait(self, now: float) -> int:
        """Seconds until a login is checked again; 0 = now."""
        self._failures = [t for t in self._failures if now - t < self.WINDOW]
        if len(self._failures) < self.LIMIT:
            return 0
        return int(self.WINDOW - (now - self._failures[0])) + 1

    def failed(self, now: float) -> None:
        self._failures.append(now)

    def passed(self) -> None:
        self._failures.clear()
