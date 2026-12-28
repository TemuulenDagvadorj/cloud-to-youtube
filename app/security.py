"""Encryption at rest, signed cookies and constant-time checks."""

import base64
import hashlib
import hmac
import time

from cryptography.fernet import Fernet, InvalidToken


class Security:
    def __init__(self, secret_key: str, admin_password: str):
        self._fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"enc:" + secret_key.encode()).digest()))
        # The password is part of the signing key, so changing it signs every browser out.
        self._sign_key = hashlib.sha256(f"sign:{secret_key}:{admin_password}".encode()).digest()

    def encrypt(self, text: str) -> str:
        return self._fernet.encrypt(text.encode()).decode()

    def decrypt(self, blob: str | None) -> str | None:
        """None when absent or written under a different SECRET_KEY."""
        if not blob:
            return None
        try:
            return self._fernet.decrypt(blob.encode()).decode()
        except InvalidToken:
            return None

    def sign(self, value: str, ttl: int) -> str:
        body = f"{value}|{int(time.time()) + ttl}"
        mac = hmac.new(self._sign_key, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}|{mac}"

    def verify(self, token: str | None) -> str | None:
        try:
            body, mac = (token or "").rsplit("|", 1)
            value, expires = body.rsplit("|", 1)
            expected = hmac.new(self._sign_key, body.encode(), hashlib.sha256).hexdigest()
            if hmac.compare_digest(mac.encode(), expected.encode()) and int(expires) > time.time():
                return value
        except ValueError:
            pass
        return None


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
