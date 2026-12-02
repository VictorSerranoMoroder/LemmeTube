"""SQLite persistence for user accounts and login sessions.

Lives in the same database file as the download jobs (``DATABASE_URL``), so a
single volume / bind mount persists everything. Only scrypt password hashes
are stored (see ``core.passwords``) and session tokens are stored as SHA-256
digests: a leaked database copy cannot be used to log in.

The tables are independent of the job schema (``PRAGMA user_version`` belongs
to ``JobRepository``); they are created with ``IF NOT EXISTS`` so existing
databases are upgraded in place. Columns added after the first release
(``is_admin``, ``is_active``) are added with ``ALTER TABLE`` guarded by
``PRAGMA table_info``, so the migration is idempotent.

Roles: there must always be at least one active admin. When an existing
database has users but no active admin (an upgrade from before roles existed),
``open()`` promotes the ``ADMIN_USERNAME`` account if it exists, otherwise the
oldest active user (lowest ``id``), otherwise the oldest user (re-enabled).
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
    last_login_at TEXT,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    is_active     INTEGER NOT NULL DEFAULT 1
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

# Columns added to ``users`` after the first schema: name -> column definition.
_USER_COLUMNS_ADDED = {
    "is_admin": "INTEGER NOT NULL DEFAULT 0",
    "is_active": "INTEGER NOT NULL DEFAULT 1",
}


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
    is_admin: bool = False
    is_active: bool = True


class UserExistsError(ValueError):
    pass


class UserRepository:
    def __init__(self, db_path: Path, *, admin_username: str | None = None):
        self.db_path = Path(db_path)
        # Preferred account to promote when an upgraded database has no admin.
        self.admin_username = admin_username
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
                self._migrate(conn)
                self._ensure_admin(conn)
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

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns missing from databases created by older versions."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        for name, definition in _USER_COLUMNS_ADDED.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
                logger.info("Added column users.%s", name, extra={"event": "database_migrated"})

    def _ensure_admin(self, conn: sqlite3.Connection) -> None:
        """Promote one account when users exist but no active admin does."""
        if conn.execute("SELECT 1 FROM users WHERE is_admin = 1 AND is_active = 1 LIMIT 1").fetchone():
            return
        row = None
        if self.admin_username:
            row = conn.execute("SELECT id, username FROM users WHERE username = ?",
                               (self.admin_username.strip(),)).fetchone()
        if row is None:
            row = conn.execute("SELECT id, username FROM users WHERE is_active = 1 ORDER BY id LIMIT 1").fetchone()
        if row is None:
            row = conn.execute("SELECT id, username FROM users ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return  # empty database: the first account (bootstrap / setup) becomes admin
        conn.execute("UPDATE users SET is_admin = 1, is_active = 1, updated_at = ? WHERE id = ?",
                     (_now().isoformat(), row["id"]))
        logger.warning("No active admin found: promoted %r to admin", row["username"],
                       extra={"event": "user_promoted", "username": row["username"], "actor": "migration"})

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
            is_admin=bool(row["is_admin"]),
            is_active=bool(row["is_active"]),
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

    def create_user(self, username: str, password_hash: str, *, only_if_empty: bool = False,
                    is_admin: bool = False) -> User:
        """Insert a user. With ``only_if_empty`` the insert is atomic with the
        check that no user exists yet (first-run setup race)."""
        now = _now().isoformat()
        sql = "INSERT INTO users (username, password_hash, created_at, updated_at, is_admin) "
        if only_if_empty:
            sql += "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM users)"
        else:
            sql += "VALUES (?, ?, ?, ?, ?)"
        try:
            inserted = self._write(sql, (username, password_hash, now, now, int(is_admin)))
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

    def set_admin(self, user_id: int, is_admin: bool) -> bool:
        """Set the admin flag (no invariant checks: see ``AuthService``)."""
        return self._write("UPDATE users SET is_admin = ?, updated_at = ? WHERE id = ?",
                           (int(is_admin), _now().isoformat(), user_id)) > 0

    def set_active(self, user_id: int, is_active: bool) -> bool:
        """Enable or disable an account. Disabling signs out all its sessions."""
        changed = self._write("UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
                              (int(is_active), _now().isoformat(), user_id)) > 0
        if changed and not is_active:
            self.delete_user_sessions(user_id)
        return changed

    def delete_user(self, username: str) -> bool:
        return self._write("DELETE FROM users WHERE username = ?", (username,)) > 0

    # -- Guarded writes (the "at least one active admin" invariant) ------ #
    # Each is a single statement in its own ``BEGIN IMMEDIATE`` transaction,
    # so the check and the change are atomic even across connections /
    # processes (two admins demoting each other concurrently cannot leave the
    # database without an active admin).
    _OTHER_ACTIVE_ADMIN = (
        "EXISTS (SELECT 1 FROM users AS other "
        "WHERE other.is_admin = 1 AND other.is_active = 1 AND other.id != users.id)"
    )

    def count_active_admins(self) -> int:
        return self._query("SELECT COUNT(*) FROM users WHERE is_admin = 1 AND is_active = 1")[0][0]

    def update_flags_guarded(self, user_id: int, *, is_admin: bool | None = None,
                             is_active: bool | None = None) -> bool:
        """Change ``is_admin`` / ``is_active`` unless that would leave no active admin.

        Returns False when the user does not exist or the change was refused
        by the last-admin guard (the caller distinguishes the two). Disabling
        signs out all the user's sessions.
        """
        sets, params = ["updated_at = ?"], [_now().isoformat()]
        if is_admin is not None:
            sets.append("is_admin = ?")
            params.append(int(is_admin))
        if is_active is not None:
            sets.append("is_active = ?")
            params.append(int(is_active))
        new_admin = "is_admin" if is_admin is None else str(int(is_admin))
        new_active = "is_active" if is_active is None else str(int(is_active))
        sql = (
            f"UPDATE users SET {', '.join(sets)} WHERE id = ? AND ("
            f"({new_admin} = 1 AND {new_active} = 1) OR NOT (is_admin = 1 AND is_active = 1) "
            f"OR {self._OTHER_ACTIVE_ADMIN})"
        )
        changed = self._write(sql, (*params, user_id)) > 0
        if changed and is_active is False:
            self.delete_user_sessions(user_id)
        return changed

    def delete_user_guarded(self, user_id: int) -> bool:
        """Delete an account (sessions cascade) unless it is the last active admin."""
        return self._write(
            f"DELETE FROM users WHERE id = ? AND (NOT (is_admin = 1 AND is_active = 1) "
            f"OR {self._OTHER_ACTIVE_ADMIN})",
            (user_id,),
        ) > 0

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
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.is_active = 1",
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
