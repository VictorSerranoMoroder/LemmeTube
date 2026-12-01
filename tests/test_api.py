from __future__ import annotations

import threading

from .conftest import VIDEO_URL, FakeDownloader, wait_for
from services.downloader import DownloaderError


def wait_status(client, job_id, status):
    wait_for(lambda: client.get(f"/api/downloads/{job_id}").json()["status"] == status)


def test_health(make_client):
    client = make_client(FakeDownloader())
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["dependencies"]["ffmpeg"] and body["dependencies"]["nodejs"]
    assert body["dependencies"]["yt_dlp_version"]
    assert body["max_concurrent_downloads"] == 2
    assert body["download_dir_writable"] is True


def test_health_degraded_without_dependencies(make_client, monkeypatch):
    dl = FakeDownloader()
    dl.ffmpeg_path = None
    monkeypatch.setattr("api.downloads.shutil.which", lambda name: None)
    body = make_client(dl).get("/api/health").json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["ffmpeg"] is False


def test_full_download_flow(make_client):
    client = make_client(FakeDownloader(title="Never Gonna Give You Up"))
    r = client.post("/api/downloads", json={"url": VIDEO_URL})
    assert r.status_code == 201
    job = r.json()
    assert job["url"] == VIDEO_URL
    assert job["status"] in ("pending", "downloading", "completed")

    wait_status(client, job["id"], "completed")
    detail = client.get(f"/api/downloads/{job['id']}").json()
    assert detail["progress"] == 100.0
    assert detail["title"] == "Never Gonna Give You Up"
    assert detail["filename"] == "Never Gonna Give You Up.mp4"

    listing = client.get("/api/downloads").json()
    assert listing["total"] == 1 and listing["downloads"][0]["id"] == job["id"]

    f = client.get(f"/api/downloads/{job['id']}/file")
    assert f.status_code == 200
    assert f.content == b"fake-mp4-data"
    assert f.headers["content-type"] == "video/mp4"
    assert f.headers["content-disposition"].startswith("attachment")
    assert "Never Gonna Give You Up.mp4" in f.headers["content-disposition"].replace("%20", " ")

    d = client.delete(f"/api/downloads/{job['id']}")
    assert d.status_code == 200
    assert d.json() == {"id": job["id"], "action": "deleted", "job": None}
    assert client.get(f"/api/downloads/{job['id']}").status_code == 404
    assert client.get(f"/api/downloads/{job['id']}/file").status_code == 404


def test_unicode_filename_header(make_client):
    client = make_client(FakeDownloader(title="Café ☕ 日本"))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "completed")
    f = client.get(f"/api/downloads/{job['id']}/file")
    assert f.status_code == 200
    assert "filename*=utf-8''" in f.headers["content-disposition"]


def test_progress_visible_through_api(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    try:
        job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
        wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["progress"] == 42.0)
        body = client.get(f"/api/downloads/{job['id']}").json()
        assert body["status"] == "downloading"
        assert body["speed"] == 1024.0 and body["eta"] == 3
        assert body["started_at"] is not None
        # File not available while downloading.
        r = client.get(f"/api/downloads/{job['id']}/file")
        assert r.status_code == 409
    finally:
        gate.set()


def test_cancel_through_api(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    try:
        job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
        wait_status(client, job["id"], "downloading")
        r = client.delete(f"/api/downloads/{job['id']}")
        assert r.status_code == 200
        assert r.json()["action"] == "cancelled"
        assert r.json()["job"]["status"] == "cancelled"
        assert client.get(f"/api/downloads/{job['id']}/file").status_code == 409
    finally:
        gate.set()


def test_failed_download_through_api(make_client):
    client = make_client(FakeDownloader(error=DownloaderError("This video is private.")))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "failed")
    body = client.get(f"/api/downloads/{job['id']}").json()
    assert body["error"] == "This video is private."
    r = client.get(f"/api/downloads/{job['id']}/file")
    assert r.status_code == 409
    assert "failed" in r.json()["detail"]


def test_invalid_url_rejected(make_client):
    client = make_client(FakeDownloader())
    for url in ["https://vimeo.com/123", "not-a-url", "https://www.youtube.com/playlist?list=PL1"]:
        r = client.post("/api/downloads", json={"url": url})
        assert r.status_code == 422, url
        assert isinstance(r.json()["detail"], str)
    assert client.get("/api/downloads").json()["total"] == 0


def test_malformed_body_rejected(make_client):
    client = make_client(FakeDownloader())
    assert client.post("/api/downloads", json={}).status_code == 422
    assert client.post("/api/downloads", json={"url": 123}).status_code == 422
    assert client.post("/api/downloads", content=b"garbage",
                       headers={"content-type": "application/json"}).status_code == 422
    # Arbitrary extra (yt-dlp-like) options are ignored, never forwarded.
    r = client.post("/api/downloads", json={"url": VIDEO_URL, "exec": "rm -rf /", "format": "x"})
    assert r.status_code == 201


def test_unknown_ids_return_404(make_client):
    client = make_client(FakeDownloader())
    for path in ["/api/downloads/nope", "/api/downloads/" + "0" * 32,
                 "/api/downloads/..%2F..%2Fetc%2Fpasswd/file"]:
        assert client.get(path).status_code == 404, path
    assert client.delete("/api/downloads/nope").status_code == 404


def test_health_degraded_with_unsupported_node(make_client):
    dl = FakeDownloader()
    dl.node_supported = lambda: False
    body = make_client(dl).get("/api/health").json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["nodejs"] is False
