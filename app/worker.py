"""The queue worker: claims jobs, relays bytes source -> YouTube, retries, waits out quotas."""

import asyncio
import logging
import random
import re
import time
import uuid
from asyncio import to_thread

import httpx

from .config import Config
from .db import COMPLETED, FAILED, PROCESSING, QUEUED, UPLOADING, Database, LeaseLost
from .google import ApiError, Google, NeedsReconnect, Permanent, Transient
from .security import Security
from .sources import Drive, Photos
from .youtube import ChunkRefused, Progress, QuotaExhausted, SessionGone, YouTube, next_reset, quota_day

log = logging.getLogger("worker")

LEASE_SECONDS = 90
GIVE_UP_PROCESSING = 48 * 3600

DEFAULT_SETTINGS = {
    "paused": False, "concurrency": 1, "daily_limit": 100,
    "folder": None,  # {"id", "name"} of the watched Drive folder
    "watch": False, "recursive": False, "move_done": False, "scan_seconds": 120,
    "title": "{name}", "description": "", "tags": "", "privacy": "private", "category": "22",
    "playlist": "", "made_for_kids": False, "notify": False,
}

AMBIGUOUS = ("The connection dropped at the very last step, so this video may already be on your channel. "
             "Check YouTube Studio, and retry only if it’s missing.")
LOCKED = ("YouTube made this video private instead of {wanted}. That usually means your Google Cloud project "
          "hasn’t passed YouTube’s API audit yet.")


def render(template: str, job: dict) -> str:
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", job["name"])
    date = (job.get("source_created") or "")[:10]
    values = {"{name}": stem, "{filename}": job["name"], "{date}": date, "{year}": date[:4]}
    return re.sub(r"\{(?:name|filename|date|year)\}", lambda m: values[m[0]], template)


def video_body(settings: dict, job: dict) -> dict:
    """The videos.insert resource, kept inside YouTube's limits."""
    def clean(text: str) -> str:
        return text.replace("<", "‹").replace(">", "›")  # YouTube rejects angle brackets

    title = " ".join(clean(render(settings["title"], job)).split())[:100].strip() or "Untitled video"
    description = clean(render(settings["description"], job)).encode()[:5000].decode(errors="ignore")
    return {
        "snippet": {"title": title, "description": description, "categoryId": settings["category"],
                    "tags": [t.strip() for t in settings["tags"].split(",") if t.strip()]},
        "status": {"privacyStatus": settings["privacy"], "selfDeclaredMadeForKids": settings["made_for_kids"]},
    }


def backoff(attempt: int) -> float:
    """2s, 4s, 8s ... capped at an hour, with jitter so parallel jobs spread out."""
    return min(3600, 2 ** attempt) * random.uniform(0.75, 1.25)


class Worker:
    def __init__(self, cfg: Config, db: Database, sec: Security, google: Google):
        self.cfg, self.db, self.sec = cfg, db, sec
        self.google, self.yt = google, YouTube(google)
        self.drive, self.photos = Drive(google), Photos(google)
        self.owner = uuid.uuid4().hex
        self.active: dict[int, asyncio.Task] = {}
        self.wake = asyncio.Event()
        self._chores: asyncio.Task | None = None
        self._chores_lock, self._count_lock = asyncio.Lock(), asyncio.Lock()
        self._next_scan = 0.0
        self._loop_task: asyncio.Task | None = None
        self.ticking = False

    def settings(self) -> dict:
        saved = self.db.get("settings", {})
        return DEFAULT_SETTINGS | {k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}

    # --- running -------------------------------------------------------------------
    def start(self) -> None:
        self._loop_task = asyncio.create_task(self._forever())

    async def _forever(self) -> None:
        while True:
            try:
                self._start_chores()
                await self._fill()
            except Exception:
                log.exception("Worker loop error; continuing")
            try:
                await asyncio.wait_for(self.wake.wait(), 2)
            except TimeoutError:
                pass
            self.wake.clear()

    async def run_for(self, seconds: float) -> None:
        """Tick mode: work until the queue is idle or time runs out, then park unfinished uploads."""
        if self.ticking:
            return
        self.ticking = True
        deadline = time.monotonic() + seconds
        try:
            self._next_scan = 0.0
            await self.chores()
            while time.monotonic() < deadline:
                blocked = not await self._fill()
                if not self.active and (blocked or not await to_thread(self.db.pending_transfers)):
                    break
                self._start_chores()
                await asyncio.sleep(1)
        finally:
            await self._park()
            self.ticking = False

    async def stop(self) -> None:
        for task in (self._loop_task, self._chores):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await self._park()

    async def _park(self) -> None:
        tasks = list(self.active.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _fill(self) -> bool:
        """Start jobs up to the concurrency limit. False when something is stopping new work entirely."""
        settings = await to_thread(self.settings)
        if settings["paused"]:
            return False
        for kind in ("source", "youtube"):
            if not (await to_thread(self.google.account, kind))["connected"]:
                return False
        pause = await to_thread(self.db.get, "pause")
        if pause and pause["until"] <= time.time():
            await to_thread(self.db.delete, "pause")
            pause = None
        if not pause and (await self.uploads_today()) >= settings["daily_limit"]:
            pause = {"reason": f"Today’s limit of {settings['daily_limit']} uploads is reached.", "until": next_reset(), "own": True}
            await to_thread(self.db.set, "pause", pause)
        claimed = False
        while len(self.active) < settings["concurrency"]:
            # Uploads YouTube already accepted can finish even when no new ones may start.
            job = await to_thread(self.db.claim, self.owner, LEASE_SECONDS, bool(pause))
            if not job:
                break
            claimed = True
            task = asyncio.create_task(self._run(job))
            self.active[job["id"]] = task
            task.add_done_callback(lambda _, i=job["id"]: (self.active.pop(i, None), self.wake.set()))
        return claimed or not pause

    async def uploads_today(self) -> int:
        used = await to_thread(self.db.get, "uploads", {})
        return used.get("n", 0) if used.get("day") == quota_day() else 0

    async def _count_upload(self, limit: int) -> None:
        async with self._count_lock:
            n = await self.uploads_today()
            if n >= limit:
                raise QuotaExhausted(f"Today’s limit of {limit} uploads is reached.", next_reset())
            await to_thread(self.db.set, "uploads", {"day": quota_day(), "n": n + 1})

    # --- one job -------------------------------------------------------------------
    async def _run(self, job: dict) -> None:
        transfer, beat = asyncio.create_task(self._transfer(job)), asyncio.create_task(self._heartbeat(job["id"]))
        try:
            await asyncio.wait({transfer, beat}, return_when=asyncio.FIRST_COMPLETED)
            if transfer.done():
                await self._settle(job, transfer.exception())
        except asyncio.CancelledError:  # shutting down: hand the job back so it resumes at once
            transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
            await self._release(job)
            raise
        except LeaseLost:
            pass
        except Exception:
            log.exception("Couldn't record the result of job %s; its lease will expire and it will resume", job["id"])
        finally:
            for t in (transfer, beat):
                t.cancel()
            await asyncio.gather(transfer, beat, return_exceptions=True)

    async def _heartbeat(self, job_id: int) -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 4)
            try:
                await to_thread(self.db.update, job_id, self.owner, lease_until=time.time() + LEASE_SECONDS)
            except LeaseLost:
                return  # cancelled by the user, or taken over
            except Exception:
                log.warning("Heartbeat for job %s failed; trying again", job_id)

    async def _release(self, job: dict, **values) -> None:
        try:
            await to_thread(self.db.update, job["id"], self.owner, **({"status": QUEUED, "lease_owner": None, "lease_until": 0.0} | values))
        except LeaseLost:
            pass

    async def _settle(self, job: dict, error: BaseException | None) -> None:
        if error is None or isinstance(error, LeaseLost):
            return
        if isinstance(error, QuotaExhausted):
            await to_thread(self.db.set, "pause", {"reason": str(error), "until": error.until})
            await self._release(job)
        elif isinstance(error, NeedsReconnect):
            await self._release(job)
        elif isinstance(error, Permanent) or (isinstance(error, ApiError) and not error.transient):
            log.warning("Job %s failed: %s", job["id"], error)
            await self._release(job, status=FAILED, error=str(error), finished_at=time.time())
        else:
            if not isinstance(error, (Transient, ApiError, httpx.HTTPError)):
                log.error("Unexpected error in job %s", job["id"], exc_info=error)
            row = await to_thread(self.db.job, job["id"])
            attempts = row["attempts"] + 1
            message = str(error) or "The connection dropped"
            if attempts >= self.cfg.max_attempts:
                await self._release(job, status=FAILED, attempts=attempts, finished_at=time.time(),
                                    error=f"Gave up after {attempts} tries in a row. Last problem: {message}")
            else:
                delay = getattr(error, "delay", None) or getattr(error, "retry_after", None) or backoff(attempts)
                log.info("Job %s: %s; retrying in %.0fs", job["id"], message, delay)
                await self._release(job, attempts=attempts, next_at=time.time() + delay, error=message)

    async def _save(self, job: dict, **values) -> None:
        await to_thread(self.db.update, job["id"], self.owner, **values)
        job.update(values)

    async def _transfer(self, job: dict) -> None:
        try:
            await self._transfer_inner(job)
        except ChunkRefused:
            if job["attempts"] >= 2 and not job["final_sent"]:  # re-asking hasn't helped, so this session is no use
                await self._save(job, upload_url=None, bytes_done=0)
            raise
        except SessionGone as e:
            if job["final_sent"]:
                # Never guess here: guessing wrong uploads the video twice.
                await self._save(job, upload_url=None)
                raise Permanent(AMBIGUOUS) from e
            await self._save(job, upload_url=None, bytes_done=0)
            raise Transient("YouTube dropped the upload session. Starting this video again.") from e

    async def _transfer_inner(self, job: dict) -> None:
        source = self.drive if job["source"] == "drive" else self.photos
        url, offset = self.sec.decrypt(job["upload_url"]), 0
        if url:
            # Resuming. YouTube's own count is the truth, not ours.
            state = await self.yt.query(url, job["size"])
            if state.video:
                return await self._uploaded(job, state.video)
            offset = state.offset
            await self._save(job, final_sent=False, bytes_done=offset)
        elif job["final_sent"]:
            raise Permanent(AMBIGUOUS)

        facts = await source.prepare(job)
        if url and (facts.get("checksum") != job["checksum"] or facts["size"] != job["size"]):
            url, offset = None, 0  # the file was edited since we started, so the halves wouldn't match
        await self._save(job, **{k: facts.get(k) for k in ("name", "mime", "size", "checksum", "source_created")},
                         **({} if url else {"upload_url": None, "bytes_done": 0}))
        if job["size"] == 0:
            raise Permanent("This file is empty.")
        if url and job["size"] and offset >= job["size"]:
            return await self._confirm(job, url, job["size"])

        try:
            async with source.open(job, offset) as stream:
                if stream.size is not None and stream.size != job["size"]:
                    if url:  # a re-encoded Photos download can differ between fetches
                        await self._save(job, upload_url=None, bytes_done=0, size=stream.size)
                        raise Transient("The source file changed. Starting this video again.")
                    await self._save(job, size=stream.size)
                if not url:
                    url = await self._begin(job)
                await self._relay(job, url, offset, stream.pieces)
        except ApiError as e:
            if e.status == 416 and url and offset:  # nothing left to read
                return await self._confirm(job, url, offset)
            raise

    async def _begin(self, job: dict) -> str:
        settings = await to_thread(self.settings)
        body = video_body(settings, job)
        await self._count_upload(settings["daily_limit"])
        url = await self.yt.start(body, job["size"], job["mime"] or "video/*", settings["notify"])
        await self._save(job, upload_url=self.sec.encrypt(url), title=body["snippet"]["title"], bytes_done=0, final_sent=False,
                         privacy=settings["privacy"], playlist_id=settings["playlist"] or None)
        return url

    async def _relay(self, job: dict, url: str, offset: int, pieces) -> None:
        """Hold at most about one chunk in memory, whatever the size of the video."""
        chunk, buf = self.cfg.chunk_bytes, bytearray()

        async def push(total: int | None, count: int) -> Progress:
            nonlocal offset
            result = await self.yt.put(url, bytes(memoryview(buf)[:count]), offset, total)
            if not result.video:
                kept = result.offset - offset  # YouTube may keep only part of a chunk
                if not 0 < kept <= count:
                    raise Transient("YouTube didn’t accept the last chunk")
                del buf[:kept]
                offset = result.offset
                await self._save(job, bytes_done=offset, status=UPLOADING, attempts=0)
            return result

        async for piece in pieces:
            buf += piece
            while len(buf) > chunk:  # strictly more, so the last bytes are always sent as the final chunk
                result = await push(job["size"], chunk)
                if result.video:
                    return await self._uploaded(job, result.video)

        total = offset + len(buf)
        if job["size"] and total != job["size"]:
            raise Transient("The download ended early")
        if not total:
            raise Permanent("This file is empty.")
        # Recorded before sending: if the reply is lost we must ask YouTube, not upload again.
        await self._save(job, final_sent=True, status=UPLOADING, size=total)
        while buf:
            result = await push(total, len(buf))
            if result.video:
                return await self._uploaded(job, result.video)
        await self._confirm(job, url, total)

    async def _confirm(self, job: dict, url: str, total: int) -> None:
        state = await self.yt.query(url, total)
        if not state.video:
            raise Transient("YouTube hasn’t confirmed the upload yet")
        await self._uploaded(job, state.video)

    async def _uploaded(self, job: dict, video: dict) -> None:
        log.info("Job %s uploaded as %s", job["id"], video["id"])
        await self._save(job, status=PROCESSING, video_id=video["id"], upload_url=None, bytes_done=job["size"] or job["bytes_done"],
                         uploaded_at=time.time(), attempts=0, next_at=0.0, error=None, lease_owner=None, lease_until=0.0)

    # --- chores: picks, folder scans, following videos through processing ----------------
    def _start_chores(self) -> None:
        if not self._chores or self._chores.done():
            self._chores = asyncio.create_task(self.chores())

    async def chores(self) -> None:
        async with self._chores_lock:
            for chore in (self.check_picks, self._scan_if_due, self._follow_up):
                try:
                    await chore()
                except NeedsReconnect:
                    pass  # the dashboard shows this from the account state
                except (Transient, ApiError, Permanent, QuotaExhausted, httpx.HTTPError) as e:
                    log.warning("%s: %s", chore.__name__, e)
                except Exception:
                    log.exception("%s failed", chore.__name__)

    async def check_picks(self) -> None:
        for pick in await to_thread(self.db.waiting_picks):
            if pick["expires_at"] < time.time():
                await to_thread(self.db.close_pick, pick["id"], "expired")
                continue
            try:
                if not await self.photos.is_ready(pick["id"]):
                    continue
                videos = await self.photos.videos(pick["id"], fresh=True)
            except ApiError as e:
                if e.transient:
                    raise
                await to_thread(self.db.close_pick, pick["id"], "expired")
                continue
            result = await to_thread(self.db.enqueue, [self.photos.item(v, pick["id"]) for v in videos.values()])
            await to_thread(self.db.close_pick, pick["id"], "done", result["added"])
            self.wake.set()

    async def _scan_if_due(self) -> None:
        settings = await to_thread(self.settings)
        if settings["watch"] and settings["folder"] and time.time() >= self._next_scan:
            self._next_scan = time.time() + settings["scan_seconds"]
            await self.scan(settings["folder"]["id"], settings["recursive"])

    async def scan(self, folder: str, recursive: bool) -> dict[str, int]:
        try:
            files = await self.drive.walk(folder, recursive)
        except (ApiError, Transient, httpx.HTTPError) as e:
            await to_thread(self.db.set, "scan", {"at": time.time(), "error": str(e) or "The connection dropped"})
            raise
        result = await to_thread(self.db.enqueue, [self.drive.item(f) for f in files])
        await to_thread(self.db.set, "scan", {"at": time.time(), "error": None})
        if result["added"]:
            self.wake.set()
        return result

    async def _follow_up(self) -> None:
        due = await to_thread(self.db.due_processing)
        if not due:
            return
        try:
            seen = await self.yt.videos([j["video_id"] for j in due])
            move = (await to_thread(self.settings))["move_done"] and (await to_thread(self.google.account, "source"))["move"]
            for job in due:
                await self._finish(job, seen.get(job["video_id"]), move)
        except QuotaExhausted as e:
            for job in due:
                await to_thread(self.db.update, job["id"], next_at=e.until)
        except Exception:
            for job in due:
                await to_thread(self.db.update, job["id"], next_at=time.time() + 60)
            raise

    async def _finish(self, job: dict, video: dict | None, move: bool) -> None:
        """Playlist, source tidy-up, then wait for YouTube to finish processing."""
        async def side_step(flag: str, action, problem: str) -> None:
            try:
                await action
            except (Permanent, NeedsReconnect) as e:
                values["note"] = f"{problem}: {e}"
            except ApiError as e:
                if e.transient:
                    raise
                values["note"] = f"{problem}: {e.message}"
            await to_thread(self.db.update, job["id"], **{flag: True})

        values: dict = {}
        if job["playlist_id"] and not job["playlist_done"]:
            await side_step("playlist_done", self.yt.add_to_playlist(job["playlist_id"], job["video_id"]), "Couldn’t add it to the playlist")
        if move and job["source"] == "drive" and not job["source_done"]:
            await side_step("source_done", self.drive.move_done(job["source_id"]), "Uploaded, but the Drive file couldn’t be moved")

        status = (video or {}).get("status", {})
        state, age = status.get("uploadStatus"), time.time() - job["uploaded_at"]
        if job["privacy"] and status.get("privacyStatus") == "private" and job["privacy"] != "private":
            values["note"] = LOCKED.format(wanted=job["privacy"])
        if state in ("failed", "rejected", "deleted"):
            why = status.get("failureReason") or status.get("rejectionReason") or state
            values |= {"status": FAILED, "error": f"YouTube couldn’t use this video ({why}).", "finished_at": time.time()}
        elif state == "processed":
            values |= {"status": COMPLETED, "finished_at": time.time()}
        elif video is None and age > 3600:
            values |= {"status": FAILED, "error": "The video is no longer on YouTube.", "finished_at": time.time()}
        elif age > GIVE_UP_PROCESSING:
            values |= {"status": COMPLETED, "finished_at": time.time(), "note": "Uploaded. YouTube was still processing it after two days."}
        else:
            values |= {"attempts": job["attempts"] + 1, "next_at": time.time() + min(900, 15 * 1.5 ** job["attempts"])}
        await to_thread(self.db.update, job["id"], **values)
