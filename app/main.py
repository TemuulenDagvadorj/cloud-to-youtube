"""HTTP surface: the control panel, OAuth and the scheduler hook. No video bytes pass through here."""

import asyncio
import logging
import secrets
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db as store
from .google import ApiError, Google, NeedsReconnect, Permanent, Transient
from .security import Security, same
from .worker import Worker
from .youtube import QuotaExhausted, quota_day

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include upload addresses

STATIC = Path(__file__).parent / "static"
SESSION, STATE = "session", "oauth_state"
SESSION_TTL = 30 * 86400
GROUPS = {"active": store.TRANSFERABLE + (store.PROCESSING,), "done": (store.COMPLETED,), "problems": (store.FAILED, store.SKIPPED)}


class Settings(BaseModel):
    paused: bool | None = None
    concurrency: int | None = Field(None, ge=1, le=4)
    daily_limit: int | None = Field(None, ge=1, le=100000)
    folder: dict[Literal["id", "name"], str] | None = None
    watch: bool | None = None
    recursive: bool | None = None
    move_done: bool | None = None
    title: str | None = Field(None, min_length=1, max_length=300)
    description: str | None = Field(None, max_length=5000)
    tags: str | None = Field(None, max_length=450)
    privacy: Literal["private", "unlisted", "public"] | None = None
    category: str | None = Field(None, pattern=r"^\d{1,3}$")
    playlist: str | None = Field(None, max_length=128)
    made_for_kids: bool | None = None
    notify: bool | None = None


class Password(BaseModel):
    password: str = Field(max_length=1000)


class AddDrive(BaseModel):
    files: list[str] = Field(default=[], max_length=500)
    folder: str | None = Field(None, max_length=200)
    recursive: bool = False


def create_app(cfg: config.Config | None = None) -> FastAPI:
    cfg = cfg or config.load()
    sec = Security(cfg.secret_key, cfg.admin_password)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = store.Database(cfg.database_url)
        google = Google(cfg, database, sec)
        app.state.db, app.state.google = database, google
        app.state.worker = worker = Worker(cfg, database, sec, google)
        if cfg.run_mode == "always":
            worker.start()
        yield
        await worker.stop()
        await google.http.aclose()
        database.engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.update({
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        if request.url.path.startswith("/api"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def explain(status: int):
        async def handler(_: Request, e: Exception):
            return JSONResponse({"detail": str(e) or "Couldn’t reach Google. Try again."}, status)
        return handler

    for kind, status in ((Permanent, 400), (ApiError, 502), (Transient, 503), (QuotaExhausted, 503), (httpx.HTTPError, 503)):
        app.add_exception_handler(kind, explain(status))

    @app.exception_handler(NeedsReconnect)
    async def reconnect(_: Request, e: NeedsReconnect):
        return JSONResponse({"detail": "Connect your Google account in Settings first."}, 409)

    def signed_in(request: Request) -> bool:
        return sec.verify(request.cookies.get(SESSION)) == "admin"

    def admin(request: Request) -> None:
        if not signed_in(request):
            raise HTTPException(401, "Sign in first.")
        # Browsers can't add this header cross-site without a CORS preflight, which we never approve.
        if request.method != "GET" and request.headers.get("x-requested-with") != "panel":
            raise HTTPException(403, "Missing request header.")

    def cookie(resp: Response, name: str, value: str, ttl: int) -> None:
        resp.set_cookie(name, value, max_age=ttl, httponly=True, secure=cfg.secure_cookies, samesite="lax")

    # --- sign-in ---------------------------------------------------------------------
    @app.post("/api/login")
    async def login(body: Password):
        if not same(body.password, cfg.admin_password):
            await asyncio.sleep(1)
            raise HTTPException(401, "That password isn’t right.")
        resp = JSONResponse({"ok": True})
        cookie(resp, SESSION, sec.sign("admin", SESSION_TTL), SESSION_TTL)
        return resp

    @app.post("/api/logout", dependencies=[Depends(admin)])
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION)
        return resp

    # --- Google accounts --------------------------------------------------------------
    @app.get("/oauth/start/{kind}")
    async def oauth_start(kind: Literal["source", "youtube"], request: Request):
        if not signed_in(request):
            return RedirectResponse("/")
        state = f"{kind}.{secrets.token_urlsafe(24)}"
        resp = RedirectResponse(request.app.state.google.consent_url(kind, state))
        cookie(resp, STATE, sec.sign(state, 900), 900)
        return resp

    @app.get("/oauth/callback")
    async def oauth_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        expected = sec.verify(request.cookies.get(STATE))
        if not signed_in(request) or not expected or not same(state, expected):
            return RedirectResponse("/?oauth=expired#settings")
        result = "cancelled"
        if code and not error:
            try:
                await request.app.state.google.exchange(expected.split(".")[0], code)
                request.app.state.worker.wake.set()
                result = "connected"
            except Permanent as e:
                await to_thread(request.app.state.db.set, "oauth_error", str(e))
                result = "failed"
        resp = RedirectResponse(f"/?oauth={result}#settings")
        resp.delete_cookie(STATE)
        return resp

    @app.post("/api/disconnect/{kind}", dependencies=[Depends(admin)])
    async def disconnect(kind: Literal["source", "youtube"], request: Request):
        await request.app.state.google.disconnect(kind)
        return {"ok": True}

    # --- dashboard --------------------------------------------------------------------
    @app.get("/api/state", dependencies=[Depends(admin)])
    def state(request: Request, group: Literal["active", "done", "problems"] = "active"):
        d, g, w = request.app.state.db, request.app.state.google, request.app.state.worker
        settings = w.settings()
        used = d.get("uploads", {})
        shown = ("id", "source", "name", "title", "size", "bytes_done", "status", "note", "error", "attempts", "next_at",
                 "video_id", "privacy", "created_at", "finished_at", "final_sent")
        return {
            "accounts": {k: g.account(k) for k in ("source", "youtube")},
            "settings": settings, "pause": d.get("pause"), "scan": d.get("scan"), "oauth_error": d.get("oauth_error"),
            "uploads_today": used.get("n", 0) if used.get("day") == quota_day() else 0,
            "counts": d.counts(), "chunk_bytes": cfg.chunk_bytes, "run_mode": cfg.run_mode,
            "redirect_uri": cfg.redirect_uri,
            "jobs": [{k: j[k] for k in shown} for j in d.list_jobs(GROUPS[group], 200)]}

    @app.put("/api/settings", dependencies=[Depends(admin)])
    def save_settings(body: Settings, request: Request):
        d, w = request.app.state.db, request.app.state.worker
        before = w.settings()
        after = before | body.model_dump(exclude_unset=True, exclude_none=True)
        if after["watch"] and not after["folder"]:
            raise HTTPException(400, "Choose a Drive folder to watch first.")
        d.set("settings", after)
        if after["daily_limit"] != before["daily_limit"] and (d.get("pause") or {}).get("own"):
            d.delete("pause")
        return after

    @app.get("/api/playlists", dependencies=[Depends(admin)])
    async def playlists(request: Request):
        return await request.app.state.worker.yt.playlists()

    # --- adding videos ------------------------------------------------------------------
    @app.get("/api/drive", dependencies=[Depends(admin)])
    async def browse(request: Request, parent: str = "root"):
        page = await request.app.state.worker.drive.browse(parent)
        return {"folders": page["folders"], "videos": [
            {"id": v["id"], "name": v["name"], "size": int(v.get("size") or 0)} for v in page["videos"]]}

    @app.post("/api/drive", dependencies=[Depends(admin)])
    async def add_drive(body: AddDrive, request: Request):
        w = request.app.state.worker
        if body.folder:
            return await w.scan(body.folder, body.recursive)
        items = [w.drive.item(await w.drive.meta(i)) for i in body.files]
        result = await to_thread(request.app.state.db.enqueue, items)
        w.wake.set()
        return result

    @app.post("/api/photos", dependencies=[Depends(admin)])
    async def pick_photos(request: Request):
        session = await request.app.state.worker.photos.create()
        await to_thread(request.app.state.db.add_pick, session["id"], session["expires_at"])
        return {"id": session["id"], "uri": session["uri"]}

    @app.get("/api/photos", dependencies=[Depends(admin)])
    async def pick_status(id: str, request: Request):
        """The open dashboard calls this so picks land at once; the worker finds them anyway."""
        w = request.app.state.worker
        async with w._chores_lock:
            await w.check_picks()
        pick = await to_thread(request.app.state.db.pick, id)
        if not pick:
            raise HTTPException(404, "That pick is gone.")
        return {"status": pick["status"], "found": pick["found"]}

    # --- queue actions --------------------------------------------------------------------
    @app.post("/api/jobs/retry", dependencies=[Depends(admin)])
    def retry_all(request: Request):
        n = request.app.state.db.retry()
        return {"count": n}

    @app.post("/api/jobs/{job_id}/retry", dependencies=[Depends(admin)])
    def retry(job_id: int, request: Request):
        if not request.app.state.db.retry([job_id]):
            raise HTTPException(409, "Only failed or skipped videos can be retried.")
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(admin)])
    def cancel(job_id: int, request: Request):
        if not request.app.state.db.cancel(job_id):
            raise HTTPException(409, "It’s too late to cancel this one. The last part is already with YouTube.")
        return {"ok": True}

    @app.post("/api/resume", dependencies=[Depends(admin)])
    def resume(request: Request):
        """Try again before the quota pause ends."""
        request.app.state.db.delete("pause")
        return {"ok": True}

    # --- machines ---------------------------------------------------------------------------
    @app.post("/tasks/tick")
    async def tick(request: Request):
        if cfg.run_mode != "tick":
            raise HTTPException(404)
        if not same(request.headers.get("authorization", ""), f"Bearer {cfg.tick_token}"):
            raise HTTPException(401)
        if request.app.state.worker.ticking:
            return {"status": "already running"}
        await request.app.state.worker.run_for(cfg.tick_seconds)
        return {"status": "done"}

    @app.get("/health")
    def health(request: Request):
        request.app.state.db.get("settings")
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/", StaticFiles(directory=STATIC))
    return app
