"""Environment configuration. Everything tunable by the operator lives here."""

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None or raw == "" else raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class Config:
    base_url: str
    google_client_id: str
    google_client_secret: str
    admin_password: str
    secret_key: str
    database_url: str
    run_mode: str  # "always": background loop. "tick": work only while /tasks/tick is being called.
    tick_token: str
    tick_seconds: int
    chunk_bytes: int
    drive_move_completed: bool
    max_attempts: int
    # Overridden only by the test suite, which points them at a fake Google.
    accounts_url: str
    oauth_url: str
    apis_url: str
    photos_url: str

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}/oauth/callback"


def load() -> Config:
    chunk_mb = _int("CHUNK_MB", 8)
    cfg = Config(
        base_url=os.getenv("BASE_URL", "http://localhost:8080").rstrip("/"),
        google_client_id=os.getenv("GOOGLE_CLIENT_ID", ""),
        google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", ""),
        admin_password=os.getenv("ADMIN_PASSWORD", ""),
        secret_key=os.getenv("SECRET_KEY", ""),
        database_url=os.getenv("DATABASE_URL") or "sqlite:////data/queue.db",
        run_mode=os.getenv("RUN_MODE", "always").lower(),
        tick_token=os.getenv("TICK_TOKEN", ""),
        tick_seconds=_int("TICK_SECONDS", 1500),
        chunk_bytes=_int("CHUNK_BYTES", chunk_mb * 1024 * 1024),
        drive_move_completed=_bool("DRIVE_MOVE_COMPLETED", False),
        max_attempts=_int("MAX_ATTEMPTS", 8),
        accounts_url=os.getenv("GOOGLE_ACCOUNTS_URL", "https://accounts.google.com"),
        oauth_url=os.getenv("GOOGLE_OAUTH_URL", "https://oauth2.googleapis.com"),
        apis_url=os.getenv("GOOGLE_APIS_URL", "https://www.googleapis.com"),
        photos_url=os.getenv("GOOGLE_PHOTOS_URL", "https://photospicker.googleapis.com"),
    )
    problems = []
    if not cfg.google_client_id or not cfg.google_client_secret:
        problems.append("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are required")
    if len(cfg.admin_password) < 12:
        problems.append("ADMIN_PASSWORD must be at least 12 characters")
    if len(cfg.secret_key) < 32:
        problems.append("SECRET_KEY must be at least 32 characters (try: openssl rand -hex 32)")
    if cfg.run_mode not in {"always", "tick"}:
        problems.append("RUN_MODE must be 'always' or 'tick'")
    if cfg.run_mode == "tick" and len(cfg.tick_token) < 24:
        problems.append("TICK_TOKEN must be at least 24 characters when RUN_MODE=tick")
    if cfg.chunk_bytes <= 0 or cfg.chunk_bytes % (256 * 1024):
        problems.append("The chunk size must be a multiple of 256 KiB")
    if problems:
        raise SystemExit("Configuration error:\n  - " + "\n  - ".join(problems))
    return cfg
