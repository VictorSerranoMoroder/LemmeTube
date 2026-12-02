"""Phase 4: user roles (is_admin / is_active) and the users-table migration."""

from __future__ import annotations

import logging
import sqlite3

from services.user_repository import UserRepository

# The users table as created before Phase 4 (no is_admin / is_active).
_OLD_USERS = """
CREATE TABLE users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_login_at TEXT
);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""
_TS = "2026-01-01T00:00:00+00:00"


def _old_db(path, usernames):
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_USERS)
    for name in usernames:
        conn.execute("INSERT INTO users (username, password_hash, created_at, updated_at) VALUES (?, 'h', ?, ?)",
                     (name, _TS, _TS))
    conn.execute("INSERT INTO sessions VALUES ('tokhash', 1, ?, '2999-01-01T00:00:00+00:00')", (_TS,))
    conn.commit()
    conn.close()


def _columns(path):
    conn = sqlite3.connect(path)
    try:
        return {row[1]: row for row in conn.execute("PRAGMA table_info(users)")}
    finally:
        conn.close()


def _dump(path):
    conn = sqlite3.connect(path)
    try:
        return (conn.execute("SELECT * FROM users ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM sessions").fetchall())
    finally:
        conn.close()


def test_fresh_database_has_role_columns(tmp_path):
    db = tmp_path / "app.db"
    with UserRepository(db) as repo:
        user = repo.create_user("alice", "h")
        assert user.is_admin is False and user.is_active is True
    cols = _columns(db)
    assert cols["is_admin"][2] == "INTEGER" and cols["is_admin"][3] == 1 and cols["is_admin"][4] == "0"
    assert cols["is_active"][2] == "INTEGER" and cols["is_active"][3] == 1 and cols["is_active"][4] == "1"


def test_empty_database_promotes_nobody(tmp_path):
    with UserRepository(tmp_path / "app.db") as repo:
        assert repo.count_users() == 0


def test_old_database_upgrades_in_place_and_promotes_oldest_user(tmp_path, caplog):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice", "bob"])
    with caplog.at_level(logging.INFO, logger="services.user_repository"):
        with UserRepository(db) as repo:
            users = {u.username: u for u in repo.list_users()}
    assert set(users) == {"alice", "bob", "carol"}  # nothing lost
    assert users["carol"].is_admin is True  # lowest id
    assert not users["alice"].is_admin and not users["bob"].is_admin
    assert all(u.is_active for u in users.values())
    assert all(u.password_hash == "h" for u in users.values())
    assert len(_dump(db)[1]) == 1  # sessions kept
    promoted = [r for r in caplog.records if getattr(r, "event", None) == "user_promoted"]
    assert len(promoted) == 1 and "carol" in promoted[0].getMessage()
    assert {"is_admin", "is_active"} <= set(_columns(db))


def test_old_database_promotes_admin_username_account(tmp_path):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice", "bob"])
    with UserRepository(db, admin_username="BOB") as repo:  # usernames are case-insensitive
        admins = [u.username for u in repo.list_users() if u.is_admin]
    assert admins == ["bob"]


def test_unknown_admin_username_falls_back_to_oldest(tmp_path):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice"])
    with UserRepository(db, admin_username="nobody") as repo:
        assert [u.username for u in repo.list_users() if u.is_admin] == ["carol"]


def test_migration_is_idempotent(tmp_path, caplog):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice"])
    with UserRepository(db):
        pass
    before = _dump(db)
    cols_before = _columns(db)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="services.user_repository"):
        with UserRepository(db, admin_username="alice"):  # an admin already exists: no new promotion
            pass
    assert _dump(db) == before
    assert _columns(db) == cols_before
    assert not [r for r in caplog.records if getattr(r, "event", None) in ("user_promoted", "database_migrated")]


def test_existing_admin_is_not_changed(tmp_path):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice"])
    with UserRepository(db):
        pass
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET is_admin = CASE username WHEN 'alice' THEN 1 ELSE 0 END")
    conn.commit()
    conn.close()
    with UserRepository(db) as repo:
        assert [u.username for u in repo.list_users() if u.is_admin] == ["alice"]


def test_only_disabled_admin_triggers_promotion_of_an_active_user(tmp_path):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice"])
    with UserRepository(db):
        pass
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET is_admin = 1, is_active = 0 WHERE username = 'carol'")
    conn.commit()
    conn.close()
    with UserRepository(db) as repo:
        users = {u.username: u for u in repo.list_users()}
    assert users["alice"].is_admin and users["alice"].is_active


def test_all_users_disabled_reenables_the_promoted_one(tmp_path):
    db = tmp_path / "app.db"
    _old_db(db, ["carol", "alice"])
    with UserRepository(db):
        pass
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET is_admin = 0, is_active = 0")
    conn.commit()
    conn.close()
    with UserRepository(db) as repo:
        users = {u.username: u for u in repo.list_users()}
    assert users["carol"].is_admin and users["carol"].is_active
    assert not users["alice"].is_active
