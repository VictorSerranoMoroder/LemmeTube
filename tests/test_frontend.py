"""Frontend serving, SSE endpoint and frontend-facing API behaviour."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from .conftest import VIDEO_URL, FakeDownloader, wait_for
from services.downloader import DownloaderError

ROOT = Path(__file__).resolve().parent.parent


def wait_status(client, job_id, status):
    wait_for(lambda: client.get(f"/api/downloads/{job_id}").json()["status"] == status)


def read_events(client, job_id, *, timeout: float = 10.0) -> list[tuple[str, dict]]:
    """Consume an SSE stream until the server closes it; return (event, data) pairs."""
    events: list[tuple[str, dict]] = []
    with client.stream("GET", f"/api/downloads/{job_id}/events", timeout=timeout) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        name = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                events.append((name, json.loads(line[len("data: "):])))
    return events


# --------------------------------------------------------------------------- #
# Static frontend
# --------------------------------------------------------------------------- #
def test_root_serves_dashboard(make_client):
    client = make_client(FakeDownloader())
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert "<title>YouTube Downloader</title>" in html
    for element_id in ("download-form", "url-input", "active-list", "completed-list", "failed-list",
                       "server-status", "active-downloads", "confirm-dialog", "player-dialog"):
        assert f'id="{element_id}"' in html, element_id
    # Assets are referenced relatively so the app also works behind a path prefix.
    assert 'src="static/js/app.js"' in html
    assert 'href="static/css/style.css"' in html


@pytest.mark.parametrize(
    "path, content_type",
    [
        ("/static/css/style.css", "text/css"),
        ("/static/js/app.js", "javascript"),
        ("/static/js/api.js", "javascript"),
        ("/static/js/downloads.js", "javascript"),
        ("/static/js/player.js", "javascript"),
        ("/static/js/users.js", "javascript"),
        ("/static/favicon.svg", "image/svg+xml"),
        ("/static/manifest.webmanifest", "application/manifest+json"),
        ("/static/icons/icon-192.png", "image/png"),
        ("/static/icons/icon-512.png", "image/png"),
        ("/static/icons/icon-maskable-512.png", "image/png"),
        ("/static/icons/apple-touch-icon.png", "image/png"),
    ],
)
def test_static_assets_served(make_client, path, content_type):
    r = make_client(FakeDownloader()).get(path)
    assert r.status_code == 200
    assert content_type in r.headers["content-type"]


def test_dashboard_is_phone_ready(make_client):
    html = make_client(FakeDownloader()).get("/").text
    assert "viewport-fit=cover" in html
    assert 'rel="manifest" href="static/manifest.webmanifest"' in html
    assert 'rel="apple-touch-icon"' in html
    # Player: inline video on iOS plus an audio element for screen-off playback.
    assert "playsinline" in html
    assert 'class="player-audio"' in html
    assert "data-player-audio" in html


def test_dashboard_has_how_to_use_guide(make_client):
    html = make_client(FakeDownloader()).get("/").text
    # Reachable from the header button and the footer link, in a modal dialog.
    assert 'id="help-button"' in html and 'aria-controls="help-dialog"' in html
    assert 'id="help-link"' in html
    assert '<dialog id="help-dialog"' in html
    assert "How to use LemmeTube" in html
    for section in ("help-download", "help-watch", "help-manage", "help-install", "help-share", "help-tips"):
        assert f'id="{section}"' in html, section
        assert f'href="#{section}"' in html, section  # table of contents entry
    # Installation steps for each platform.
    for text in ("Android (Chrome)", "iPhone and iPad (Safari)", "Add to Home Screen", "Install app",
                 "Computer (Chrome, Edge)", "HTTPS"):
        assert text in html, text
    js = (ROOT / "src/static/js/app.js").read_text()
    assert 'setupHelp($("#help-dialog")' in js


def test_manifest_supports_install_and_share_target(make_client):
    client = make_client(FakeDownloader())
    manifest = client.get("/static/manifest.webmanifest").json()
    assert manifest["display"] == "standalone"
    # URLs resolve relative to /static/, so "../" is the dashboard (works behind a prefix).
    assert manifest["start_url"] == "../"
    assert manifest["share_target"]["action"] == "../"
    assert manifest["share_target"]["method"] == "GET"
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for icon in manifest["icons"]:
        assert client.get(f"/static/{icon['src']}").status_code == 200, icon["src"]
    # The share target lands on the dashboard with query parameters.
    assert client.get("/?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ").status_code == 200


def test_static_does_not_escape_directory(make_client):
    client = make_client(FakeDownloader())
    for path in ["/static/../main.py", "/static/%2e%2e/main.py", "/static/missing.js"]:
        assert client.get(path).status_code == 404, path


def test_api_routes_unaffected_by_static_mount(make_client):
    client = make_client(FakeDownloader())
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/downloads").json() == {"downloads": [], "total": 0}
    assert client.get("/docs").status_code == 200


def test_frontend_uses_sse_not_polling():
    js = (ROOT / "src/static/js/api.js").read_text()
    assert "EventSource" in js and "/events" in js
    assert "localhost:8000" not in "".join(p.read_text() for p in (ROOT / "src/static/js").glob("*.js"))


# --------------------------------------------------------------------------- #
# Server-Sent Events
# --------------------------------------------------------------------------- #
def test_events_for_completed_job_send_snapshot_and_close(make_client):
    client = make_client(FakeDownloader(title="Done"))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "completed")
    events = read_events(client, job["id"])
    assert len(events) == 1
    name, data = events[0]
    assert name == "job"
    assert data["status"] == "completed" and data["progress"] == 100.0 and data["title"] == "Done"


def test_events_stream_progress_until_completion(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["progress"] == 42.0)
    timer = threading.Timer(0.5, gate.set)
    timer.start()
    try:
        events = read_events(client, job["id"])
    finally:
        gate.set()
        timer.cancel()
    statuses = [data["status"] for _, data in events]
    assert all(name == "job" for name, _ in events)
    assert statuses[0] == "downloading"
    assert events[0][1]["progress"] == 42.0 and events[0][1]["speed"] == 1024.0
    assert statuses[-1] == "completed"
    assert events[-1][1]["file_size"] == len(b"fake-mp4-data")


def test_events_report_failure(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate, error=DownloaderError("This video is private.")))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "downloading")
    timer = threading.Timer(0.3, gate.set)
    timer.start()
    try:
        events = read_events(client, job["id"])
    finally:
        gate.set()
    assert events[-1][1]["status"] == "failed"
    assert events[-1][1]["error"] == "This video is private."


def test_events_report_cancellation(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    try:
        job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
        wait_status(client, job["id"], "downloading")
        timer = threading.Timer(0.3, lambda: client.delete(f"/api/downloads/{job['id']}"))
        timer.start()
        events = read_events(client, job["id"])
        timer.join()
    finally:
        gate.set()
    assert events[0][1]["status"] == "downloading"
    assert events[-1][1]["status"] == "cancelled"


def test_events_multiple_concurrent_streams(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    ids = [client.post("/api/downloads", json={"url": VIDEO_URL}).json()["id"] for _ in range(2)]
    for job_id in ids:
        wait_status(client, job_id, "downloading")
    results: dict[str, list] = {}

    def consume(job_id):
        results[job_id] = read_events(client, job_id)

    threads = [threading.Thread(target=consume, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    threading.Timer(0.5, gate.set).start()
    for t in threads:
        t.join(10)
    gate.set()
    for job_id in ids:
        assert results[job_id][-1][1]["status"] == "completed"
        assert all(data["id"] == job_id for _, data in results[job_id])


def test_events_heartbeat(make_client, monkeypatch):
    monkeypatch.setattr("api.downloads.SSE_HEARTBEAT_SECONDS", 0.05)
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["progress"] == 42.0)
    timer = threading.Timer(0.4, gate.set)
    timer.start()
    try:
        with client.stream("GET", f"/api/downloads/{job['id']}/events") as r:
            body = "".join(r.iter_text())
    finally:
        gate.set()
    assert body.startswith("retry: ")
    assert ": keep-alive" in body


def test_events_unknown_job_404(make_client):
    client = make_client(FakeDownloader())
    assert client.get("/api/downloads/" + "0" * 32 + "/events").status_code == 404
    assert client.get("/api/downloads/nope/events").status_code == 404


def test_events_listener_removed_after_stream(make_client):
    client = make_client(FakeDownloader())
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "completed")
    read_events(client, job["id"])
    manager = client.app.state.manager
    assert manager._listeners == {}


# --------------------------------------------------------------------------- #
# Frontend-facing API additions
# --------------------------------------------------------------------------- #
def test_file_head_request(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "downloading")
    assert client.head(f"/api/downloads/{job['id']}/file").status_code == 409
    gate.set()
    wait_status(client, job["id"], "completed")
    r = client.head(f"/api/downloads/{job['id']}/file")
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.content == b""
    assert client.head("/api/downloads/" + "0" * 32 + "/file").status_code == 404


def test_file_missing_on_disk_reports_409(make_client, settings):
    client = make_client(FakeDownloader())
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_status(client, job["id"], "completed")
    shutil.rmtree(settings.download_dir / job["id"])
    assert client.head(f"/api/downloads/{job['id']}/file").status_code == 409
    r = client.get(f"/api/downloads/{job['id']}/file")
    assert r.status_code == 409 and "no longer available" in r.json()["detail"]


def test_full_ui_flow_against_real_api(make_client):
    """The sequence of calls the dashboard performs, against the real app."""
    client = make_client(FakeDownloader(title="UI Flow"))
    assert client.get("/").status_code == 200
    assert client.get("/api/downloads").json()["total"] == 0
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    events = read_events(client, job["id"])
    assert events[-1][1]["status"] == "completed"
    # Browser refresh: the list restores the job.
    listing = client.get("/api/downloads").json()["downloads"]
    assert [j["id"] for j in listing] == [job["id"]]
    assert client.head(f"/api/downloads/{job['id']}/file").status_code == 200
    assert client.get(f"/api/downloads/{job['id']}/file").content == b"fake-mp4-data"
    assert client.delete(f"/api/downloads/{job['id']}").json()["action"] == "deleted"
    assert client.get("/api/downloads").json()["total"] == 0


# --------------------------------------------------------------------------- #
# JavaScript unit tests (node:test, no npm dependencies)
# --------------------------------------------------------------------------- #
def _node_major() -> int | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout
        return int(out.strip().lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


@pytest.mark.skipif((_node_major() or 0) < 22, reason="Node.js >= 22 required for the frontend unit tests")
def test_javascript_unit_tests():
    tests = sorted(str(p) for p in (ROOT / "tests/js").glob("*.test.mjs"))
    result = subprocess.run(
        ["node", "--test", *tests], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --------------------------------------------------------------------------- #
# Shutdown: open event streams must not block the server from stopping
# --------------------------------------------------------------------------- #
def test_event_streams_end_on_shutdown(make_client):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    try:
        job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
        wait_status(client, job["id"], "downloading")
        streams = client.app.state.event_streams
        result: dict = {}

        def consume():
            result["events"] = read_events(client, job["id"])

        t = threading.Thread(target=consume)
        t.start()
        wait_for(lambda: len(streams) == 1)
        streams.close_all()  # what the SIGINT/SIGTERM hook does
        t.join(5)
        assert not t.is_alive(), "stream did not end on shutdown"
        assert result["events"][0][1]["status"] == "downloading"
        assert len(streams) == 0
        # New subscriptions are refused while shutting down.
        assert client.get(f"/api/downloads/{job['id']}/events").status_code == 503
    finally:
        gate.set()


def test_exit_signal_hook_chains_previous_handler():
    import signal

    from main import _on_exit_signal

    calls = []
    original = signal.getsignal(signal.SIGTERM)
    previous = lambda signum, frame: calls.append("previous")  # noqa: E731
    signal.signal(signal.SIGTERM, previous)
    try:
        restore = _on_exit_signal(lambda: calls.append("hook"))
        signal.raise_signal(signal.SIGTERM)
        assert calls == ["hook", "previous"]
        restore()
        assert signal.getsignal(signal.SIGTERM) is previous
    finally:
        signal.signal(signal.SIGTERM, original)
