"""YouTube Data API v3: resumable upload, status and playlists."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .google import ApiError, Google, Transient, parse_error

PACIFIC = ZoneInfo("America/Los_Angeles")


def next_reset(now: datetime | None = None) -> float:
    """YouTube quota resets at midnight Pacific. A few minutes' margin avoids arriving early."""
    now = (now or datetime.now(PACIFIC)).astimezone(PACIFIC)
    return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), PACIFIC).timestamp() + 300


def quota_day() -> str:
    return datetime.now(PACIFIC).date().isoformat()


class QuotaExhausted(Exception):
    """Nothing new can be uploaded until a known time; the whole queue waits."""

    def __init__(self, reason: str, until: float):
        super().__init__(reason)
        self.until = until


class SessionGone(Exception):
    """YouTube no longer recognises the upload session."""


class ChunkRefused(Transient):
    """A chunk didn't fit, e.g. one sent just before a restart landed late. Asking for the offset again fixes that."""


@dataclass
class Progress:
    offset: int = 0
    video: dict | None = None  # set once YouTube has the whole file


def raise_for_quota(e: ApiError) -> None:
    text = e.message.lower()
    if e.reason in ("quotaExceeded", "dailyLimitExceeded") or (e.status in (403, 429) and "quota" in text and "per day" in text):
        raise QuotaExhausted("Today’s YouTube API allowance is used up.", next_reset()) from e
    if e.reason == "uploadLimitExceeded":
        until = datetime.now(PACIFIC).timestamp() + 6 * 3600
        raise QuotaExhausted("YouTube says this channel has reached its own upload limit for now.", until) from e
    if e.reason == "accessNotConfigured":  # a setup mistake: hold the queue instead of failing every video in it
        raise QuotaExhausted("The YouTube Data API isn’t enabled in your Google Cloud project. Enable it, then resume.",
                             datetime.now(PACIFIC).timestamp() + 3600) from e


class ChunkBody:
    """A request body that can be emptied. httpx's request and response refer to each other, so a plain bytes
    body stays in memory until the garbage collector next runs, which over a large video adds up to hundreds of MB."""

    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        for i in range(0, len(self.data), 256 * 1024):
            yield self.data[i:i + 256 * 1024]


class YouTube:
    def __init__(self, google: Google):
        self.google = google
        self.api = f"{google.cfg.apis_url}/youtube/v3"
        self.upload_api = f"{google.cfg.apis_url}/upload/youtube/v3/videos"

    async def _call(self, method: str, path: str, **kw) -> dict:
        try:
            return await self.google.call("youtube", method, f"{self.api}/{path}", **kw)
        except ApiError as e:
            raise_for_quota(e)
            raise

    # --- upload --------------------------------------------------------------------
    async def start(self, body: dict, size: int | None, mime: str, notify: bool) -> str:
        headers = {"X-Upload-Content-Type": mime if mime.startswith("video/") else "application/octet-stream"}
        if size is not None:
            headers["X-Upload-Content-Length"] = str(size)
        resp = await self.google.send("youtube", "POST", self.upload_api, json=body, headers=headers, params={
            "uploadType": "resumable", "part": ",".join(body), "notifySubscribers": str(notify).lower()})
        if resp.status_code >= 400:
            e = parse_error(resp)
            raise_for_quota(e)
            raise e
        if "location" not in resp.headers:
            raise Transient("YouTube didn’t return an upload address")
        return resp.headers["location"]

    async def put(self, url: str, data: bytes, offset: int, total: int | None) -> Progress:
        end = offset + len(data) - 1
        return await self._put(url, data, f"bytes {offset}-{end}/{'*' if total is None else total}", offset + len(data) == total)

    async def query(self, url: str, total: int | None) -> Progress:
        """Ask how much has arrived. Also how we learn an upload finished if its reply was lost."""
        return await self._put(url, b"", f"bytes */{'*' if total is None else total}", False)

    async def _put(self, url: str, data: bytes, content_range: str, final: bool) -> Progress:
        headers = {"Content-Range": content_range, "Content-Type": "application/octet-stream", "Content-Length": str(len(data))}
        body = ChunkBody(data)
        try:
            resp = await self.google.send("youtube", "PUT", url, content=body, headers=headers, follow_redirects=False,
                                          timeout=httpx.Timeout(180, connect=20, read=600 if final else 180))
        finally:
            body.data = b""
        if resp.status_code in (200, 201):
            try:
                video = json.loads(resp.content)
                video["id"]
            except (ValueError, KeyError, TypeError) as e:
                raise Transient("YouTube finished the upload but its reply was unreadable") from e
            return Progress(video=video)
        if resp.status_code == 308:
            received = resp.headers.get("range")  # "bytes=0-1234"; absent when nothing was kept
            return Progress(offset=int(received.rsplit("-", 1)[1]) + 1 if received else 0)
        e = parse_error(resp)
        raise_for_quota(e)
        if e.transient or e.status == 401:
            raise e
        if data and e.status not in (404, 410):
            raise ChunkRefused(f"YouTube refused part of the video: {e.message}") from e
        raise SessionGone(str(e)) from e

    # --- after the upload ------------------------------------------------------------
    async def videos(self, ids: list[str]) -> dict[str, dict]:
        data = await self._call("GET", "videos", params={"part": "status,processingDetails", "id": ",".join(ids), "maxResults": 50})
        return {v["id"]: v for v in data.get("items", [])}

    async def playlists(self) -> list[dict]:
        out, page = [], None
        while True:
            params = {"part": "snippet", "mine": "true", "maxResults": 50} | ({"pageToken": page} if page else {})
            data = await self._call("GET", "playlists", params=params)
            out += [{"id": p["id"], "title": p["snippet"]["title"]} for p in data.get("items", [])]
            page = data.get("nextPageToken")
            if not page:
                return out

    async def add_to_playlist(self, playlist: str, video: str) -> None:
        """Checks first, so repeating it after a lost reply can't add the video twice."""
        found = await self._call("GET", "playlistItems", params={"part": "id", "playlistId": playlist, "videoId": video})
        if not found.get("items"):
            await self._call("POST", "playlistItems", params={"part": "snippet"}, json={
                "snippet": {"playlistId": playlist, "resourceId": {"kind": "youtube#video", "videoId": video}}})
