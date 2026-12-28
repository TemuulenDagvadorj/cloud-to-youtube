"""A stand-in for Google's sign-in, Drive, Photos picker and YouTube upload servers, with faults on demand.

Run it by hand to try the dashboard without a Google account:  python -m tests.fake_google
"""

import asyncio
import hashlib
import re
import threading
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse


def error(status, reason, message="nope"):
    return JSONResponse({"error": {"code": status, "message": message, "errors": [{"reason": reason}]}}, status)


class FakeGoogle:
    def __init__(self):
        self.files = {}  # drive id -> {name, data, parent, mime}
        self.photos = {}  # item id -> {name, data}
        self.picked = True
        self.session_expired = False
        self.photos_ignore_range = False
        self.uploads = {}  # session id -> {data, total, video, body}
        self.videos = {}  # video id -> {data, body, status, privacy}
        self.playlist_items = []
        self.faults = []  # one-shot fault names, consumed in order by the matching handler
        self.quota_left = 10**6
        self.lock_private = False
        self.revoked = False
        self.valid_token = "access-0"
        self.refreshes = 0
        self.delay = 0.0
        self.max_put = 0
        self.app = self._build()

    def add_file(self, fid, name, data, parent="folder", mime="video/mp4"):
        self.files[fid] = {"name": name, "data": data, "parent": parent, "mime": mime}

    def fault(self, name):
        if name in self.faults:
            self.faults.remove(name)
            return True
        return False

    def _file(self, fid):
        f = self.files[fid]
        out = {"id": fid, "name": f["name"], "mimeType": f["mime"], "parents": [f["parent"]], "createdTime": "2026-07-14T09:00:00Z"}
        if "folder" not in f["mime"]:
            out |= {"size": str(len(f["data"])), "md5Checksum": hashlib.md5(f["data"]).hexdigest(), "capabilities": {"canDownload": True}}
        return out

    def _serve(self, data, request, ignore_range=False):
        start = 0
        m = re.match(r"bytes=(\d+)-", request.headers.get("range", ""))
        if m and not ignore_range:
            start = int(m[1])
            if start >= len(data):
                return error(416, "requestedRangeNotSatisfiable")
        cut = self.fault("download_drops")

        async def body():
            sent = 0
            for i in range(start, len(data), 65536):
                if cut and sent >= (len(data) - start) // 2:
                    raise RuntimeError("simulated dropped download")
                yield data[i:i + 65536]
                sent += 65536
        headers = {"Content-Length": str(len(data) - start)}
        if m and not ignore_range:
            headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        return StreamingResponse(body(), 206 if m and not ignore_range else 200, headers)

    def _build(self):
        app = FastAPI()

        @app.middleware("http")
        async def auth(request: Request, call_next):
            if not request.url.path.startswith(("/token", "/revoke", "/o/", "/picker")):
                if request.headers.get("authorization") != f"Bearer {self.valid_token}":
                    return error(401, "authError")
            return await call_next(request)

        # --- sign-in
        @app.get("/o/oauth2/v2/auth")
        async def consent(redirect_uri: str, state: str):
            return RedirectResponse(f"{redirect_uri}?code=abc&state={state}")

        @app.post("/token")
        async def token(request: Request):
            form = dict(p.split("=", 1) for p in (await request.body()).decode().split("&"))
            if form["grant_type"] == "refresh_token":
                if self.revoked:
                    return JSONResponse({"error": "invalid_grant"}, 400)
                self.refreshes += 1
                self.valid_token = f"access-{self.refreshes}"
                return {"access_token": self.valid_token, "expires_in": 3600}
            return {"access_token": self.valid_token, "expires_in": 3600, "refresh_token": "refresh", "scope": " ".join([
                "https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/youtube",
                "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"])}

        # --- drive
        @app.get("/drive/v3/about")
        async def about():
            return {"user": {"emailAddress": "me@example.com"}}

        @app.get("/drive/v3/files")
        async def files(q: str):
            m = re.search(r"'([^']+)' in parents", q)
            parent = m[1] if m else None
            only_folders = "name = " in q
            return {"files": [self._file(i) for i, f in self.files.items()
                              if f["parent"] == parent and (not only_folders or f["name"] == "Uploaded to YouTube")]}

        @app.post("/drive/v3/files")
        async def mkdir(request: Request):
            b = await request.json()
            self.add_file("made-folder", b["name"], b"", b["parents"][0], b["mimeType"])
            return {"id": "made-folder"}

        @app.get("/drive/v3/files/{fid}")
        async def file(fid: str, request: Request, alt: str = ""):
            if fid not in self.files:
                return error(404, "notFound")
            return self._serve(self.files[fid]["data"], request) if alt == "media" else self._file(fid)

        @app.patch("/drive/v3/files/{fid}")
        async def move(fid: str, addParents: str):
            self.files[fid]["parent"] = addParents
            return {"id": fid}

        # --- photos picker
        @app.post("/v1/sessions")
        async def new_session(request: Request):
            return {"id": "pick1", "pickerUri": f"{request.base_url}picker", "expireTime": "2099-01-01T00:00:00Z"}

        @app.get("/picker/autoclose")
        async def picker():
            return Response("Fake picker. Your choice is made; close this tab.")

        @app.get("/v1/sessions/{sid}")
        async def get_session(sid: str):
            return {"id": sid, "mediaItemsSet": self.picked}

        @app.get("/v1/mediaItems")
        async def items(request: Request, pageToken: str = ""):
            if self.session_expired:
                return error(400, "FAILED_PRECONDITION")
            ids = list(self.photos)
            at = int(pageToken or 0)  # one item per page, to exercise paging
            out = {"mediaItems": [{"id": i, "type": self.photos[i].get("type", "VIDEO"), "createTime": "2026-07-01T00:00:00Z", "mediaFile": {
                "filename": self.photos[i]["name"], "mimeType": "video/mp4", "baseUrl": f"{request.base_url}photo/{i}",
                "mediaFileMetadata": {"videoMetadata": {"processingStatus": "READY"}}}} for i in ids[at:at + 1]]}
            return out | ({"nextPageToken": str(at + 1)} if at + 1 < len(ids) else {})

        @app.get("/photo/{pid}")
        async def photo(pid: str, request: Request):
            if self.fault("link_expired"):
                return Response(status_code=403)
            return self._serve(self.photos[pid.removesuffix("=dv")]["data"], request, self.photos_ignore_range)

        # --- youtube
        @app.get("/youtube/v3/channels")
        async def channels():
            return {"items": [{"snippet": {"title": "My Channel"}}]}

        @app.get("/youtube/v3/playlists")
        async def playlists():
            return {"items": [{"id": "PL1", "snippet": {"title": "Holidays"}}]}

        @app.get("/youtube/v3/playlistItems")
        async def playlist_items(playlistId: str, videoId: str):
            return {"items": [i for i in self.playlist_items if i == (playlistId, videoId)]}

        @app.post("/youtube/v3/playlistItems")
        async def add_item(request: Request):
            s = (await request.json())["snippet"]
            self.playlist_items.append((s["playlistId"], s["resourceId"]["videoId"]))
            return JSONResponse({}, 500) if self.fault("playlist_reply_lost") else {}

        @app.get("/youtube/v3/videos")
        async def videos(id: str):
            return {"items": [{"id": i, "status": {"uploadStatus": self.videos[i]["status"], "privacyStatus": self.videos[i]["privacy"]}}
                              for i in id.split(",") if i in self.videos]}

        @app.post("/upload/youtube/v3/videos")
        async def start(request: Request):
            if self.fault("quota") or self.quota_left <= 0:
                return error(403, "quotaExceeded", "The request cannot be completed because you have exceeded your quota.")
            if self.fault("start_500"):
                return error(500, "backendError")
            self.quota_left -= 1
            sid = f"s{len(self.uploads)}"
            self.uploads[sid] = {"data": bytearray(), "video": None, "body": await request.json(), "gone": False}
            return Response(headers={"Location": f"{request.base_url}session/{sid}"})

        @app.put("/session/{sid}")
        async def put(sid: str, request: Request):
            up, body = self.uploads[sid], await request.body()
            self.max_put = max(self.max_put, len(body))
            if self.delay and body:
                await asyncio.sleep(self.delay)
            span, total = re.match(r"bytes (\*|\d+-\d+)/(\*|\d+)", request.headers["content-range"]).groups()
            if body and self.fault("session_gone"):
                up["gone"] = True
            if up["gone"]:
                return error(404, "notFound")
            if body and self.fault("refuse"):
                return error(400, "badContent")
            if body and self.fault("put_503"):
                return error(503, "backendError")
            if up["video"]:
                return JSONResponse(up["video"])
            if span != "*":
                first = int(span.split("-")[0])
                if first != len(up["data"]):
                    return error(400, "badRange")
                keep = 256 * 1024 if self.fault("partial") else len(body)
                up["data"] += body[:keep]
            if total != "*" and len(up["data"]) == int(total):
                vid = f"video{len(self.videos)}"
                want = up["body"]["status"]["privacyStatus"]
                privacy = "private" if self.lock_private else want
                self.videos[vid] = {"data": bytes(up["data"]), "body": up["body"], "status": "processed", "privacy": privacy}
                up["video"] = {"id": vid, "status": {"privacyStatus": privacy}}
                if self.fault("final_reply_lost"):
                    return error(503, "backendError")
                if self.fault("final_reply_lost_and_gone"):
                    up["gone"] = True
                    return error(503, "backendError")
                return JSONResponse(up["video"], 201)
            return Response(status_code=308, headers={"Range": f"bytes=0-{len(up['data']) - 1}"} if up["data"] else {})

        return app

    def run(self, port):
        self.server = uvicorn.Server(uvicorn.Config(self.app, port=port, log_level="critical"))
        thread = threading.Thread(target=self.server.run, daemon=True)
        thread.start()
        while not self.server.started:
            time.sleep(0.01)
        return thread


if __name__ == "__main__":
    import os

    fake = FakeGoogle()
    fake.delay = float(os.getenv("FAKE_DELAY", "0.5"))
    fake.add_file("folder", "Summer trip", b"", "root", "application/vnd.google-apps.folder")
    for n, (name, mb) in enumerate([("Harbour at dawn.mp4", 30), ("Ferry crossing.mov", 18), ("Market walk.mp4", 9), ("Night train.mp4", 14)]):
        fake.add_file(f"f{n}", name, os.urandom(mb * 1024 * 1024))
    fake.photos["p1"] = {"name": "PXL_20260701.mp4", "data": os.urandom(12 * 1024 * 1024)}
    print("Fake Google on http://localhost:9099")
    fake.run(9099).join()
