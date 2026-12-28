"""OAuth token handling and one authenticated HTTP helper shared by every Google API."""

import asyncio
import json
import time
from urllib.parse import urlencode

import httpx

from .config import Config
from .db import Database
from .security import Security

DRIVE_READ = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_FULL = "https://www.googleapis.com/auth/drive"
PHOTOS = "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
YOUTUBE = "https://www.googleapis.com/auth/youtube"


class Transient(Exception):
    """Worth retrying with backoff."""

    def __init__(self, message: str, delay: float | None = None):
        super().__init__(message)
        self.delay = delay


class Permanent(Exception):
    """Retrying will not help without the user doing something."""


class NeedsReconnect(Exception):
    """The refresh token is missing, expired or revoked."""


class ApiError(Exception):
    def __init__(self, status: int, reason: str, message: str, retry_after: float | None = None):
        super().__init__(f"{message} (HTTP {status}{', ' + reason if reason else ''})")
        self.status, self.reason, self.message, self.retry_after = status, reason, message, retry_after

    @property
    def transient(self) -> bool:
        return self.status in (408, 429) or self.status >= 500 or self.reason in {
            "rateLimitExceeded", "userRateLimitExceeded", "backendError", "internalError"}


def parse_error(resp: httpx.Response) -> ApiError:
    """`resp` must already be read."""
    reason, message = "", resp.reason_phrase or "Request failed"
    try:
        err = resp.json()["error"]
        if isinstance(err, dict):
            message = err.get("message") or message
            details = err.get("errors") or []
            reason = (details[0].get("reason") if details else "") or err.get("status") or ""
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        pass
    after = resp.headers.get("retry-after", "")
    return ApiError(resp.status_code, reason, message, float(after) if after.isdigit() else None)


class Google:
    def __init__(self, cfg: Config, db: Database, sec: Security):
        self.cfg, self.db, self.sec = cfg, db, sec
        # A read timeout applies per read, so it bounds stalls and not whole transfers.
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20, read=180), follow_redirects=True,
                                      limits=httpx.Limits(max_connections=30))
        self._access: dict[str, tuple[str, float]] = {}
        self._locks = {"source": asyncio.Lock(), "youtube": asyncio.Lock()}

    def scopes(self, kind: str) -> list[str]:
        if kind == "youtube":
            return [YOUTUBE]
        return [DRIVE_FULL if self.cfg.drive_move_completed else DRIVE_READ, PHOTOS]

    def consent_url(self, kind: str, state: str) -> str:
        return f"{self.cfg.accounts_url}/o/oauth2/v2/auth?" + urlencode({
            "client_id": self.cfg.google_client_id, "redirect_uri": self.cfg.redirect_uri, "response_type": "code",
            "scope": " ".join(self.scopes(kind)), "state": state,
            # Both are needed for Google to hand back a refresh token every time.
            "access_type": "offline", "prompt": "consent select_account"})

    async def exchange(self, kind: str, code: str) -> None:
        resp = await self.http.post(f"{self.cfg.oauth_url}/token", data={
            "code": code, "client_id": self.cfg.google_client_id, "client_secret": self.cfg.google_client_secret,
            "redirect_uri": self.cfg.redirect_uri, "grant_type": "authorization_code"})
        body = resp.json() if resp.status_code == 200 else {}
        if "refresh_token" not in body:
            raise Permanent("Google didn’t return a long-lived token. Try connecting again.")
        granted = set(body.get("scope", "").split())
        if kind == "youtube" and YOUTUBE not in granted:
            raise Permanent("The YouTube permission was left unticked. Connect again and allow it.")
        if kind == "source" and not granted & {DRIVE_READ, DRIVE_FULL, PHOTOS}:
            raise Permanent("No Drive or Photos permission was granted. Connect again and tick the boxes.")
        self._access[kind] = (body["access_token"], time.time() + body.get("expires_in", 3600) - 120)
        label = await self._label(kind, granted)
        await asyncio.to_thread(self.db.set, f"account:{kind}", {
            "token": self.sec.encrypt(body["refresh_token"]), "scopes": sorted(granted), "label": label, "broken": False})

    async def _label(self, kind: str, granted: set[str]) -> str:
        try:
            if kind == "youtube":
                data = await self.call(kind, "GET", f"{self.cfg.apis_url}/youtube/v3/channels", params={"part": "snippet", "mine": "true"})
                if not data.get("items"):
                    raise Permanent("That Google account has no YouTube channel. Create one, or pick the right account.")
                return data["items"][0]["snippet"]["title"]
            if granted & {DRIVE_READ, DRIVE_FULL}:
                data = await self.call(kind, "GET", f"{self.cfg.apis_url}/drive/v3/about", params={"fields": "user(emailAddress)"})
                return data["user"]["emailAddress"]
        except (ApiError, httpx.HTTPError, KeyError):
            pass
        return "Connected"

    def account(self, kind: str) -> dict:
        """Connection state that is safe to show in the browser."""
        acct = self.db.get(f"account:{kind}")
        if not acct:
            return {"connected": False, "label": None, "broken": False, "drive": False, "photos": False, "move": False}
        scopes = set(acct["scopes"])
        readable = self.sec.decrypt(acct["token"]) is not None
        return {"connected": readable and not acct["broken"], "label": acct["label"], "broken": acct["broken"] or not readable,
                "drive": bool(scopes & {DRIVE_READ, DRIVE_FULL}), "photos": PHOTOS in scopes, "move": DRIVE_FULL in scopes}

    async def disconnect(self, kind: str) -> None:
        acct = await asyncio.to_thread(self.db.get, f"account:{kind}")
        self._access.pop(kind, None)
        await asyncio.to_thread(self.db.delete, f"account:{kind}")
        token = self.sec.decrypt(acct["token"]) if acct else None
        if token:
            try:  # best effort: our copy is already gone
                await self.http.post(f"{self.cfg.oauth_url}/revoke", data={"token": token})
            except httpx.HTTPError:
                pass

    async def token(self, kind: str, stale: str | None = None) -> str:
        """A valid access token. Pass the one that just got a 401 as `stale` to force a refresh."""
        async with self._locks[kind]:
            cached = self._access.get(kind)
            if cached and cached[1] > time.time() and cached[0] != stale:
                return cached[0]
            acct = await asyncio.to_thread(self.db.get, f"account:{kind}")
            refresh = self.sec.decrypt(acct["token"]) if acct and not acct["broken"] else None
            if not refresh:
                raise NeedsReconnect(kind)
            try:
                resp = await self.http.post(f"{self.cfg.oauth_url}/token", data={
                    "client_id": self.cfg.google_client_id, "client_secret": self.cfg.google_client_secret,
                    "refresh_token": refresh, "grant_type": "refresh_token"})
            except httpx.HTTPError as e:
                raise Transient(f"Couldn’t reach Google sign-in ({type(e).__name__})") from e
            if resp.status_code != 200:
                if "invalid_grant" in resp.text:
                    await asyncio.to_thread(self.db.set, f"account:{kind}", {**acct, "broken": True})
                    raise NeedsReconnect(kind)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise Transient("Google sign-in is temporarily unavailable")
                raise Permanent("Google rejected this app’s client ID or secret. Check GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.")
            body = resp.json()
            self._access[kind] = (body["access_token"], time.time() + body.get("expires_in", 3600) - 120)
            return body["access_token"]

    async def send(self, kind: str, method: str, url: str, *, headers: dict | None = None, stream: bool = False,
                   follow_redirects: bool = True, **kw) -> httpx.Response:
        """One authenticated request, refreshing the token once on 401. Status codes are the caller's job."""
        token = await self.token(kind)
        for last in (False, True):
            req = self.http.build_request(method, url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kw)
            resp = await self.http.send(req, stream=stream, follow_redirects=follow_redirects)
            if resp.status_code != 401 or last:
                return resp
            await resp.aclose()
            token = await self.token(kind, stale=token)
        raise AssertionError("unreachable")

    async def call(self, kind: str, method: str, url: str, **kw) -> dict:
        """JSON request that raises ApiError on any failure status."""
        resp = await self.send(kind, method, url, **kw)
        if resp.status_code >= 400:
            raise parse_error(resp)
        return json.loads(resp.content) if resp.content else {}
