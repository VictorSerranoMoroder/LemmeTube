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


# --------------------------------------------------------------------------- #
# T3: bootstrap / setup create admins; disabled users are rejected
# --------------------------------------------------------------------------- #
import base64  # noqa: E402
from dataclasses import replace  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import passwords  # noqa: E402
from services.auth import AuthError, AuthService  # noqa: E402

from .conftest import FakeDownloader  # noqa: E402

PASSWORD = "correct horse battery"


@pytest.fixture
def fast_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**10)


@pytest.fixture
def app_client(auth_settings, fast_hashing):
    clients = []

    def _make(settings=None):
        from main import create_app

        c = TestClient(create_app(settings or auth_settings, FakeDownloader()))
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def _basic(username, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()}


def test_bootstrap_creates_admin(auth_settings, fast_hashing):
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    try:
        user = svc.repository.get_user("admin")
        assert user.is_admin is True and user.is_active is True
    finally:
        svc.close()


def test_bootstrap_promotes_and_reenables_existing_account(auth_settings, fast_hashing):
    svc = AuthService(auth_settings)
    svc.open()
    svc.create_first_user("root", PASSWORD)
    svc.create_user("admin", PASSWORD)
    plain = svc.repository.get_user("admin")
    assert plain.is_admin is False
    svc.repository.set_active(plain.id, False)
    svc.close()
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    try:
        user = svc.repository.get_user("admin")
        assert user.is_admin is True and user.is_active is True
    finally:
        svc.close()


def test_bootstrap_promotes_existing_account_without_password(auth_settings, fast_hashing):
    svc = AuthService(auth_settings)
    svc.open()
    svc.create_first_user("root", PASSWORD)
    svc.create_user("admin", PASSWORD)
    svc.close()
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=None))
    svc.open()
    try:
        assert svc.repository.get_user("admin").is_admin is True
    finally:
        svc.close()


def test_setup_creates_admin_and_status_exposes_it(app_client):
    c = app_client()
    assert c.post("/api/auth/setup", json={"username": "alice", "password": PASSWORD}).status_code == 201
    status = c.get("/api/auth/status").json()
    assert status["username"] == "alice" and status["is_admin"] is True
    auth = c.app.state.auth
    auth.create_user("bob", PASSWORD)
    c.post("/api/auth/logout")
    assert c.post("/api/auth/login", json={"username": "bob", "password": PASSWORD}).status_code == 200
    assert c.get("/api/auth/status").json()["is_admin"] is False
    # Setup stays closed once users exist.
    assert c.post("/api/auth/setup", json={"username": "eve", "password": PASSWORD}).status_code == 409


def test_regular_users_are_not_admins(auth_settings, fast_hashing):
    svc = AuthService(auth_settings)
    svc.open()
    try:
        svc.create_first_user("alice", PASSWORD)
        assert svc.create_user("bob", PASSWORD).is_admin is False
    finally:
        svc.close()


def test_disabled_user_cannot_log_in_with_cookie_or_basic(app_client):
    c = app_client()
    c.post("/api/auth/setup", json={"username": "alice", "password": PASSWORD})
    auth = c.app.state.auth
    bob = auth.create_user("bob", PASSWORD)

    other = app_client()
    assert other.post("/api/auth/login", json={"username": "bob", "password": PASSWORD}).status_code == 200
    assert other.get("/api/downloads").status_code == 200
    assert other.get("/api/downloads", headers=_basic("bob", PASSWORD)).status_code == 200

    auth.repository.set_active(bob.id, False)

    # Existing session is gone immediately.
    assert other.get("/api/downloads").status_code == 401
    assert other.get("/api/auth/status").json()["authenticated"] is False
    # New login: same vague error as a wrong password.
    disabled = other.post("/api/auth/login", json={"username": "bob", "password": PASSWORD})
    wrong = other.post("/api/auth/login", json={"username": "alice", "password": "wrong password!"})
    assert disabled.status_code == wrong.status_code == 401
    assert disabled.json() == wrong.json()
    # HTTP Basic is rejected too.
    fresh = app_client()
    assert fresh.get("/api/downloads", headers=_basic("bob", PASSWORD)).status_code == 401

    # Re-enabling restores access.
    auth.repository.set_active(bob.id, True)
    assert fresh.get("/api/downloads", headers=_basic("bob", PASSWORD)).status_code == 200


def test_disabled_session_rejected_even_if_session_row_survives(auth_settings, fast_hashing):
    svc = AuthService(auth_settings)
    svc.open()
    try:
        svc.create_first_user("alice", PASSWORD)
        bob = svc.create_user("bob", PASSWORD)
        _, token = svc.login("bob", PASSWORD)
        # Flip the flag directly (bypassing set_active's session purge).
        svc.repository._write("UPDATE users SET is_active = 0 WHERE id = ?", (bob.id,))
        assert svc.session_user(token) is None
        with pytest.raises(AuthError):
            svc.authenticate("bob", PASSWORD)
    finally:
        svc.close()


# --------------------------------------------------------------------------- #
# T4: admin invariants in the service layer
# --------------------------------------------------------------------------- #
from core.passwords import PasswordPolicyError  # noqa: E402
from services.auth import AdminInvariantError, UserNotFoundError  # noqa: E402


@pytest.fixture
def svc(auth_settings, fast_hashing):
    service = AuthService(auth_settings)
    service.open()
    service.create_first_user("root", PASSWORD)
    yield service
    service.close()


def test_admin_cannot_demote_disable_or_delete_self(svc):
    root = svc.repository.get_user("root")
    svc.create_user("other", PASSWORD, is_admin=True)  # not the last admin
    with pytest.raises(AdminInvariantError):
        svc.set_user_flags(root, root.id, is_admin=False)
    with pytest.raises(AdminInvariantError):
        svc.set_user_flags(root, root.id, is_active=False)
    with pytest.raises(AdminInvariantError):
        svc.delete_user(root, root.id)
    after = svc.repository.get_user("root")
    assert after.is_admin and after.is_active
    # Harmless self-changes are fine.
    assert svc.set_user_flags(root, root.id, is_admin=True, is_active=True).is_admin


def test_last_active_admin_cannot_be_removed(svc):
    """The CLI (actor=None) skips self-protection but not the last-admin rule."""
    root = svc.repository.get_user("root")
    for kwargs in ({"is_admin": False}, {"is_active": False}):
        with pytest.raises(AdminInvariantError, match="at least one active admin"):
            svc.set_user_flags(None, root.id, **kwargs)
    with pytest.raises(AdminInvariantError):
        svc.delete_user(None, root.id)
    assert svc.repository.count_active_admins() == 1


def test_disabled_admin_does_not_count_as_active_admin(svc):
    root = svc.repository.get_user("root")
    other = svc.create_user("other", PASSWORD, is_admin=True)
    svc.set_user_flags(root, other.id, is_active=False)
    with pytest.raises(AdminInvariantError):
        svc.set_user_flags(None, root.id, is_admin=False)
    # Re-enable the other admin: now root may be demoted by them.
    svc.set_user_flags(root, other.id, is_active=True)
    other = svc.repository.get_user("other")
    assert svc.set_user_flags(other, root.id, is_admin=False).is_admin is False
    assert svc.repository.count_active_admins() == 1


def test_admin_can_manage_other_users_and_actions_are_logged(svc, caplog):
    root = svc.repository.get_user("root")
    caplog.set_level(logging.INFO, logger="services.auth")
    bob = svc.create_user("bob", PASSWORD, actor=root.username)
    bob = svc.set_user_flags(root, bob.id, is_admin=True)
    assert bob.is_admin
    bob = svc.set_user_flags(root, bob.id, is_admin=False)
    _, token = svc.login("bob", PASSWORD)
    bob = svc.set_user_flags(root, bob.id, is_active=False)
    assert not bob.is_active and svc.session_user(token) is None
    svc.set_user_flags(root, bob.id, is_active=True)
    _, token = svc.login("bob", PASSWORD)
    svc.admin_reset_password(root, bob.id, "a brand new password 1")
    assert svc.session_user(token) is None
    svc.login("bob", "a brand new password 1")
    svc.delete_user(root, bob.id)
    assert svc.repository.get_user("bob") is None
    events = [(r.event, getattr(r, "actor", None)) for r in caplog.records if hasattr(r, "event")]
    for event in ("user_created", "user_promoted", "user_demoted", "user_disabled",
                  "user_enabled", "password_reset", "user_deleted"):
        assert (event, "root") in events, event
    assert PASSWORD not in caplog.text and "a brand new password 1" not in caplog.text


def test_admin_reset_password_enforces_policy(svc):
    root = svc.repository.get_user("root")
    bob = svc.create_user("bob", PASSWORD)
    with pytest.raises(PasswordPolicyError):
        svc.admin_reset_password(root, bob.id, "short")


def test_unknown_user_raises_not_found(svc):
    root = svc.repository.get_user("root")
    with pytest.raises(UserNotFoundError):
        svc.set_user_flags(root, 999, is_admin=True)
    with pytest.raises(UserNotFoundError):
        svc.delete_user(root, 999)
    with pytest.raises(UserNotFoundError):
        svc.admin_reset_password(root, 999, PASSWORD)


def test_concurrent_mutual_demotion_keeps_one_admin(auth_settings, fast_hashing):
    """Two admins demoting each other through separate connections: one must fail."""
    import threading

    first = AuthService(auth_settings)
    first.open()
    first.create_first_user("a", PASSWORD)
    first.create_user("b", PASSWORD, is_admin=True)
    second = AuthService(auth_settings)
    second.open()
    try:
        a, b = first.repository.get_user("a"), first.repository.get_user("b")
        results = []
        barrier = threading.Barrier(2)

        def demote(service, actor, target):
            barrier.wait()
            try:
                service.set_user_flags(actor, target.id, is_admin=False)
                results.append("ok")
            except AdminInvariantError:
                results.append("refused")

        threads = [threading.Thread(target=demote, args=(first, a, b)),
                   threading.Thread(target=demote, args=(second, b, a))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(results) == ["ok", "refused"]
        assert first.repository.count_active_admins() == 1
    finally:
        second.close()
        first.close()
