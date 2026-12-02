"""Phase 4: admin-only user management API (/api/users)."""

from __future__ import annotations

import logging
import sqlite3

import pytest
from fastapi.testclient import TestClient

from core import passwords

from .conftest import FakeDownloader

PASSWORD = "correct horse battery"
OTHER_PASSWORD = "another long password"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**10)


@pytest.fixture
def make_app_client(auth_settings):
    clients = []

    def _make(settings=None) -> TestClient:
        from main import create_app

        client = TestClient(create_app(settings or auth_settings, FakeDownloader()))
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def admin(make_app_client):
    """Client signed in as the first account ("root", an admin)."""
    client = make_app_client()
    r = client.post("/api/auth/setup", json={"username": "root", "password": PASSWORD})
    assert r.status_code == 201, r.text
    return client


def _login(make_app_client, username, password=PASSWORD):
    client = make_app_client()
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return client


def _create(admin, username, *, is_admin=False, password=PASSWORD):
    r = admin.post("/api/users", json={"username": username, "password": password, "is_admin": is_admin})
    assert r.status_code == 201, r.text
    return r.json()


def _ids(admin):
    return {u["username"]: u["id"] for u in admin.get("/api/users").json()["users"]}


# --------------------------------------------------------------------------- #
# Admin happy paths
# --------------------------------------------------------------------------- #
def test_list_users(admin):
    r = admin.get("/api/users")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    root = body["users"][0]
    assert root["username"] == "root" and root["is_admin"] is True and root["is_active"] is True
    assert root["active_downloads"] == 0
    assert root["last_login_at"] is not None
    assert set(root) == {"id", "username", "is_admin", "is_active", "created_at", "last_login_at",
                         "active_downloads"}
    assert "password" not in r.text and "scrypt" not in r.text


def test_create_user_and_login(admin, make_app_client, caplog):
    with caplog.at_level(logging.INFO, logger="services.auth"):
        user = _create(admin, "alice")
    assert user["username"] == "alice" and user["is_admin"] is False and user["is_active"] is True
    assert user["last_login_at"] is None
    rec = [r for r in caplog.records if getattr(r, "event", None) == "user_created"]
    assert rec and rec[0].actor == "root" and rec[0].username == "alice"
    assert PASSWORD not in caplog.text
    _login(make_app_client, "alice")


def test_create_admin_user(admin):
    assert _create(admin, "bob", is_admin=True)["is_admin"] is True


def test_create_duplicate_returns_409(admin):
    _create(admin, "alice")
    r = admin.post("/api/users", json={"username": "ALICE", "password": PASSWORD})
    assert r.status_code == 409
    assert "already exists" in r.json()["detail"]


@pytest.mark.parametrize("payload", [
    {"username": "bad name!", "password": PASSWORD},
    {"username": "alice", "password": "short"},
])
def test_create_validates_username_and_password(admin, payload):
    r = admin.post("/api/users", json=payload)
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str)


def test_patch_promote_demote_disable_enable(admin, make_app_client, caplog):
    _create(admin, "alice")
    alice_id = _ids(admin)["alice"]
    alice = _login(make_app_client, "alice")
    with caplog.at_level(logging.INFO, logger="services.auth"):
        r = admin.patch(f"/api/users/{alice_id}", json={"is_admin": True})
        assert r.status_code == 200 and r.json()["is_admin"] is True
        r = admin.patch(f"/api/users/{alice_id}", json={"is_admin": False})
        assert r.json()["is_admin"] is False
        r = admin.patch(f"/api/users/{alice_id}", json={"is_active": False})
        assert r.json()["is_active"] is False
    events = [(r.event, r.actor) for r in caplog.records if getattr(r, "actor", None)]
    assert ("user_promoted", "root") in events
    assert ("user_demoted", "root") in events
    assert ("user_disabled", "root") in events
    # Disabled: existing session is gone and login is refused.
    assert alice.get("/api/downloads").status_code == 401
    r = make_app_client().post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert r.status_code == 401
    r = admin.patch(f"/api/users/{alice_id}", json={"is_active": True})
    assert r.json()["is_active"] is True
    _login(make_app_client, "alice")


def test_patch_unknown_user_404(admin):
    assert admin.patch("/api/users/9999", json={"is_admin": True}).status_code == 404


def test_admin_cannot_demote_disable_or_delete_self(admin):
    root_id = _ids(admin)["root"]
    r = admin.patch(f"/api/users/{root_id}", json={"is_admin": False})
    assert r.status_code == 409 and "own admin role" in r.json()["detail"]
    r = admin.patch(f"/api/users/{root_id}", json={"is_active": False})
    assert r.status_code == 409 and "disable your own" in r.json()["detail"]
    r = admin.delete(f"/api/users/{root_id}")
    assert r.status_code == 409 and "delete your own" in r.json()["detail"]
    assert admin.get("/api/users").json()["users"][0]["is_admin"] is True


def test_demoted_admin_loses_access_and_last_admin_is_kept(admin, make_app_client):
    _create(admin, "bob", is_admin=True)
    ids = _ids(admin)
    bob = _login(make_app_client, "bob")
    # bob demotes root -> bob is the only admin left; root can no longer act.
    assert bob.patch(f"/api/users/{ids['root']}", json={"is_admin": False}).status_code == 200
    assert admin.get("/api/users").status_code == 403
    # bob is now the last active admin: still cannot demote himself.
    assert bob.patch(f"/api/users/{ids['bob']}", json={"is_admin": False}).status_code == 409


def test_reset_password_signs_out_user(admin, make_app_client, caplog):
    _create(admin, "alice")
    alice_id = _ids(admin)["alice"]
    alice = _login(make_app_client, "alice")
    with caplog.at_level(logging.INFO, logger="services.auth"):
        r = admin.post(f"/api/users/{alice_id}/password", json={"password": OTHER_PASSWORD})
    assert r.status_code == 204
    rec = [r for r in caplog.records if getattr(r, "event", None) == "password_reset"]
    assert rec and rec[0].actor == "root"
    assert OTHER_PASSWORD not in caplog.text
    assert alice.get("/api/downloads").status_code == 401
    r = make_app_client().post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert r.status_code == 401
    _login(make_app_client, "alice", OTHER_PASSWORD)


def test_reset_password_validation_and_404(admin):
    _create(admin, "alice")
    alice_id = _ids(admin)["alice"]
    assert admin.post(f"/api/users/{alice_id}/password", json={"password": "x"}).status_code == 422
    assert admin.post("/api/users/9999/password", json={"password": OTHER_PASSWORD}).status_code == 404


def test_delete_user(admin, make_app_client, auth_settings, caplog):
    _create(admin, "alice")
    alice_id = _ids(admin)["alice"]
    alice = _login(make_app_client, "alice")
    with caplog.at_level(logging.INFO, logger="services.auth"):
        r = admin.delete(f"/api/users/{alice_id}")
    assert r.status_code == 204
    rec = [r for r in caplog.records if getattr(r, "event", None) == "user_deleted"]
    assert rec and rec[0].actor == "root" and rec[0].username == "alice"
    assert "alice" not in _ids(admin)
    assert alice.get("/api/downloads").status_code == 401
    with sqlite3.connect(auth_settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (alice_id,)).fetchone()[0] == 0
    assert admin.delete(f"/api/users/{alice_id}").status_code == 404


# --------------------------------------------------------------------------- #
# Authorization: 403 for non-admins, 401 when unauthenticated
# --------------------------------------------------------------------------- #
ENDPOINTS = [
    ("GET", "/api/users", None),
    ("POST", "/api/users", {"username": "eve", "password": PASSWORD}),
    ("PATCH", "/api/users/1", {"is_admin": False}),
    ("POST", "/api/users/1/password", {"password": OTHER_PASSWORD}),
    ("DELETE", "/api/users/1", None),
]


@pytest.mark.parametrize("method,path,body", ENDPOINTS)
def test_regular_user_gets_403(admin, make_app_client, method, path, body):
    _create(admin, "alice")
    alice = _login(make_app_client, "alice")
    r = alice.request(method, path, json=body)
    assert r.status_code == 403
    assert r.json()["detail"] == "Administrator access required"
    # Nothing changed.
    users = {u["username"]: u for u in admin.get("/api/users").json()["users"]}
    assert set(users) == {"root", "alice"} and users["root"]["is_admin"] is True


@pytest.mark.parametrize("method,path,body", ENDPOINTS)
def test_unauthenticated_gets_401(admin, make_app_client, method, path, body):
    r = make_app_client().request(method, path, json=body)
    assert r.status_code == 401


def test_basic_auth_admin_and_non_admin(admin, make_app_client):
    _create(admin, "alice")
    client = make_app_client()
    assert client.get("/api/users", auth=("root", PASSWORD)).status_code == 200
    assert client.get("/api/users", auth=("alice", PASSWORD)).status_code == 403


def test_users_api_not_public():
    from api.auth import PUBLIC_PATHS

    assert not any(p.startswith("/api/users") for p in PUBLIC_PATHS)


def test_auth_disabled_users_api_reports_disabled(make_client):
    client = make_client(FakeDownloader())
    r = client.get("/api/users")
    assert r.status_code == 400
    assert r.json()["detail"] == "Authentication is disabled"


# --------------------------------------------------------------------------- #
# Manager helpers used by the router
# --------------------------------------------------------------------------- #
def test_manager_active_counts_and_owner_delete(manager):
    from .conftest import VIDEO_URL

    manager.create_job(VIDEO_URL)
    counts = manager.active_counts_by_owner()
    assert sum(counts.values()) == 1
    assert manager.delete_jobs_of_owner(12345) == 0  # owner-less jobs untouched
    assert len(manager.list_jobs()) == 1
