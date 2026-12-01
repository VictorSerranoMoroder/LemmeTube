"""SQLite persistence for user accounts and login sessions.

Lives in the same database file as the download jobs (``DATABASE_URL``), so a
single volume / bind mount persists everything. Only scrypt password hashes
are stored (see ``core.passwords``) and session tokens are stored as SHA-256
digests: a leaked database copy cannot be used to log in.

The tables are independent of the job schema (``PRAGMA user_version`` belongs
to ``JobRepository``); they are created with ``IF NOT EXISTS`` so existing
databases are upgraded in place.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from services.job_repository import DatabaseError

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);
CREATE INDEX IF NOT EXISTS sessions_expires ON sessions (expires_at);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str
    created_at: datetime
    last_login_at: datetime | None = None


class UserExistsError(ValueError):
    pass


class UserRepository:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def open(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in filter(None, (s.strip() for s in _SCHEMA.split(";"))):
                    conn.execute(statement)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                conn.close()
            logger.error("Cannot open the user database: %s", exc, extra={"event": "database_error"})
            raise DatabaseError("Cannot open the user database") from exc
        self._conn = conn
        try:
            self.db_path.chmod(0o600)  # hashes are still sensitive
        except OSError:  # pragma: no cover - e.g. foreign owner on a bind mount
            pass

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

    def __enter__(self) -> "UserRepository":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _run(self, sql: str, params: tuple, write: bool) -> tuple[list[sqlite3.Row], int]:
        with self._lock:
            conn = self._conn
            if conn is None:
                raise DatabaseError("The user database is not open")
            try:
                if not write:
                    return conn.execute(sql, params).fetchall(), 0
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cursor = conn.execute(sql, params)
                    rowcount = cursor.rowcount
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                return [], rowcount
            except sqlite3.IntegrityError:
                raise
            except sqlite3.Error as exc:
                logger.error("User database query failed: %s", exc, extra={"event": "database_error"})
                raise DatabaseError("User database query failed") from exc

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self._run(sql, params, False)[0]

    def _write(self, sql: str, params: tuple = ()) -> int:
        """Run one statement in its own transaction; returns the affected row count."""
        return self._run(sql, params, True)[1]

    @staticmethod
    def _user(row: sqlite3.Row) -> User:
        return User(
            id=row["id"],
            username=row["username"],
            password_hash=row["password_hash"],
            created_at=datetime.fromisoformat(row["created_at"]),
            last_login_at=datetime.fromisoformat(row["last_login_at"]) if row["last_login_at"] else None,
        )

    # ------------------------------------------------------------------ #
    # Users
    # ------------------------------------------------------------------ #
    def count_users(self) -> int:
        return self._query("SELECT COUNT(*) FROM users")[0][0]

    def list_users(self) -> list[User]:
        return [self._user(r) for r in self._query("SELECT * FROM users ORDER BY username")]

    def get_user(self, username: str) -> User | None:
        rows = self._query("SELECT * FROM users WHERE username = ?", (username,))
        return self._user(rows[0]) if rows else None

    def get_user_by_id(self, user_id: int) -> User | None:
        rows = self._query("SELECT * FROM users WHERE id = ?", (user_id,))
        return self._user(rows[0]) if rows else None

    def create_user(self, username: str, password_hash: str, *, only_if_empty: bool = False) -> User:
        """Insert a user. With ``only_if_empty`` the insert is atomic with the
        check that no user exists yet (first-run setup race)."""
        now = _now().isoformat()
        sql = "INSERT INTO users (username, password_hash, created_at, updated_at) "
        if only_if_empty:
            sql += "SELECT ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM users)"
        else:
            sql += "VALUES (?, ?, ?, ?)"
        try:
            inserted = self._write(sql, (username, password_hash, now, now))
        except sqlite3.IntegrityError:
            raise UserExistsError(f"User {username!r} already exists") from None
        if inserted == 0:
            raise UserExistsError("An account already exists")
        user = self.get_user(username)
        assert user is not None
        return user

    def set_password(self, user_id: int, password_hash: str, *, keep_session: str | None = None) -> None:
        """Replace a password hash and log out every other session of the user."""
        self._write(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (password_hash, _now().isoformat(), user_id),
        )
        self.delete_user_sessions(user_id, keep_token=keep_session)

    def update_hash(self, user_id: int, password_hash: str) -> None:
        """Transparent re-hash after a login (same password, new parameters)."""
        self._write("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def touch_login(self, user_id: int) -> None:
        self._write("UPDATE users SET last_login_at = ? WHERE id = ?", (_now().isoformat(), user_id))

    def delete_user(self, username: str) -> bool:
        return self._write("DELETE FROM users WHERE username = ?", (username,)) > 0

    # ------------------------------------------------------------------ #
    # Sessions
    # ------------------------------------------------------------------ #
    def create_session(self, user_id: int, token: str, expires_at: datetime) -> None:
        self._write(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (hash_token(token), user_id, _now().isoformat(), expires_at.astimezone(timezone.utc).isoformat()),
        )

    def get_session_user(self, token: str) -> User | None:
        rows = self._query(
            "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ?",
            (hash_token(token), _now().isoformat()),
        )
        return self._user(rows[0]) if rows else None

    def delete_session(self, token: str) -> None:
        self._write("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))

    def delete_user_sessions(self, user_id: int, *, keep_token: str | None = None) -> int:
        if keep_token is None:
            return self._write("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return self._write(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, hash_token(keep_token)),
        )

    def purge_expired_sessions(self) -> int:
        return self._write("DELETE FROM sessions WHERE expires_at <= ?", (_now().isoformat(),))
