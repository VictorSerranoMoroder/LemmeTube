"""User/password authentication: hashing, sessions, routes, persistence, CLI."""

from __future__ import annotations

import base64
import io
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

import manage_users
from api.auth import SESSION_COOKIE
from .conftest import VIDEO_URL, FakeDownloader
from core import passwords
from core.config import Settings
from services.auth import AuthError, AuthService, LoginThrottle
from services.user_repository import UserRepository, hash_token

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    """Cheaper scrypt cost so the suite stays fast (format and logic unchanged)."""
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**10)


@pytest.fixture
def make_app_client(auth_settings):
    clients = []

    def _make(settings: Settings | None = None, **kw) -> TestClient:
        from main import create_app

        client = TestClient(create_app(settings or auth_settings, FakeDownloader()), **kw)
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def client(make_app_client):
    return make_app_client()


def db_rows(settings: Settings, sql: str):
    with sqlite3.connect(settings.db_path) as conn:
        return conn.execute(sql).fetchall()


def setup_account(client, username="alice", password=PASSWORD):
    r = client.post("/api/auth/setup", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    return r


# --------------------------------------------------------------------------- #
# Password hashing
# --------------------------------------------------------------------------- #
def test_hash_format_and_verification():
    encoded = passwords.hash_password(PASSWORD)
    algorithm, n, r, p, salt, digest = encoded.split("$")
    assert (algorithm, n, r, p) == ("scrypt", str(2**10), "8", "1")
    assert PASSWORD not in encoded
    assert passwords.verify_password(PASSWORD, encoded)
    assert not passwords.verify_password(PASSWORD + "x", encoded)
    assert not passwords.verify_password("", encoded)
    # Random salt: the same password never produces the same hash.
    assert passwords.hash_password(PASSWORD) != encoded


def test_default_cost_is_strong(monkeypatch):
    monkeypatch.undo()
    assert passwords.SCRYPT_N >= 2**15 and passwords.SCRYPT_R >= 8


@pytest.mark.parametrize("encoded", [
    None, "", "plain", "bcrypt$1$2$3$4$5", "scrypt$abc$8$1$AAAA$AAAA",
    "scrypt$1048576$32$1$AAAA$AAAA",  # absurd memory cost from a tampered database
    "scrypt$1000$8$1$AAAA$AAAA",       # n not a power of two
    "scrypt$1024$8$1$!!!!$AAAA",
])
def test_verify_rejects_malformed_hashes(encoded):
    assert passwords.verify_password(PASSWORD, encoded) is False


def test_needs_rehash_on_weaker_parameters(monkeypatch):
    encoded = passwords.hash_password(PASSWORD)
    assert not passwords.needs_rehash(encoded)
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**11)
    assert passwords.needs_rehash(encoded)
    assert passwords.needs_rehash("garbage")


def test_password_policy():
    with pytest.raises(passwords.PasswordPolicyError):
        passwords.validate_password("short")
    with pytest.raises(passwords.PasswordPolicyError):
        passwords.validate_password("x" * (passwords.MAX_PASSWORD_LENGTH + 1))
    passwords.validate_password("12345678")


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("method,path", [
    ("GET", "/api/downloads"),
    ("POST", "/api/downloads"),
    ("GET", "/api/downloads/" + "a" * 32),
    ("DELETE", "/api/downloads/" + "a" * 32),
    ("GET", "/api/downloads/" + "a" * 32 + "/file"),
    ("HEAD", "/api/downloads/" + "a" * 32 + "/file"),
    ("GET", "/api/downloads/" + "a" * 32 + "/stream"),
    ("GET", "/api/downloads/" + "a" * 32 + "/events"),
    ("GET", "/openapi.json"),
    ("POST", "/api/auth/password"),
])
def test_protected_routes_require_login(client, method, path):
    r = client.request(method, path, json={"url": VIDEO_URL} if method == "POST" else None)
    assert r.status_code == 401
    assert "www-authenticate" in r.headers
    # No Basic challenge: browsers must not pop up their own login dialog.
    assert "basic" not in r.headers["www-authenticate"].lower()


def test_pages_redirect_to_login_keeping_shared_link(client):
    r = client.get("/?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ"
    assert client.get("/docs", follow_redirects=False).headers["location"] == "/login"


@pytest.mark.parametrize("path", ["/login", "/api/health", "/api/auth/status", "/static/js/login.js",
                                  "/static/css/style.css", "/static/manifest.webmanifest"])
def test_public_routes(client, path):
    assert client.get(path).status_code == 200


def test_login_page(client):
    r = client.get("/login")
    assert 'id="login-form"' in r.text and "static/js/login.js" in r.text
    assert 'type="password"' in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_security_headers_on_401(client):
    r = client.get("/api/downloads")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"


def test_auth_disabled_keeps_api_open(make_app_client, settings):
    c = make_app_client(settings)  # auth_enabled=False
    assert c.get("/api/downloads").status_code == 200
    assert c.get("/api/auth/status").json() == {
        "auth_enabled": False, "authenticated": True, "username": None, "is_admin": True,
        "setup_required": False,
    }
    assert c.post("/api/auth/login", json={"username": "a", "password": "b"}).status_code == 400


# --------------------------------------------------------------------------- #
# First-run setup, login, logout
# --------------------------------------------------------------------------- #
def test_first_run_setup_flow(client, auth_settings):
    assert client.get("/api/auth/status").json() == {
        "auth_enabled": True, "authenticated": False, "username": None, "is_admin": False,
        "setup_required": True,
    }
    r = setup_account(client)
    assert r.json() == {"username": "alice"}
    cookie = r.headers["set-cookie"]
    assert f"{SESSION_COOKIE}=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Path=/" in cookie and "Max-Age=" in cookie

    assert client.get("/api/auth/status").json()["username"] == "alice"
    assert client.get("/api/downloads").status_code == 200
    assert client.post("/api/downloads", json={"url": VIDEO_URL}).status_code == 201
    assert client.get("/", follow_redirects=False).status_code == 200

    # Setup closes once an account exists.
    r = client.post("/api/auth/setup", json={"username": "mallory", "password": PASSWORD})
    assert r.status_code == 409
    assert [row[0] for row in db_rows(auth_settings, "SELECT username FROM users")] == ["alice"]


@pytest.mark.parametrize("username,password", [("alice", "short"), ("bad name!", PASSWORD), ("-x", PASSWORD)])
def test_setup_validates_input(client, username, password):
    r = client.post("/api/auth/setup", json={"username": username, "password": password})
    assert r.status_code == 422
    assert client.get("/api/auth/status").json()["setup_required"] is True


def test_password_hashes_and_session_digests_are_stored_not_secrets(client, auth_settings):
    r = setup_account(client)
    token = r.cookies[SESSION_COOKIE]
    (stored_hash,) = db_rows(auth_settings, "SELECT password_hash FROM users")[0]
    assert stored_hash.startswith("scrypt$") and PASSWORD not in stored_hash
    assert passwords.verify_password(PASSWORD, stored_hash)
    sessions = [row[0] for row in db_rows(auth_settings, "SELECT token_hash FROM sessions")]
    assert sessions == [hash_token(token)] and token not in sessions
    # The raw database file never contains the password.
    assert PASSWORD.encode() not in auth_settings.db_path.read_bytes()


def test_login_logout(make_app_client):
    admin = make_app_client()
    setup_account(admin)

    c = make_app_client()
    r = c.post("/api/auth/login", json={"username": "alice", "password": "wrong password"})
    assert r.status_code == 401 and r.json()["detail"] == "Invalid username or password"
    r = c.post("/api/auth/login", json={"username": "nobody", "password": PASSWORD})
    assert r.status_code == 401 and r.json()["detail"] == "Invalid username or password"

    r = c.post("/api/auth/login", json={"username": "ALICE", "password": PASSWORD})  # case-insensitive
    assert r.status_code == 200 and r.json() == {"username": "alice"}
    token = c.cookies[SESSION_COOKIE]
    assert c.get("/api/downloads").status_code == 200

    r = c.post("/api/auth/logout")
    assert r.status_code == 204
    assert c.get("/api/downloads").status_code == 401
    # The token is revoked server-side, not just deleted from the browser.
    replay = make_app_client()
    replay.cookies.set(SESSION_COOKIE, token)
    assert replay.get("/api/downloads").status_code == 401


def test_login_replaces_previous_session(make_app_client, auth_settings):
    c = make_app_client()
    setup_account(c)
    first = c.cookies[SESSION_COOKIE]
    c.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert c.cookies[SESSION_COOKIE] != first
    assert [r[0] for r in db_rows(auth_settings, "SELECT token_hash FROM sessions")] == [
        hash_token(c.cookies[SESSION_COOKIE])
    ]


def test_forged_and_expired_sessions_rejected(make_app_client, auth_settings):
    c = make_app_client()
    setup_account(c)
    forged = make_app_client()
    forged.cookies.set(SESSION_COOKIE, "x" * 43)
    assert forged.get("/api/downloads").status_code == 401
    with sqlite3.connect(auth_settings.db_path) as conn:
        conn.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert c.get("/api/downloads").status_code == 401


def test_secure_cookie_option(make_app_client, auth_settings):
    c = make_app_client(replace(auth_settings, cookie_secure=True))
    assert "Secure" in setup_account(c).headers["set-cookie"]


def test_http_basic_auth_for_scripts(make_app_client):
    setup_account(make_app_client())
    c = make_app_client()
    assert c.get("/api/downloads", auth=("alice", PASSWORD)).status_code == 200
    assert c.get("/api/downloads", auth=("alice", "nope-nope")).status_code == 401
    assert c.get("/api/downloads", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert c.get("/api/downloads", headers={"Authorization": "Bearer abc"}).status_code == 401
    raw = base64.b64encode(b"no-colon").decode()
    assert c.get("/api/downloads", headers={"Authorization": f"Basic {raw}"}).status_code == 401


def test_failed_logins_are_throttled(make_app_client):
    setup_account(make_app_client())
    c = make_app_client()
    for _ in range(10):
        assert c.post("/api/auth/login", json={"username": "alice", "password": "wrong-pass"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0
    # Basic auth shares the same limit.
    assert c.get("/api/downloads", auth=("alice", PASSWORD)).status_code == 429


def test_throttle_window_expires():
    now = [0.0]
    throttle = LoginThrottle(max_failures=3, window=60, clock=lambda: now[0])
    for _ in range(3):
        throttle.failure("ip:1")
    assert throttle.retry_after("ip:1") == 61
    assert throttle.retry_after("ip:2") == 0
    now[0] = 61
    assert throttle.retry_after("ip:1") == 0
    throttle.failure("ip:1")
    throttle.success("ip:1")
    assert throttle.retry_after("ip:1") == 0


def test_change_password(make_app_client):
    c = make_app_client()
    setup_account(c)
    other = make_app_client()
    other.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert other.get("/api/downloads").status_code == 200

    r = c.post("/api/auth/password", json={"current_password": "wrong-one", "new_password": "new password 1"})
    assert r.status_code == 403
    r = c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "short"})
    assert r.status_code == 422
    r = c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "new password 1"})
    assert r.status_code == 204

    assert c.get("/api/downloads").status_code == 200       # this session stays
    assert other.get("/api/downloads").status_code == 401   # others are signed out
    fresh = make_app_client()
    assert fresh.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 401
    assert fresh.post("/api/auth/login", json={"username": "alice", "password": "new password 1"}).status_code == 200


# --------------------------------------------------------------------------- #
# Persistence and bootstrap
# --------------------------------------------------------------------------- #
def test_accounts_and_sessions_survive_restart(auth_settings):
    from main import create_app

    with TestClient(create_app(auth_settings, FakeDownloader())) as c:
        setup_account(c)
        token = c.cookies[SESSION_COOKIE]
        c.post("/api/downloads", json={"url": VIDEO_URL})

    with TestClient(create_app(auth_settings, FakeDownloader())) as c:
        assert c.get("/api/auth/status").json()["setup_required"] is False
        c.cookies.set(SESSION_COOKIE, token)
        assert c.get("/api/downloads").json()["total"] == 1

    with TestClient(create_app(auth_settings, FakeDownloader())) as c:
        assert c.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200


def test_users_share_the_job_database(client, auth_settings):
    setup_account(client)
    tables = {r[0] for r in db_rows(auth_settings, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"jobs", "users", "sessions"} <= tables
    assert auth_settings.db_path.stat().st_mode & 0o077 == 0  # not world/group readable


def test_admin_bootstrap_from_settings(make_app_client, auth_settings):
    s = replace(auth_settings, admin_username="admin", admin_password=PASSWORD)
    c = make_app_client(s)
    assert c.get("/api/auth/status").json()["setup_required"] is False
    assert c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200


def test_admin_bootstrap_syncs_password_from_env(auth_settings):
    """Changing ADMIN_PASSWORD in .env and restarting must take effect."""
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    _, token = svc.login("admin", PASSWORD)
    svc.close()
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password="another password"))
    svc.open()
    try:
        assert svc.authenticate("admin", "another password").username == "admin"
        with pytest.raises(AuthError):
            svc.authenticate("admin", PASSWORD)
        assert svc.session_user(token) is None  # old sessions signed out
    finally:
        svc.close()


def test_admin_bootstrap_takes_over_account_created_in_ui(make_app_client, auth_settings):
    c = make_app_client()
    setup_account(c, username="admin", password="typed in the web UI")
    c.__exit__(None, None, None)
    c = make_app_client(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    assert c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200


def test_admin_bootstrap_keeps_matching_password(auth_settings):
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    _, token = svc.login("admin", PASSWORD)
    svc.close()
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    try:
        assert svc.session_user(token) is not None  # unchanged password: sessions kept
    finally:
        svc.close()


def test_admin_without_password_leaves_existing_account(auth_settings):
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=PASSWORD))
    svc.open()
    svc.close()
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password=None))
    svc.open()
    try:
        assert svc.authenticate("admin", PASSWORD).username == "admin"
    finally:
        svc.close()


def test_admin_bootstrap_rejects_weak_password(auth_settings):
    svc = AuthService(replace(auth_settings, admin_username="admin", admin_password="weak"))
    with pytest.raises(passwords.PasswordPolicyError):
        svc.open()
    svc.close()


def test_unavailable_database_fails_closed(make_app_client, auth_settings, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    c = make_app_client(replace(auth_settings, database_path=blocker / "db.sqlite"))
    assert c.get("/api/downloads").status_code == 503
    assert c.post("/api/auth/login", json={"username": "a", "password": "b"}).status_code == 503
    assert c.get("/api/health").status_code == 200


def test_rehash_on_login_after_cost_increase(make_app_client, auth_settings, monkeypatch):
    c = make_app_client()
    setup_account(c)
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**11)
    assert c.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200
    (stored,) = db_rows(auth_settings, "SELECT password_hash FROM users")[0]
    assert stored.startswith(f"scrypt${2**11}$")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def test_settings_from_env(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("from-a-secret-file\n")
    s = Settings.from_env({"ADMIN_USERNAME": "admin", "ADMIN_PASSWORD_FILE": str(secret),
                           "SESSION_TTL_HOURS": "12", "COOKIE_SECURE": "true"})
    assert s.auth_enabled is True
    assert (s.admin_username, s.admin_password) == ("admin", "from-a-secret-file")
    assert s.session_ttl_hours == 12 and s.cookie_secure is True
    assert "from-a-secret-file" not in repr(s)
    assert Settings.from_env({"AUTH_ENABLED": "false"}).auth_enabled is False

    with pytest.raises(ValueError, match="ADMIN_USERNAME"):
        Settings.from_env({"ADMIN_PASSWORD": "x"})
    crlf = Settings.from_env({"ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "pass word 1\r"})
    assert crlf.admin_password == "pass word 1"
    with pytest.raises(ValueError, match="ADMIN_PASSWORD_FILE"):
        Settings.from_env({"ADMIN_USERNAME": "a", "ADMIN_PASSWORD_FILE": str(tmp_path / "missing")})
    with pytest.raises(ValueError, match="SESSION_TTL_HOURS"):
        Settings.from_env({"SESSION_TTL_HOURS": "0"})


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def test_manage_users_cli(auth_settings, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{auth_settings.db_path}")

    def run(*args, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = manage_users.main(list(args))
        out = capsys.readouterr()
        return code, out.out + out.err

    assert run("list") == (0, "No accounts.\n")
    assert run("add", "bob", "--password-stdin", stdin=PASSWORD + "\n")[0] == 0
    assert run("add", "bob", "--password-stdin", stdin=PASSWORD + "\n")[0] == 1
    assert run("add", "carol", "--password-stdin", stdin="short\n")[0] == 1
    code, out = run("list")
    assert code == 0 and out.startswith("bob\t")

    with UserRepository(auth_settings.db_path) as repo:
        user = repo.get_user("bob")
        assert passwords.verify_password(PASSWORD, user.password_hash)
        repo.create_session(user.id, "tok", __import__("datetime").datetime(2999, 1, 1).astimezone())

    assert run("passwd", "bob", "--password-stdin", stdin="another password\n")[0] == 0
    with UserRepository(auth_settings.db_path) as repo:
        assert passwords.verify_password("another password", repo.get_user("bob").password_hash)
        assert repo.get_session_user("tok") is None  # signed out
    assert run("passwd", "nobody", "--password-stdin", stdin=PASSWORD + "\n")[0] == 1

    assert run("delete", "bob")[0] == 0
    assert run("delete", "bob")[0] == 1
    assert run("list") == (0, "No accounts.\n")


# --------------------------------------------------------------------------- #
# Credentials never in the URL
# --------------------------------------------------------------------------- #
def test_login_form_posts_credentials_in_the_body():
    from main import STATIC_DIR

    html = (STATIC_DIR / "login.html").read_text()
    assert '<form id="login-form" class="auth-form" method="post" action="login"' in html


@pytest.mark.parametrize("path", ["/login", "/"])
def test_credentials_in_query_are_stripped(client, path):
    r = client.get(f"{path}?username=alice&password=hunter22&url=https%3A%2F%2Fyoutu.be%2Fx",
                   follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert "hunter22" not in location and "password" not in location and "alice" not in location
    assert "url=https" in location
    assert r.headers["referrer-policy"] == "no-referrer"


def test_unauthenticated_redirect_drops_credentials(make_app_client):
    c = make_app_client()
    setup_account(c)
    c.post("/api/auth/logout")
    c.cookies.clear()
    r = c.get("/docs?password=hunter22", follow_redirects=False)
    assert r.status_code == 303 and "hunter22" not in r.headers["location"]


def test_native_form_submit_logs_in(client):
    setup_account(client)
    client.post("/api/auth/logout")
    client.cookies.clear()
    r = client.post("/login", data={"username": "alice", "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "./"
    assert SESSION_COOKIE in r.cookies
    assert PASSWORD not in r.headers["location"]


def test_native_form_submit_wrong_password(client):
    setup_account(client)
    client.cookies.clear()
    r = client.post("/login", data={"username": "alice", "password": "wrong password"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "login?error=invalid"
    assert SESSION_COOKIE not in r.cookies
