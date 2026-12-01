"""HTTP hardening, input validation and filesystem safety."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from core.security import CONTENT_SECURITY_POLICY, host_allowed, is_private_client
from core.validation import InvalidURLError, normalize_youtube_url, safe_filename

from .conftest import VIDEO_URL, FakeDownloader, wait_for


@pytest.fixture
def client(make_client):
    return make_client(FakeDownloader())


def make_app_client(settings, *, client_addr=("127.0.0.1", 5000), **overrides) -> TestClient:
    from main import create_app

    c = TestClient(create_app(replace(settings, **overrides), FakeDownloader()), client=client_addr)
    c.__enter__()
    return c


# --------------------------------------------------------------------------- #
# Response headers / errors / methods
# --------------------------------------------------------------------------- #
def test_security_headers_on_pages_and_api(client):
    for path in ("/", "/api/health", "/static/js/app.js", "/api/downloads/nope"):
        r = client.get(path)
        assert r.headers["x-content-type-options"] == "nosniff", path
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert "access-control-allow-origin" not in r.headers  # no CORS


def test_docs_still_work_without_csp(client):
    r = client.get("/docs")
    assert r.status_code == 200
    assert "content-security-policy" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


def test_cors_preflight_not_granted(client):
    r = client.options(
        "/api/downloads",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in r.headers
    assert r.status_code in (403, 405)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "TRACE"])
def test_unsupported_methods_rejected(client, method):
    r = client.request(method, "/api/downloads")
    assert r.status_code == 405


def test_internal_errors_are_not_leaked(settings, monkeypatch):
    from main import create_app

    app = create_app(settings, FakeDownloader())
    with TestClient(app, raise_server_exceptions=False) as c:
        def boom():
            raise RuntimeError("secret /internal/path details")

        monkeypatch.setattr(app.state.manager, "list_jobs", boom)
        r = c.get("/api/downloads")
        assert r.status_code == 500
        assert r.json() == {"detail": "Internal server error"}
        assert "secret" not in r.text


def test_health_does_not_expose_paths(client, settings):
    text = client.get("/api/health").text
    assert str(settings.download_dir) not in text
    assert "/tmp" not in text and ".db" not in text


def test_job_responses_do_not_expose_paths(client, settings):
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "completed")
    text = client.get("/api/downloads").text
    assert str(settings.download_dir) not in text and "file_path" not in text


# --------------------------------------------------------------------------- #
# Cross-site requests and exposure protection
# --------------------------------------------------------------------------- #
def test_cross_site_post_rejected(client):
    r = client.post("/api/downloads", json={"url": VIDEO_URL}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/downloads", json={"url": VIDEO_URL}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/api/downloads", json={"url": VIDEO_URL}, headers={"Origin": "null"})
    assert r.status_code == 403
    assert client.get("/api/downloads").json()["total"] == 0


def test_same_origin_post_allowed(client):
    r = client.post("/api/downloads", json={"url": VIDEO_URL},
                    headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 201


def test_cross_site_delete_rejected(client):
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    r = client.delete(f"/api/downloads/{job['id']}", headers={"Origin": "http://192.168.1.66:3000"})
    assert r.status_code == 403
    assert client.get(f"/api/downloads/{job['id']}").status_code == 200


def test_text_plain_post_is_not_accepted(client):
    """A cross-site form/no-cors POST cannot smuggle a JSON body."""
    r = client.post("/api/downloads", content=f'{{"url": "{VIDEO_URL}"}}',
                    headers={"Content-Type": "text/plain"})
    assert r.status_code == 422
    assert client.get("/api/downloads").json()["total"] == 0


@pytest.mark.parametrize(
    "host, private",
    [
        ("127.0.0.1", True), ("10.1.2.3", True), ("192.168.0.5", True), ("172.20.0.1", True),
        ("100.101.102.103", True), ("::1", True), ("fd00::1", True), ("fe80::1%eth0", True),
        ("::ffff:192.168.1.2", True), ("testclient", True), (None, True),
        ("8.8.8.8", False), ("2001:4860:4860::8888", False), ("::ffff:8.8.8.8", False),
    ],
)
def test_private_client_detection(host, private):
    assert is_private_client(host) is private


def test_public_clients_rejected_by_default(settings):
    c = make_app_client(settings, client_addr=("8.8.4.4", 4000))
    try:
        r = c.get("/api/downloads")
        assert r.status_code == 403
        assert "local network" in r.json()["detail"]
        assert c.get("/").status_code == 403
    finally:
        c.__exit__(None, None, None)


def test_private_and_opt_in_public_clients_allowed(settings):
    c = make_app_client(settings, client_addr=("192.168.1.20", 4000))
    try:
        assert c.get("/api/downloads").status_code == 200
    finally:
        c.__exit__(None, None, None)
    c = make_app_client(settings, client_addr=("8.8.4.4", 4000), allow_public_clients=True)
    try:
        assert c.get("/api/downloads").status_code == 200
    finally:
        c.__exit__(None, None, None)


def test_trusted_hosts(settings):
    c = make_app_client(settings, trusted_hosts=("nas.lan", "*.home.arpa"))
    try:
        assert c.get("/api/health", headers={"Host": "nas.lan:8000"}).status_code == 200
        assert c.get("/api/health", headers={"Host": "tv.home.arpa"}).status_code == 200
        assert c.get("/api/health", headers={"Host": "attacker.example"}).status_code == 400
    finally:
        c.__exit__(None, None, None)


def test_host_allowed_helper():
    assert host_allowed("[::1]:8000", ("::1",))
    assert host_allowed("anything", ("*",))
    assert not host_allowed("evilnas.lan", ("nas.lan",))


# --------------------------------------------------------------------------- #
# Input validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "ftp://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ",
        "https://evil.example/?u=https://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://user:pass@youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com:8443/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ\n--exec",
        "https://www.youtube.com/watch?v=" + "a" * 3000,
        "",
        "   ",
    ],
)
def test_invalid_urls_rejected(client, url):
    with pytest.raises(InvalidURLError):
        normalize_youtube_url(url)
    r = client.post("/api/downloads", json={"url": url})
    assert r.status_code == 422


def test_url_length_limited_by_schema(client):
    r = client.post("/api/downloads", json={"url": "https://youtu.be/" + "a" * 5000})
    assert r.status_code == 422


def test_yt_dlp_options_cannot_be_injected(client, make_client):
    dl = FakeDownloader()
    c = make_client(dl)
    r = c.post("/api/downloads", json={
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1&exec=rm",
        "format": "worst", "outtmpl": "/etc/%(id)s", "exec": "touch /tmp/pwned",
    })
    assert r.status_code == 201
    wait_for(lambda: dl.calls)
    assert dl.calls == [VIDEO_URL]  # canonical URL only, nothing else forwarded


# --------------------------------------------------------------------------- #
# Filesystem safety
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "path",
    [
        "/api/downloads/..%2F..%2Fetc%2Fpasswd",
        "/api/downloads/..%2F..%2Fetc%2Fpasswd/file",
        "/api/downloads/..%2F..%2Fetc%2Fpasswd/stream",
        "/api/downloads/%2e%2e/file",
        "/api/downloads/" + "a" * 31 + "%2F/file",
        "/api/downloads/.tmp/file",
        "/static/..%2F..%2Fcore%2Fconfig.py",
        "/static/../../../etc/passwd",
    ],
)
def test_path_traversal_attempts(client, path):
    assert client.get(path).status_code in (404, 405), path


def test_delete_with_traversal_id_rejected(client, settings):
    victim = settings.download_dir / "precious.mp4"
    victim.write_bytes(b"keep")
    for job_id in ("..", "..%2F..", ".tmp", "%2e%2e%2fprecious.mp4"):
        assert client.delete(f"/api/downloads/{job_id}").status_code in (404, 405)
    assert victim.read_bytes() == b"keep"


def test_remote_filenames_never_trusted(make_client, settings):
    client = make_client(FakeDownloader(title="../../../../etc/cron.d/evil", ext="sh;rm"))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] in ("completed", "failed"))
    body = client.get(f"/api/downloads/{job['id']}").json()
    if body["status"] == "completed":
        assert "/" not in body["filename"] and ".." not in body["filename"]
        files = list((settings.download_dir / job["id"]).iterdir())
        assert len(files) == 1 and files[0].parent == settings.download_dir / job["id"]
    assert not (settings.download_dir.parent / "etc").exists()


def test_symlinked_file_outside_job_dir_is_not_served(make_client, settings, tmp_path):
    client = make_client(FakeDownloader())
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "completed")
    manager = client.app.state.manager
    path, _ = manager.get_file(job["id"])
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    path.unlink()
    path.symlink_to(secret)
    assert client.get(f"/api/downloads/{job['id']}/file").status_code == 409
    assert client.get(f"/api/downloads/{job['id']}/stream").status_code == 409


@pytest.mark.parametrize("name", ["../x", "a/b\\c", "CON", "..", "\x00evil", "   "])
def test_safe_filename_variants(name):
    out = safe_filename(name)
    assert "/" not in out and "\\" not in out and "\x00" not in out and ".." not in out
    assert out


def test_files_created_with_private_permissions(make_client, settings):
    import os
    import stat

    client = make_client(FakeDownloader())
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "completed")
    # Directories are owned by the service user and not world-writable.
    for d in (settings.download_dir, settings.download_dir / job["id"]):
        mode = os.stat(d).st_mode
        assert not mode & stat.S_IWOTH, d
    assert not os.stat(settings.db_path).st_mode & stat.S_IWOTH
