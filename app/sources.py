"""Where video bytes come from: Google Drive files and Google Photos picker selections."""

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from .google import ApiError, Google, Permanent, Transient, parse_error

FOLDER = "application/vnd.google-apps.folder"
VIDEO_EXT = re.compile(r"\.(mp4|mov|m4v|mkv|avi|webm|wmv|flv|mpe?g|3gpp?|mts|m2ts|ts|ogv)$", re.I)
FILE_FIELDS = "id,name,mimeType,size,md5Checksum,createdTime,capabilities(canDownload)"
MOVED_FOLDER = "Uploaded to YouTube"
READ_BYTES = 256 * 1024


@dataclass
class ByteStream:
    size: int | None  # None when the source does not say
    pieces: AsyncIterator[bytes]


def _is_video(f: dict) -> bool:
    return f["mimeType"].startswith("video/") or (
        f["mimeType"] == "application/octet-stream" and bool(VIDEO_EXT.search(f["name"])))


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


async def _skip(pieces: AsyncIterator[bytes], count: int) -> AsyncIterator[bytes]:
    """Drop the first `count` bytes, for servers that ignore Range."""
    async for piece in pieces:
        if count >= len(piece):
            count -= len(piece)
            continue
        yield piece[count:] if count else piece
        count = 0


@asynccontextmanager
async def _open(google: Google, url: str, offset: int, explain: Callable[[ApiError], Exception], params: dict | None = None):
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    resp = await google.send("source", "GET", url, headers=headers, params=params, stream=True)
    try:
        if resp.status_code not in (200, 206):
            await resp.aread()
            raise explain(parse_error(resp))
        pieces = resp.aiter_bytes(READ_BYTES)
        size = None
        if resp.status_code == 206:
            match = re.match(r"bytes (\d+)-\d+/(\d+|\*)", resp.headers.get("content-range", ""))
            if not match or int(match[1]) != offset:
                raise Transient("The source returned the wrong part of the file")
            size = None if match[2] == "*" else int(match[2])
        else:
            length = resp.headers.get("content-length")
            size = int(length) if length else None
            pieces = _skip(pieces, offset)
        yield ByteStream(size, pieces)
    finally:
        await resp.aclose()


class Drive:
    def __init__(self, google: Google):
        self.google = google
        self.api = f"{google.cfg.apis_url}/drive/v3/files"

    async def _list(self, query: str) -> AsyncIterator[dict]:
        page = None
        while True:
            params = {"q": query, "pageSize": 200, "fields": f"nextPageToken,files({FILE_FIELDS})", "orderBy": "folder,name_natural",
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
            if page:
                params["pageToken"] = page
            data = await self.google.call("source", "GET", self.api, params=params)
            for f in data.get("files", []):
                yield f
            page = data.get("nextPageToken")
            if not page:
                return

    async def browse(self, parent: str) -> dict:
        wanted = f"(mimeType = '{FOLDER}' or mimeType contains 'video/' or mimeType = 'application/octet-stream')"
        where = "sharedWithMe = true" if parent == "shared" else f"'{_quote(parent)}' in parents"
        folders, videos = [], []
        async for f in self._list(f"{where} and trashed = false and {wanted}"):
            if f["mimeType"] == FOLDER:
                folders.append({"id": f["id"], "name": f["name"]})
            elif _is_video(f):
                videos.append(f)
        return {"folders": folders, "videos": videos}

    async def walk(self, folder: str, recursive: bool) -> list[dict]:
        """Every video in a folder, optionally including subfolders."""
        found, todo, seen = [], [folder], set()
        while todo:
            current = todo.pop()
            if current in seen:
                continue
            seen.add(current)
            page = await self.browse(current)
            found += page["videos"]
            if recursive:
                todo += [f["id"] for f in page["folders"] if f["name"] != MOVED_FOLDER]
        return found

    async def meta(self, file_id: str) -> dict:
        try:
            return await self.google.call("source", "GET", f"{self.api}/{file_id}",
                                          params={"fields": FILE_FIELDS + ",parents,trashed", "supportsAllDrives": "true"})
        except ApiError as e:
            if e.status == 404:
                raise Permanent("This file is no longer in Drive, or the connected account can’t see it.") from e
            raise

    @staticmethod
    def item(f: dict) -> dict:
        return {"source": "drive", "source_id": f["id"], "checksum": f.get("md5Checksum"), "name": f["name"], "mime": f["mimeType"],
                "size": int(f["size"]) if f.get("size") else None, "source_created": f.get("createdTime")}

    async def prepare(self, job: dict) -> dict:
        """Fresh facts about the file, or Permanent if it can't be fetched."""
        f = await self.meta(job["source_id"])
        if f.get("trashed"):
            raise Permanent("This file is in the Drive trash. Restore it, then retry.")
        if not f.get("capabilities", {}).get("canDownload", True):
            raise Permanent("The file’s owner has turned off downloading.")
        return self.item(f)

    @asynccontextmanager
    async def open(self, job: dict, offset: int):
        def explain(e: ApiError) -> Exception:
            if e.reason in ("downloadQuotaExceeded", "sharingRateLimitExceeded"):
                return Transient("Drive’s download limit for this file is used up. Trying again in an hour.", 3600)
            return e

        params = {"alt": "media", "supportsAllDrives": "true"}
        async with _open(self.google, f"{self.api}/{job['source_id']}", offset, explain, params) as stream:
            yield stream

    async def move_done(self, file_id: str) -> None:
        """Move a finished file into an 'Uploaded to YouTube' folder next to it. Safe to repeat."""
        f = await self.meta(file_id)
        parent = (f.get("parents") or [None])[0]
        if not parent:
            raise Permanent("no parent folder")
        info = await self.google.call("source", "GET", f"{self.api}/{parent}", params={"fields": "id,name", "supportsAllDrives": "true"})
        if info["name"] == MOVED_FOLDER:
            return
        target = None
        async for d in self._list(f"'{_quote(parent)}' in parents and trashed = false and mimeType = '{FOLDER}' and name = '{MOVED_FOLDER}'"):
            target = d["id"]
            break
        if not target:
            target = (await self.google.call("source", "POST", self.api, params={"supportsAllDrives": "true", "fields": "id"},
                                             json={"name": MOVED_FOLDER, "mimeType": FOLDER, "parents": [parent]}))["id"]
        await self.google.call("source", "PATCH", f"{self.api}/{file_id}", json={},
                               params={"addParents": target, "removeParents": parent, "supportsAllDrives": "true", "fields": "id"})


class Photos:
    """Google Photos Picker API. Apps can no longer read albums, so the user picks and we fetch."""

    CACHE_SECONDS = 50 * 60  # download links live for 60 minutes

    def __init__(self, google: Google):
        self.google = google
        self.api = f"{google.cfg.photos_url}/v1"
        self._cache: dict[str, tuple[float, dict[str, dict]]] = {}
        self._lock = asyncio.Lock()

    async def create(self) -> dict:
        s = await self.google.call("source", "POST", f"{self.api}/sessions", json={})
        try:
            expires = datetime.fromisoformat(s["expireTime"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            expires = time.time() + 3600
        return {"id": s["id"], "uri": s["pickerUri"].rstrip("/") + "/autoclose", "expires_at": expires}

    async def is_ready(self, session: str) -> bool:
        return bool((await self.google.call("source", "GET", f"{self.api}/sessions/{session}")).get("mediaItemsSet"))

    async def videos(self, session: str, fresh: bool = False) -> dict[str, dict]:
        async with self._lock:
            hit = self._cache.get(session)
            if hit and not fresh and hit[0] > time.time():
                return hit[1]
            items, page = {}, None
            while True:
                params = {"sessionId": session, "pageSize": 100} | ({"pageToken": page} if page else {})
                data = await self.google.call("source", "GET", f"{self.api}/mediaItems", params=params)
                items |= {i["id"]: i for i in data.get("mediaItems", []) if i.get("type") == "VIDEO"}
                page = data.get("nextPageToken")
                if not page:
                    break
            self._cache = {k: v for k, v in self._cache.items() if v[0] > time.time()}
            self._cache[session] = (time.time() + self.CACHE_SECONDS, items)
            return items

    @staticmethod
    def item(i: dict, session: str) -> dict:
        f = i["mediaFile"]
        return {"source": "photos", "source_id": i["id"], "photos_session": session, "name": f.get("filename") or "Video",
                "mime": f.get("mimeType") or "video/*", "size": None, "source_created": i.get("createTime")}

    async def prepare(self, job: dict) -> dict:
        try:
            items = await self.videos(job["photos_session"])
        except ApiError as e:
            if not e.transient:
                raise Permanent("Google’s access to this pick has expired. Choose the video in Google Photos again.") from e
            raise
        item = items.get(job["source_id"])
        if not item:
            raise Permanent("This video is no longer in your Google Photos pick. Choose it again.")
        state = item["mediaFile"].get("mediaFileMetadata", {}).get("videoMetadata", {}).get("processingStatus")
        if state == "FAILED":
            raise Permanent("Google Photos couldn’t process this video, so it can’t be downloaded.")
        if state == "PROCESSING":
            self._cache.pop(job["photos_session"], None)
            raise Transient("Google Photos is still processing this video.", 300)
        # The size is unknown here; keep one learned from an earlier attempt.
        return {**self.item(item, job["photos_session"]), "size": job["size"]}

    @asynccontextmanager
    async def open(self, job: dict, offset: int):
        def explain(e: ApiError) -> Exception:
            if e.status in (400, 403, 404, 410):  # the 60-minute link ran out: fetch a new one next time
                self._cache.pop(job["photos_session"], None)
                return Transient("The Google Photos download link expired. Getting a new one.")
            return e

        items = await self.videos(job["photos_session"])
        async with _open(self.google, items[job["source_id"]]["mediaFile"]["baseUrl"] + "=dv", offset, explain) as stream:
            yield stream


