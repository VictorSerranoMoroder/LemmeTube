"""SQLite persistence for download jobs.

This module only maps ``DownloadJob`` records to rows; it contains no business
logic. One connection is shared by all threads and serialised with a lock;
every write runs in its own transaction. WAL journaling keeps readers (e.g.
the ``sqlite3`` CLI used for backups) from blocking the application.

File paths are stored relative to the download directory so the data volume
can be moved or mounted elsewhere.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from models.download import DownloadJob, JobStatus

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2  # v2: jobs.user_id (owner)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    url              TEXT NOT NULL,
    status           TEXT NOT NULL,
    title            TEXT,
    thumbnail        TEXT,
    duration         INTEGER,
    filename         TEXT,
    file_path        TEXT,
    file_size        INTEGER,
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    completed_at     TEXT,
    progress         REAL NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER,
    total_bytes      INTEGER,
    error            TEXT,
    user_id          INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status);
CREATE INDEX IF NOT EXISTS jobs_created_at ON jobs (created_at);
"""

_COLUMNS = (
    "id", "url", "status", "title", "thumbnail", "duration", "filename", "file_path", "file_size",
    "created_at", "started_at", "completed_at", "progress", "downloaded_bytes", "total_bytes", "error",
    "user_id",
)

# Columns added after the first schema version (name -> definition).
_JOB_COLUMNS_ADDED = {"user_id": "INTEGER"}
_INDEXES = "CREATE INDEX IF NOT EXISTS jobs_user_id ON jobs (user_id)"


class DatabaseError(RuntimeError):
    """A database operation failed (details are logged, not exposed)."""


def _ts(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class JobRepository:
    def __init__(self, db_path: Path, root_dir: Path):
        self.db_path = Path(db_path)
        self.root_dir = Path(root_dir).resolve()
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def open(self) -> None:
        """Create the database directory/file if needed and apply the schema."""
        conn: sqlite3.Connection | None = None
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.db_path,
                timeout=10,
                check_same_thread=False,
                isolation_level=None,  # explicit BEGIN/COMMIT below
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise DatabaseError(
                    f"Database schema version {version} is newer than supported ({SCHEMA_VERSION})"
                )
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in filter(None, (s.strip() for s in _SCHEMA.split(";"))):
                    conn.execute(statement)
                self._migrate(conn)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except BaseException as exc:
            if conn is not None:
                conn.close()
            if isinstance(exc, DatabaseError):
                logger.error("%s", exc, extra={"event": "database_error"})
                raise
            if isinstance(exc, sqlite3.Error):
                logger.error("Cannot open database: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("Cannot open the job database") from exc
            if isinstance(exc, OSError):
                logger.error("Cannot create database directory: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("Cannot create the job database directory") from exc
            raise
        self._conn = conn
        logger.info("Job database ready (schema v%d)", SCHEMA_VERSION, extra={"event": "database_ready"})

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Upgrade databases created by older versions in place (idempotent)."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
        for name, definition in _JOB_COLUMNS_ADDED.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
                logger.info("Added column jobs.%s", name, extra={"event": "database_migrated"})
        conn.execute(_INDEXES)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:  # pragma: no cover
                    pass
                self._conn = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def ping(self) -> bool:
        """Cheap availability check for the health endpoint."""
        try:
            with self._lock:
                if self._conn is None:
                    return False
                self._conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _write(self, statements: Iterable[tuple[str, tuple]]) -> None:
        """Run ``statements`` in a single transaction."""
        with self._lock:
            conn = self._conn
            if conn is None:
                raise DatabaseError("The job database is not open")
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for sql, params in statements:
                        conn.execute(sql, params)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                logger.error("Database write failed: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("Database write failed") from exc

    def _relative(self, path: Path | None) -> str | None:
        if path is None:
            return None
        try:
            return Path(path).resolve().relative_to(self.root_dir).as_posix()
        except ValueError:
            logger.error("Refusing to store a path outside the download directory")
            return None

    def _absolute(self, value: str | None) -> Path | None:
        if not value:
            return None
        path = (self.root_dir / value).resolve()
        # Never trust stored paths blindly (the DB file might have been edited).
        return path if path.is_relative_to(self.root_dir) else None

    def _row_params(self, job: DownloadJob) -> tuple:
        return (
            job.id, job.url, job.status.value, job.title, job.thumbnail, job.duration, job.filename,
            self._relative(job.file_path), job.file_size, _ts(job.created_at), _ts(job.started_at),
            _ts(job.completed_at), float(job.progress), job.downloaded_bytes, job.total_bytes, job.error,
            job.user_id,
        )

    def _from_row(self, row: sqlite3.Row) -> DownloadJob | None:
        try:
            status = JobStatus(row["status"])
        except ValueError:
            logger.warning("Skipping job %s with unknown status %r", row["id"], row["status"])
            return None
        return DownloadJob(
            id=row["id"],
            url=row["url"],
            status=status,
            title=row["title"],
            thumbnail=row["thumbnail"],
            duration=row["duration"],
            filename=row["filename"],
            file_path=self._absolute(row["file_path"]),
            file_size=row["file_size"],
            created_at=_parse_ts(row["created_at"]),
            started_at=_parse_ts(row["started_at"]),
            completed_at=_parse_ts(row["completed_at"]),
            progress=row["progress"] or 0.0,
            downloaded_bytes=row["downloaded_bytes"],
            total_bytes=row["total_bytes"],
            error=row["error"],
            user_id=row["user_id"],
        )

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    _UPSERT = (
        f"INSERT INTO jobs ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)}) "
        f"ON CONFLICT(id) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in _COLUMNS if c not in ("id", "created_at"))
    )

    def save(self, job: DownloadJob) -> None:
        self.save_many([job])

    def save_many(self, jobs: Iterable[DownloadJob]) -> None:
        self._write((self._UPSERT, self._row_params(job)) for job in list(jobs))

    def delete(self, job_id: str) -> None:
        self._write([("DELETE FROM jobs WHERE id = ?", (job_id,))])

    def assign_unowned(self, user_id: int) -> int:
        """Give every job without an owner to ``user_id``; returns the count."""
        with self._lock:
            conn = self._conn
            if conn is None:
                raise DatabaseError("The job database is not open")
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    count = conn.execute("UPDATE jobs SET user_id = ? WHERE user_id IS NULL", (user_id,)).rowcount
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                logger.error("Database write failed: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("Database write failed") from exc
        return count

    def load_all(self) -> list[DownloadJob]:
        with self._lock:
            if self._conn is None:
                raise DatabaseError("The job database is not open")
            try:
                rows = self._conn.execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
            except sqlite3.Error as exc:
                logger.error("Database read failed: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("Database read failed") from exc
        jobs = []
        for row in rows:
            try:
                job = self._from_row(row)
            except (ValueError, TypeError) as exc:
                logger.warning("Skipping corrupt job row %s: %s", row["id"], exc)
                continue
            if job is not None:
                jobs.append(job)
        return jobs

    def get(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            if self._conn is None:
                raise DatabaseError("The job database is not open")
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._from_row(row) if row else None
