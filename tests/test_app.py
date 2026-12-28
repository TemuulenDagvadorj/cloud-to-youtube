import asyncio
import os
import socket
import time
from dataclasses import replace
from datetime import datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app import config, db as store
from app.google import Google
from app.main import create_app
from app.security import Security
from app.worker import AMBIGUOUS, Worker, video_body, DEFAULT_SETTINGS
from app.youtube import PACIFIC, next_reset
from tests.fake_google import FakeGoogle

CHUNK = 256 * 1024
DATA = os.urandom(5 * CHUNK + 1234)


@pytest.fixture
def fake():
    g = FakeGoogle()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        g.port = s.getsockname()[1]
    g.run(g.port)
    yield g
    g.server.should_exit = True


@pytest.fixture
def cfg(fake, tmp_path, monkeypatch):
    base = f"http://127.0.0.1:{fake.port}"
    # Set TEST_DATABASE_URL to run the whole suite on Postgres.
    url = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/q.db"
    if not url.startswith("sqlite"):
        d = store.Database(url)
        store.meta.drop_all(d.engine)
        d.engine.dispose()
    for k, v in {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "secret", "ADMIN_PASSWORD": "correct horse battery", "SECRET_KEY": "k" * 32,
                 "DATABASE_URL": url, "CHUNK_BYTES": str(CHUNK), "BASE_URL": "http://testserver", "DRIVE_MOVE_COMPLETED": "true",
                 "GOOGLE_ACCOUNTS_URL": base, "GOOGLE_OAUTH_URL": base, "GOOGLE_APIS_URL": base, "GOOGLE_PHOTOS_URL": base}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("app.worker.backoff", lambda attempt: 0.01)
    return config.load()


def make(cfg, settings=None):
    d, sec = store.Database(cfg.database_url), Security(cfg.secret_key, cfg.admin_password)
    g = Google(cfg, d, sec)
    if settings is not None:
        d.set("settings", settings)
    return Worker(cfg, d, sec, g)


async def connect(w):
    for kind in ("source", "youtube"):
        await w.google.exchange(kind, "code")


async def drain(w, until, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        await w._fill()
        await w.chores()
        if until():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out: {[(j['status'], j['error']) for j in w.db.list_jobs(None, 10)]}")


def run(cfg, scenario, settings=None):
    async def main():
        w = make(cfg, settings)
        await connect(w)
        try:
            return await scenario(w)
        finally:
            await w.stop()
            await w.google.http.aclose()
            w.db.engine.dispose()
    return asyncio.run(main())


def finished(w, n=1):
    return lambda: w.db.counts().get("completed", 0) >= n


async def upload_drive(w, fake, data=DATA, fid="a"):
    fake.add_file(fid, "Beach day.mp4", data)
    w.db.enqueue([w.drive.item(await w.drive.meta(fid))])


# --- transfers ----------------------------------------------------------------------------

@pytest.mark.parametrize("faults", [
    [], ["download_drops"], ["put_503", "put_503"], ["partial"], ["start_500"], ["session_gone"], ["final_reply_lost"],
    ["partial", "download_drops", "put_503", "final_reply_lost"]])
def test_drive_upload_survives_faults_exactly_once(cfg, fake, faults):
    fake.faults = list(faults)

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, finished(w))
        job = w.db.job(1)
        assert job["bytes_done"] == job["size"] == len(DATA) and job["upload_url"] is None
    run(cfg, scenario)
    assert [v["data"] for v in fake.videos.values()] == [DATA]
    assert not fake.faults and fake.max_put <= CHUNK


@pytest.mark.parametrize("size", [1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK])
def test_chunk_boundaries(cfg, fake, size):
    async def scenario(w):
        await upload_drive(w, fake, DATA[:size])
        await drain(w, finished(w))
    run(cfg, scenario)
    assert [v["data"] for v in fake.videos.values()] == [DATA[:size]]


def test_empty_file_fails_without_spending_an_upload(cfg, fake):
    async def scenario(w):
        await upload_drive(w, fake, b"")
        await drain(w, lambda: w.db.job(1)["status"] == "failed")
    run(cfg, scenario)
    assert not fake.uploads


@pytest.mark.parametrize("ignore_range", [False, True])
@pytest.mark.parametrize("faults", [[], ["link_expired"], ["download_drops"], ["put_503"], ["final_reply_lost"]])
def test_photos_upload(cfg, fake, faults, ignore_range):
    fake.photos = {"p": {"name": "clip.mp4", "data": DATA}, "still": {"name": "x.jpg", "data": b"x", "type": "PHOTO"}}
    fake.faults, fake.photos_ignore_range = list(faults), ignore_range

    async def scenario(w):
        s = await w.photos.create()
        assert s["uri"].endswith("/autoclose")
        w.db.add_pick(s["id"], s["expires_at"])
        await drain(w, finished(w))
        assert w.db.pick("pick1")["found"] == 1
    run(cfg, scenario)
    assert [v["data"] for v in fake.videos.values()] == [DATA] and len(fake.uploads) == 1


def test_expired_pick_fails_then_repicking_requeues(cfg, fake):
    fake.photos = {"p": {"name": "clip.mp4", "data": DATA}}

    async def scenario(w):
        item = w.photos.item({"id": "p", "mediaFile": {"filename": "clip.mp4"}}, "old")
        w.db.enqueue([item])
        fake.session_expired = True
        await drain(w, lambda: w.db.job(1)["status"] == "failed")
        assert "again" in w.db.job(1)["error"]
        fake.session_expired = False
        assert w.db.enqueue([{**item, "photos_session": "new"}])["added"] == 1
        await drain(w, finished(w))
    run(cfg, scenario)
    assert len(fake.videos) == 1


def test_lost_final_reply_and_session_never_reuploads_by_itself(cfg, fake):
    fake.faults = ["final_reply_lost_and_gone"]

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, lambda: w.db.job(1)["status"] == "failed")
        assert w.db.job(1)["error"] == AMBIGUOUS
        assert w.db.retry() == 0  # "retry all" leaves it alone
        assert w.db.retry([1]) == 1  # a person can insist
        await drain(w, finished(w))
    run(cfg, scenario)
    assert len(fake.videos) == 2


def test_restart_mid_upload_resumes_instead_of_starting_over(cfg, fake):
    fake.delay = 0.05

    async def first(w):
        await upload_drive(w, fake)
        await drain(w, lambda: w.db.job(1)["bytes_done"] >= 2 * CHUNK)
    run(cfg, first)

    async def second(w):
        job = w.db.job(1)
        assert job["status"] == "queued" and job["bytes_done"] >= 2 * CHUNK
        await drain(w, finished(w))
    run(cfg, second)
    assert len(fake.uploads) == 1 and [v["data"] for v in fake.videos.values()] == [DATA]


def test_persistently_refused_chunks_start_a_new_session(cfg, fake):
    fake.faults = ["refuse"] * 3

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, finished(w))
    run(cfg, scenario)
    assert len(fake.uploads) == 2 and [v["data"] for v in fake.videos.values()] == [DATA]


def test_file_edited_mid_upload_restarts_cleanly(cfg, fake):
    new = os.urandom(len(DATA))

    async def scenario(w):
        await upload_drive(w, fake)
        fake.faults = ["put_503"]
        fake.delay = 0.05
        await drain(w, lambda: w.db.job(1)["bytes_done"] >= CHUNK)
        await w._park()
        fake.add_file("a", "Beach day.mp4", new)
        await drain(w, finished(w))
    run(cfg, scenario)
    assert [v["data"] for v in fake.videos.values()] == [new]


def test_gives_up_after_repeated_failure(cfg, fake):
    fake.faults = ["start_500"] * 50

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, lambda: w.db.job(1)["status"] == "failed")
        assert w.db.job(1)["attempts"] == cfg.max_attempts
    run(cfg, scenario)


def test_cancel_stops_a_running_upload(cfg, fake):
    fake.delay = 0.05

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, lambda: w.db.job(1)["bytes_done"] >= CHUNK)
        assert w.db.cancel(1)
        await drain(w, lambda: not w.active)
        assert w.db.job(1)["status"] == "skipped"
    run(cfg, scenario)
    assert not fake.videos


# --- queue rules ----------------------------------------------------------------------------

def test_quota_pauses_then_resumes_after_reset(cfg, fake):
    fake.faults = ["quota"]

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, lambda: w.db.get("pause"))
        pause, job = w.db.get("pause"), w.db.job(1)
        assert abs(pause["until"] - next_reset()) < 5
        assert job["status"] == "queued" and job["attempts"] == 0
        await w._fill()
        assert not w.active
        w.db.set("pause", {**pause, "until": time.time() - 1})  # midnight passes
        await drain(w, finished(w))
        assert w.db.get("pause") is None
    run(cfg, scenario)


def test_reset_is_midnight_pacific_across_dst():
    for day, expected in ((datetime(2026, 3, 7, 23, tzinfo=PACIFIC), "2026-03-08T00:05:00-08:00"), (datetime(2026, 11, 1, 12, tzinfo=PACIFIC), "2026-11-02T00:05:00-08:00")):
        assert datetime.fromtimestamp(next_reset(day), PACIFIC).isoformat() == expected


def test_own_daily_limit(cfg, fake):
    async def scenario(w):
        for i in range(3):
            await upload_drive(w, fake, DATA[: 100 + i], f"f{i}")
        await drain(w, finished(w, 2))
        await drain(w, lambda: (w.db.get("pause") or {}).get("own"))
        assert w.db.counts()["queued"] == 1
    run(cfg, scenario, {"daily_limit": 2, "concurrency": 2})
    assert len(fake.uploads) == 2


def test_watch_dedupes_moves_and_playlists(cfg, fake):
    fake.add_file("folder", "F", b"", "root", "application/vnd.google-apps.folder")
    fake.add_file("a", "One.mp4", DATA)
    fake.add_file("copy", "One (copy).mp4", DATA)
    fake.add_file("doc", "notes.bin", b"x", mime="application/octet-stream")
    fake.faults = ["playlist_reply_lost"]

    async def scenario(w):
        await drain(w, lambda: w.db.counts().get("processing"))
        w.db.update(1, next_at=0.0)
        await drain(w, lambda: w.db.update(1, next_at=0.0) or w.db.counts().get("completed"))
        assert w.db.counts() == {"completed": 1, "skipped": 1}
        fake.files["a"]["parent"] = "folder"  # even if it comes back
        assert (await w.scan("folder", True))["added"] == 0
    run(cfg, scenario, {"folder": {"id": "folder", "name": "F"}, "watch": True, "recursive": True, "move_done": True, "playlist": "PL1"})
    assert len(fake.videos) == 1 and fake.playlist_items == [("PL1", "video0")]
    assert fake.files["made-folder"]["name"] == "Uploaded to YouTube"


def test_revoked_access_holds_the_queue(cfg, fake):
    async def scenario(w):
        await upload_drive(w, fake)
        fake.revoked, fake.valid_token = True, "rotated"
        await drain(w, lambda: w.google.account("source")["broken"])
        await drain(w, lambda: not w.active)
        assert w.db.job(1)["status"] == "queued" and w.db.job(1)["attempts"] == 0
        fake.revoked = False
        await connect(w)
        await drain(w, finished(w))
    run(cfg, scenario)


def test_private_lock_is_reported(cfg, fake):
    fake.lock_private = True

    async def scenario(w):
        await upload_drive(w, fake)
        await drain(w, finished(w))
        assert "audit" in w.db.job(1)["note"]
    run(cfg, scenario, {"privacy": "public"})


def test_only_one_worker_can_hold_a_job(cfg):
    d = store.Database(cfg.database_url)
    d.enqueue([{"source": "drive", "source_id": "x", "name": "x"}])
    assert d.claim("one", 60) and d.claim("two", 60) is None
    d.update(1, lease_until=0.0)  # worker one died
    assert d.claim("two", 60)["id"] == 1
    with pytest.raises(store.LeaseLost):
        d.update(1, "one", bytes_done=5)
    d.engine.dispose()


def test_metadata_limits():
    job = {"name": "a<b> {date}.mp4", "source_created": "2026-07-14T09:00:00Z"}
    body = video_body(DEFAULT_SETTINGS | {"title": "{name} " + "x" * 200, "description": "é" * 5000, "tags": "a, ,b"}, job)
    assert body["snippet"]["title"].startswith("a‹b› {date} x") and len(body["snippet"]["title"]) == 100
    assert len(body["snippet"]["description"].encode()) <= 5000 and body["snippet"]["tags"] == ["a", "b"]


# --- web ---------------------------------------------------------------------------------------

PANEL = {"X-Requested-With": "panel"}


def test_panel_requires_sign_in_and_header(cfg):
    with TestClient(create_app(cfg)) as c:
        assert c.get("/health").json() == {"ok": True}
        for path in ("/api/state", "/api/drive", "/api/playlists"):
            assert c.get(path).status_code == 401
        assert c.get("/oauth/start/source", follow_redirects=False).headers["location"] == "/"
        assert c.post("/tasks/tick").status_code == 404
        assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
        assert c.post("/api/login", json={"password": cfg.admin_password}).status_code == 200
        assert c.post("/api/resume").status_code == 403  # cross-site form post
        assert c.post("/api/resume", headers=PANEL).status_code == 200
        c.cookies.set("session", "admin|9999999999|bad")
        assert c.get("/api/state").status_code == 401


def test_oauth_and_tick_mode_end_to_end(cfg, fake):
    fake.add_file("a", "Beach day.mp4", DATA)
    cfg = replace(cfg, run_mode="tick", tick_token="t" * 24, tick_seconds=20)
    with TestClient(create_app(cfg)) as c:
        c.post("/api/login", json={"password": cfg.admin_password})
        assert c.get("/oauth/callback?state=forged&code=x", follow_redirects=False).headers["location"] == "/?oauth=expired#settings"
        for kind in ("source", "youtube"):
            to_google = c.get(f"/oauth/start/{kind}", follow_redirects=False).headers["location"]
            assert "access_type=offline" in to_google
            state = to_google.split("state=")[1].split("&")[0]
            back = c.get(f"/oauth/callback?state={state}&code=abc", follow_redirects=False)
            assert back.headers["location"] == "/?oauth=connected#settings"
        assert c.put("/api/settings", json={"watch": True}, headers=PANEL).status_code == 400
        assert c.put("/api/settings", json={"folder": {"id": "folder", "name": "F"}, "watch": True, "title": "{name} {date}"}, headers=PANEL).status_code == 200
        assert c.post("/tasks/tick").status_code == 401
        auth = {"Authorization": "Bearer " + "t" * 24}
        assert c.post("/tasks/tick", headers=auth).json() == {"status": "done"}
        c.post("/tasks/tick", headers=auth)
        s = c.get("/api/state?group=done")
        assert s.json()["jobs"][0]["title"] == "Beach day 2026-07-14"
        assert "refresh" not in s.text and "session/" not in s.text  # no secrets reach the browser
        token = sa.select(store.kv.c.value).where(store.kv.c.key == "account:youtube")
        with c.app.state.db.engine.connect() as conn:
            assert '"refresh"' not in conn.execute(token).scalar_one()
    assert [v["data"] for v in fake.videos.values()] == [DATA]
