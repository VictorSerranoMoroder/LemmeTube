"""Environment-based application configuration."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

DEFAULT_DOWNLOAD_DIR = "downloads"
DEFAULT_DATABASE_FILENAME = ".lemmetube.db"  # inside DOWNLOAD_DIR unless DATABASE_URL is set
DEFAULT_MAX_CONCURRENT_DOWNLOADS = 2
DEFAULT_MAX_QUEUED_DOWNLOADS = 20
DEFAULT_MAX_DOWNLOAD_SIZE = 4 * 1024**3  # 4 GiB
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FORMAT = "text"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
MAX_CONCURRENT_DOWNLOADS_LIMIT = 16
DEFAULT_SESSION_TTL_HOURS = 24 * 30

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(i?b?)\s*$", re.IGNORECASE)
_SIZE_MULTIPLIERS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_size(value: str) -> int:
    """Parse a human-readable size ("500M", "2G", "1048576") into bytes.

    A value of ``0`` disables the limit.
    """
    match = _SIZE_RE.match(value)
    if not match:
        raise ValueError(f"Invalid size value: {value!r}")
    number, unit, _ = match.groups()
    return int(float(number) * _SIZE_MULTIPLIERS[unit.lower()])


def parse_bool(name: str, value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ValueError(f"{name} must be a boolean (true/false), got {value!r}")


def parse_int(name: str, value: str | None, default: int, *, minimum: int, maximum: int | None = None) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {value!r}") from exc
    if number < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return number


def parse_database_url(url: str, base_dir: Path | None = None) -> Path:
    """Return the SQLite file path of a ``sqlite:///`` URL.

    ``sqlite:///relative/path.db`` is relative to the working directory and
    ``sqlite:////absolute/path.db`` is absolute (SQLAlchemy conventions).
    In-memory databases are rejected: jobs must survive restarts.
    """
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise ValueError("DATABASE_URL must be a SQLite URL such as sqlite:////data/database/downloads.db")
    raw = unquote(url[len(prefix):].split("?", 1)[0])
    if not raw or raw == ":memory:":
        raise ValueError("DATABASE_URL must point to a database file")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base_dir or Path.cwd()) / path
    return path.resolve()


@dataclass(frozen=True)
class Settings:
    download_dir: Path
    max_concurrent_downloads: int
    max_download_size: int  # bytes; 0 means unlimited
    log_level: str
    database_path: Path | None = None  # default: <download_dir>/.lemmetube.db
    max_queued_downloads: int = DEFAULT_MAX_QUEUED_DOWNLOADS  # pending + downloading jobs
    live_streaming: bool = True  # mux to fragmented MP4 so videos can be played while downloading
    allow_public_clients: bool = False  # reject clients with public IP addresses by default
    trusted_hosts: tuple[str, ...] = field(default_factory=tuple)  # empty: any Host header
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    log_format: str = DEFAULT_LOG_FORMAT
    # Authentication (user accounts live in the same SQLite database as jobs).
    auth_enabled: bool = True
    session_ttl_hours: int = DEFAULT_SESSION_TTL_HOURS
    cookie_secure: bool = False  # set when served over HTTPS (reverse proxy)
    admin_username: str | None = None  # account created at startup if missing
    admin_password: str | None = field(default=None, repr=False)

    @property
    def temp_dir(self) -> Path:
        """Directory holding in-progress downloads (cleaned up on failure)."""
        return self.download_dir / ".tmp"

    @property
    def db_path(self) -> Path:
        return self.database_path or (self.download_dir / DEFAULT_DATABASE_FILENAME)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)

        download_dir = Path(env.get("DOWNLOAD_DIR") or DEFAULT_DOWNLOAD_DIR).expanduser().resolve()

        raw_db = (env.get("DATABASE_URL") or "").strip()
        database_path = parse_database_url(raw_db) if raw_db else None

        max_concurrent = parse_int(
            "MAX_CONCURRENT_DOWNLOADS",
            env.get("MAX_CONCURRENT_DOWNLOADS"),
            DEFAULT_MAX_CONCURRENT_DOWNLOADS,
            minimum=1,
            maximum=MAX_CONCURRENT_DOWNLOADS_LIMIT,
        )
        max_queued = parse_int(
            "MAX_QUEUED_DOWNLOADS", env.get("MAX_QUEUED_DOWNLOADS"), DEFAULT_MAX_QUEUED_DOWNLOADS,
            minimum=1, maximum=10_000,
        )

        raw_size = env.get("MAX_DOWNLOAD_SIZE")
        max_size = parse_size(raw_size) if raw_size and raw_size.strip() else DEFAULT_MAX_DOWNLOAD_SIZE
        if max_size < 0:
            raise ValueError("MAX_DOWNLOAD_SIZE must not be negative")

        log_level = (env.get("LOG_LEVEL") or DEFAULT_LOG_LEVEL).strip().upper()
        if log_level not in logging.getLevelNamesMapping():
            raise ValueError(f"Invalid LOG_LEVEL: {log_level!r}")
        log_format = (env.get("LOG_FORMAT") or DEFAULT_LOG_FORMAT).strip().lower()
        if log_format not in ("text", "json"):
            raise ValueError("LOG_FORMAT must be 'text' or 'json'")

        trusted_hosts = tuple(
            h.strip().lower() for h in (env.get("TRUSTED_HOSTS") or "").split(",") if h.strip()
        )

        admin_username = (env.get("ADMIN_USERNAME") or "").strip() or None
        # Strip only line endings (a CRLF .env file); other whitespace is part of the password.
        admin_password = (env.get("ADMIN_PASSWORD") or "").rstrip("\r\n") or None
        password_file = (env.get("ADMIN_PASSWORD_FILE") or "").strip()
        if password_file:  # Docker secrets: keep the password out of the environment
            try:
                admin_password = Path(password_file).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                raise ValueError(f"Cannot read ADMIN_PASSWORD_FILE: {exc.strerror}") from None
        if admin_password and not admin_username:
            raise ValueError("ADMIN_PASSWORD requires ADMIN_USERNAME")

        return cls(
            download_dir=download_dir,
            max_concurrent_downloads=max_concurrent,
            max_download_size=max_size,
            log_level=log_level,
            database_path=database_path,
            max_queued_downloads=max_queued,
            live_streaming=parse_bool("LIVE_STREAMING", env.get("LIVE_STREAMING"), True),
            allow_public_clients=parse_bool("ALLOW_PUBLIC_CLIENTS", env.get("ALLOW_PUBLIC_CLIENTS"), False),
            trusted_hosts=trusted_hosts,
            host=(env.get("HOST") or DEFAULT_HOST).strip(),
            port=parse_int("PORT", env.get("PORT"), DEFAULT_PORT, minimum=1, maximum=65535),
            log_format=log_format,
            auth_enabled=parse_bool("AUTH_ENABLED", env.get("AUTH_ENABLED"), True),
            session_ttl_hours=parse_int(
                "SESSION_TTL_HOURS", env.get("SESSION_TTL_HOURS"), DEFAULT_SESSION_TTL_HOURS,
                minimum=1, maximum=24 * 365,
            ),
            cookie_secure=parse_bool("COOKIE_SECURE", env.get("COOKIE_SECURE"), False),
            admin_username=admin_username,
            admin_password=admin_password,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings.from_env()


class JsonFormatter(logging.Formatter):
    """One JSON object per line; extra ``event``/``job_id`` attributes are included."""

    _EXTRA = ("event", "job_id", "status", "username", "actor", "owner")

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in self._EXTRA:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s [%(name)s] %(message)s%(context)s")

    def format(self, record: logging.LogRecord) -> str:
        parts = [f"{key}={getattr(record, key)}" for key in JsonFormatter._EXTRA if getattr(record, key, None)]
        record.context = (" " + " ".join(parts)) if parts else ""
        return super().format(record)


_HANDLER_NAME = "lemmetube"


def configure_logging(level: str, fmt: str = DEFAULT_LOG_FORMAT) -> None:
    """Install (once) a stderr handler on the root logger with the chosen format."""
    root = logging.getLogger()
    handler = next((h for h in root.handlers if h.get_name() == _HANDLER_NAME), None)
    if handler is None:
        handler = logging.StreamHandler(sys.stderr)
        handler.set_name(_HANDLER_NAME)
        root.addHandler(handler)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    root.setLevel(level)
    # yt-dlp output is routed through our logger; silence noisy libraries.
    logging.getLogger("multipart").setLevel(logging.WARNING)
