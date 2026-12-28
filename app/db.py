"""Queue persistence. The same code runs on SQLite (VPS, volume) and Postgres (Cloud Run)."""

import json
import time
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

QUEUED, STREAMING, UPLOADING = "queued", "streaming", "uploading"
PROCESSING, COMPLETED, FAILED, SKIPPED = "processing", "completed", "failed", "skipped"
TRANSFERABLE = (QUEUED, STREAMING, UPLOADING)

meta = sa.MetaData()

jobs = sa.Table(
    "jobs", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("source", sa.String(16), nullable=False),  # drive | photos
    sa.Column("source_id", sa.String(512), nullable=False),
    sa.Column("checksum", sa.String(64)),  # Drive md5: catches the same file under another name
    sa.Column("photos_session", sa.String(512)),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("mime", sa.String(128)),
    sa.Column("size", sa.BigInteger),
    sa.Column("source_created", sa.String(64)),
    sa.Column("status", sa.String(16), nullable=False),
    sa.Column("note", sa.Text),
    sa.Column("error", sa.Text),
    sa.Column("attempts", sa.Integer, nullable=False, default=0),
    sa.Column("next_at", sa.Float, nullable=False, default=0.0),
    sa.Column("bytes_done", sa.BigInteger, nullable=False, default=0),
    sa.Column("upload_url", sa.Text),  # encrypted: whoever holds it can write to the upload
    sa.Column("final_sent", sa.Boolean, nullable=False, default=False),
    sa.Column("video_id", sa.String(32)),
    sa.Column("title", sa.Text),
    sa.Column("privacy", sa.String(16)),
    sa.Column("playlist_id", sa.String(128)),
    sa.Column("playlist_done", sa.Boolean, nullable=False, default=False),
    sa.Column("source_done", sa.Boolean, nullable=False, default=False),
    sa.Column("lease_owner", sa.String(64)),
    sa.Column("lease_until", sa.Float, nullable=False, default=0.0),
    sa.Column("created_at", sa.Float, nullable=False),
    sa.Column("uploaded_at", sa.Float),
    sa.Column("finished_at", sa.Float),
    # The hard guarantee behind "never upload the same video twice".
    sa.UniqueConstraint("source", "source_id", name="uq_job_source"),
    sa.Index("ix_jobs_status_next", "status", "next_at"),
    sa.Index("ix_jobs_checksum", "checksum"),
)

kv = sa.Table("kv", meta, sa.Column("key", sa.String(64), primary_key=True), sa.Column("value", sa.Text, nullable=False))

picks = sa.Table(  # Google Photos picker sessions waiting for the user to finish choosing
    "picks", meta,
    sa.Column("id", sa.String(512), primary_key=True),
    sa.Column("status", sa.String(16), nullable=False),  # waiting | done | expired
    sa.Column("found", sa.Integer, nullable=False, default=0),
    sa.Column("expires_at", sa.Float, nullable=False),
    sa.Column("created_at", sa.Float, nullable=False),
)


class LeaseLost(Exception):
    """The job was cancelled or taken over; stop touching it."""


class Database:
    def __init__(self, url: str):
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                url = "postgresql+psycopg://" + url[len(prefix):]
        if url.startswith("sqlite"):
            self.engine = sa.create_engine(url, connect_args={"timeout": 30})

            @sa.event.listens_for(self.engine, "connect")
            def _pragmas(conn, _):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
        else:
            # pre_ping: serverless Postgres drops idle connections.
            # prepare_threshold=None: works behind transaction poolers such as pgbouncer.
            self.engine = sa.create_engine(url, pool_pre_ping=True, pool_size=5, connect_args={"prepare_threshold": None})
        meta.create_all(self.engine)

    # --- key/value -----------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        with self.engine.connect() as c:
            raw = c.execute(sa.select(kv.c.value).where(kv.c.key == key)).scalar()
        return default if raw is None else json.loads(raw)

    def set(self, key: str, value: Any) -> None:
        raw = json.dumps(value)
        for _ in range(2):
            try:
                with self.engine.begin() as c:
                    if not c.execute(kv.update().where(kv.c.key == key).values(value=raw)).rowcount:
                        c.execute(kv.insert().values(key=key, value=raw))
                return
            except IntegrityError:  # lost an insert race: the row exists now, so update it
                continue

    def delete(self, key: str) -> None:
        with self.engine.begin() as c:
            c.execute(kv.delete().where(kv.c.key == key))

    # --- queue ---------------------------------------------------------------------
    def enqueue(self, items: list[dict]) -> dict[str, int]:
        """Add source items. Anything already recorded is left alone, whatever its state."""
        result = {"added": 0, "already": 0, "duplicate": 0}
        for item in items:
            result[self._enqueue_one(item)] += 1
        return result

    def _enqueue_one(self, item: dict) -> str:
        now = time.time()
        with self.engine.connect() as c:
            row = c.execute(sa.select(jobs).where(jobs.c.source == item["source"], jobs.c.source_id == item["source_id"])).first()
            twin = None
            if row is None and item.get("checksum"):
                twin = c.execute(
                    sa.select(jobs.c.name).where(
                        jobs.c.checksum == item["checksum"], jobs.c.status.not_in((FAILED, SKIPPED)))
                ).first()
        if row is not None:
            # Picking a Photos video again renews our access to it.
            if item["source"] == "photos" and row.status in (QUEUED, FAILED) and not row.video_id:
                values = {"photos_session": item["photos_session"]}
                if row.status == FAILED and not row.final_sent:
                    values |= {"status": QUEUED, "error": None, "attempts": 0, "next_at": 0.0}
                with self.engine.begin() as c:
                    done = c.execute(jobs.update().where(jobs.c.id == row.id, jobs.c.status == row.status).values(**values))
                if done.rowcount and row.status == FAILED and not row.final_sent:
                    return "added"
            return "already"
        values = {**item, "created_at": now, "status": QUEUED}
        if twin:
            values |= {"status": SKIPPED, "note": f"Same file as “{twin.name}”, which is already in the queue.", "finished_at": now}
        try:
            with self.engine.begin() as c:
                c.execute(jobs.insert().values(**values))
        except IntegrityError:
            return "already"
        return "duplicate" if twin else "added"

    def claim(self, owner: str, lease: float, resume_only: bool = False) -> dict | None:
        """Atomically take the next due job, including ones whose previous worker died."""
        for _ in range(5):
            now = time.time()
            due = [jobs.c.status.in_(TRANSFERABLE), jobs.c.next_at <= now, jobs.c.lease_until < now]
            if resume_only:
                due.append(jobs.c.upload_url.is_not(None))
            # Photos first: Google's access to picked items expires, Drive's does not.
            order = (jobs.c.upload_url.is_(None), jobs.c.source != "photos", jobs.c.id)
            with self.engine.begin() as c:
                job_id = c.execute(sa.select(jobs.c.id).where(*due).order_by(*order).limit(1)).scalar()
                if job_id is None:
                    return None
                won = c.execute(jobs.update().where(jobs.c.id == job_id, *due).values(
                    lease_owner=owner, lease_until=now + lease, status=STREAMING, error=None)).rowcount
                if won:
                    return dict(c.execute(sa.select(jobs).where(jobs.c.id == job_id)).mappings().one())
        return None

    def update(self, job_id: int, owner: str | None = None, **values) -> None:
        """With an owner, the write only lands while that worker still holds the job."""
        stmt = jobs.update().where(jobs.c.id == job_id)
        if owner is not None:
            stmt = stmt.where(jobs.c.lease_owner == owner)
        with self.engine.begin() as c:
            if not c.execute(stmt.values(**values)).rowcount and owner is not None:
                raise LeaseLost(job_id)

    def job(self, job_id: int) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(sa.select(jobs).where(jobs.c.id == job_id)).mappings().first()
        return dict(row) if row else None

    def due_processing(self, limit: int = 50) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(jobs).where(jobs.c.status == PROCESSING, jobs.c.next_at <= time.time())
                             .order_by(jobs.c.next_at).limit(limit)).mappings().all()
        return [dict(r) for r in rows]

    def list_jobs(self, statuses: tuple[str, ...] | None, limit: int) -> list[dict]:
        active_first = sa.case((jobs.c.status.in_((STREAMING, UPLOADING)), 0), (jobs.c.status == QUEUED, 1),
                               (jobs.c.status == PROCESSING, 2), else_=3)
        # Waiting work reads oldest-first (the order it runs); finished work newest-first.
        stmt = sa.select(jobs).order_by(active_first, jobs.c.finished_at.desc(), jobs.c.id).limit(limit)
        if statuses:
            stmt = stmt.where(jobs.c.status.in_(statuses))
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(stmt).mappings().all()]

    def counts(self) -> dict[str, int]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(jobs.c.status, sa.func.count()).group_by(jobs.c.status)).all()
        return {status: n for status, n in rows}

    def pending_transfers(self) -> int:
        """Transfers that could run now or within the next minute."""
        with self.engine.connect() as c:
            return c.execute(sa.select(sa.func.count()).where(
                jobs.c.status.in_(TRANSFERABLE), jobs.c.next_at <= time.time() + 60)).scalar_one()

    def cancel(self, job_id: int) -> bool:
        with self.engine.begin() as c:
            return bool(c.execute(jobs.update().where(
                jobs.c.id == job_id, jobs.c.status.in_(TRANSFERABLE), jobs.c.final_sent.is_(False)).values(
                status=SKIPPED, note="Cancelled. It won’t be uploaded unless you retry it.", error=None, upload_url=None,
                bytes_done=0, final_sent=False, lease_owner=None, lease_until=0.0, finished_at=time.time())).rowcount)

    def retry(self, job_ids: list[int] | None = None) -> int:
        """Requeue the given jobs, or every failed job that is safe to repeat without asking."""
        stmt = jobs.update()
        if job_ids is None:
            stmt = stmt.where(jobs.c.status == FAILED, jobs.c.video_id.is_(None), jobs.c.final_sent.is_(False))
        else:
            stmt = stmt.where(jobs.c.id.in_(job_ids), jobs.c.status.in_((FAILED, SKIPPED))).values(
                video_id=None, final_sent=False, playlist_done=False, source_done=False, uploaded_at=None,
                upload_url=sa.case((jobs.c.final_sent.is_(True), None), (jobs.c.video_id.is_not(None), None), else_=jobs.c.upload_url))
        with self.engine.begin() as c:
            return c.execute(stmt.values(status=QUEUED, attempts=0, next_at=0.0, error=None, note=None, finished_at=None,
                                         lease_owner=None, lease_until=0.0)).rowcount

    # --- picker sessions -----------------------------------------------------------
    def add_pick(self, pick_id: str, expires_at: float) -> None:
        with self.engine.begin() as c:
            c.execute(picks.insert().values(id=pick_id, status="waiting", found=0, expires_at=expires_at, created_at=time.time()))

    def waiting_picks(self) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(sa.select(picks).where(picks.c.status == "waiting")).mappings().all()]

    def pick(self, pick_id: str) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(sa.select(picks).where(picks.c.id == pick_id)).mappings().first()
        return dict(row) if row else None

    def close_pick(self, pick_id: str, status: str, found: int = 0) -> None:
        with self.engine.begin() as c:
            c.execute(picks.update().where(picks.c.id == pick_id).values(status=status, found=found))
