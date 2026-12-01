"""Live muxing (download while playable) with real FFmpeg against a local HTTP
server, plus the ``/stream`` endpoint. No external network access."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from models.download import JobStatus
from services.downloader import (
    DownloadCancelledError,
    DownloadResult,
    DownloaderError,
    FileTooLargeError,
    LiveMuxer,
    ProgressUpdate,
    VideoMetadata,
    YtDlpDownloader,
)

from .conftest import VIDEO_URL, wait_for

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg is required")


# --------------------------------------------------------------------------- #
# Fixtures: generated media served over HTTP on 127.0.0.1
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def media(tmp_path_factory) -> dict[str, bytes]:
    root = tmp_path_factory.mktemp("media")
    video, audio = root / "v.mp4", root / "a.m4a"
    run = lambda *args: subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True)  # noqa: E731
    run("-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=25", "-c:v", "mpeg4", "-g", "25",
        "-movflags", "+faststart", str(video))
    run("-f", "lavfi", "-i", "sine=duration=4", "-c:a", "aac", "-movflags", "+faststart", str(audio))
    return {"/v.mp4": video.read_bytes(), "/a.m4a": audio.read_bytes()}


class MediaServer:
    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.delay = 0.0  # seconds per 4 KiB chunk (simulates a slow connection)
        self.requests: list[dict[str, str]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                server.requests.append({k.lower(): v for k, v in self.headers.items()})
                body = server.files.get(self.path)
                if body is None:
                    self.send_error(403 if self.path == "/forbidden" else 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for i in range(0, len(body), 4096):
                        self.wfile.write(body[i:i + 4096])
                        if server.delay:
                            time.sleep(server.delay)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(media):
    srv = MediaServer(media)
    yield srv
    srv.close()


def dash_info(server: MediaServer, **overrides) -> dict:
    info = {
        "id": "dQw4w9WgXcQ",
        "title": "Live test",
        "duration": 4,
        "ext": "mp4",
        "http_headers": {"User-Agent": "test-agent", "Bad\r\nHeader": "x"},
        "requested_formats": [
            {"format_id": "137", "url": server.url("/v.mp4"), "protocol": "http",
             "vcodec": "mp4v.20.9", "acodec": "none"},
            {"format_id": "140", "url": server.url("/a.m4a"), "protocol": "http",
             "vcodec": "none", "acodec": "mp4a.40.2"},
        ],
    }
    info.update(overrides)
    return info


def probe_streams(path: Path) -> list[str]:
    out = subprocess.run(
        [shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return sorted(line.strip() for line in out.splitlines() if line.strip())


# --------------------------------------------------------------------------- #
# LiveMuxer
# --------------------------------------------------------------------------- #
def test_supports_only_safe_inputs(server):
    assert LiveMuxer.supports(dash_info(server))
    bad_scheme = dash_info(server)
    bad_scheme["requested_formats"][0]["url"] = "file:///etc/passwd"
    assert not LiveMuxer.supports(bad_scheme)
    dash_manifest = dash_info(server)
    dash_manifest["requested_formats"][0]["protocol"] = "http_dash_segments"
    assert not LiveMuxer.supports(dash_manifest)
    webm_audio = dash_info(server)
    webm_audio["requested_formats"][1]["acodec"] = "vorbis"
    assert not LiveMuxer.supports(webm_audio)


def test_command_never_allows_local_files(server):
    cmd = LiveMuxer(FFMPEG).build_command(dash_info(server), Path("/tmp/out.mp4.part"))
    whitelist = cmd[cmd.index("-protocol_whitelist") + 1]
    assert "file" not in whitelist.split(",")
    assert "+frag_keyframe+empty_moov+default_base_moof" in cmd
    headers = cmd[cmd.index("-headers") + 1]
    assert "User-Agent: test-agent" in headers and "Bad" not in headers


def test_live_mux_produces_playable_mp4(server, tmp_path):
    updates: list[ProgressUpdate] = []
    server.delay = 0.03
    out = LiveMuxer(FFMPEG).run(dash_info(server), tmp_path, on_progress=updates.append,
                                estimated_size=120_000, duration=4)
    assert out == tmp_path / "dQw4w9WgXcQ.mp4" and out.is_file()
    assert probe_streams(out) == ["audio", "video"]
    assert not (tmp_path / "dQw4w9WgXcQ.mp4.part").exists()
    assert updates and updates[-1].stage == "processing"
    downloading = [u for u in updates if u.stage == "downloading"]
    assert downloading and downloading[0].stream_path == tmp_path / "dQw4w9WgXcQ.mp4.part"
    assert all(0 <= u.percent <= 99 for u in updates)
    # Request headers from yt-dlp are forwarded to the media server.
    assert any(r.get("user-agent") == "test-agent" for r in server.requests)


def test_partial_file_is_playable_while_downloading(server, tmp_path):
    """The growing fragmented MP4 can be decoded before FFmpeg finishes."""
    server.delay = 0.03
    seen: dict[str, Path] = {}
    checked = threading.Event()
    result: dict[str, list[str]] = {}

    def on_progress(update: ProgressUpdate) -> None:
        if update.stream_path:
            seen["path"] = update.stream_path
        path = seen.get("path")
        if path and not checked.is_set() and path.stat().st_size > 20_000:
            snapshot = tmp_path.parent / f"{tmp_path.name}-snapshot.mp4"
            snapshot.write_bytes(path.read_bytes())
            result["streams"] = probe_streams(snapshot)
            checked.set()

    LiveMuxer(FFMPEG).run(dash_info(server), tmp_path, on_progress=on_progress, duration=4)
    assert checked.is_set(), "no progress while downloading"
    assert "video" in result["streams"]


def test_live_mux_cancellation_stops_ffmpeg(server, tmp_path):
    server.delay = 0.05
    cancel = threading.Event()
    threading.Timer(0.8, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(DownloadCancelledError):
        LiveMuxer(FFMPEG).run(dash_info(server), tmp_path, should_cancel=cancel.is_set)
    assert time.monotonic() - started < 8


def test_live_mux_enforces_size_limit(server, tmp_path):
    server.delay = 0.005
    with pytest.raises(FileTooLargeError):
        LiveMuxer(FFMPEG, max_filesize=10_000).run(dash_info(server), tmp_path)


def test_live_mux_http_error_is_sanitised(server, tmp_path):
    info = dash_info(server)
    info["requested_formats"][0]["url"] = server.url("/forbidden?token=SECRET")
    with pytest.raises(DownloaderError) as exc:
        LiveMuxer(FFMPEG).run(info, tmp_path)
    assert "SECRET" not in str(exc.value) and "127.0.0.1" not in str(exc.value)


def test_live_mux_waits_for_available_at(server, tmp_path):
    """YouTube answers 403 until ``available_at`` (pre-roll ad); FFmpeg must wait."""
    info = dash_info(server)
    info["requested_formats"][1]["available_at"] = time.time() + 1.5
    updates: list[ProgressUpdate] = []

    def on_progress(update: ProgressUpdate) -> None:
        if not updates:  # the wait notice comes before any request is made
            assert server.requests == []
        updates.append(update)

    started = time.monotonic()
    out = LiveMuxer(FFMPEG).run(info, tmp_path, on_progress=on_progress, duration=4)
    assert out.is_file()
    assert time.monotonic() - started >= 1.4
    assert updates[0].percent == 0 and updates[0].eta and updates[0].eta >= 1


def test_live_mux_wait_is_cancellable(server, tmp_path):
    info = dash_info(server)
    info["requested_formats"][0]["available_at"] = time.time() + 60
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(DownloadCancelledError):
        LiveMuxer(FFMPEG).run(info, tmp_path, should_cancel=cancel.is_set)
    assert time.monotonic() - started < 3
    assert server.requests == []


def test_live_mux_ignores_past_available_at(server, tmp_path):
    info = dash_info(server)
    info["requested_formats"][0]["available_at"] = time.time() - 100
    started = time.monotonic()
    LiveMuxer(FFMPEG).run(info, tmp_path, duration=4)
    assert time.monotonic() - started < 10


class InfoOnlyYDL:
    """yt-dlp stand-in that only extracts info (the LiveMuxer downloads)."""

    def __init__(self, params, info):
        self.params, self.info = params, info
        self.processed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        return self.info

    def process_ie_result(self, info, download=True):  # pragma: no cover - must not be used
        self.processed = True
        raise AssertionError("native download should not run")


def test_downloader_uses_live_mux_when_enabled(server, tmp_path):
    info = dash_info(server)
    instances = []

    def factory(params):
        ydl = InfoOnlyYDL(params, info)
        instances.append(ydl)
        return ydl

    dl = YtDlpDownloader(ffmpeg_path=FFMPEG, node_path="/usr/bin/node", ydl_factory=factory,
                         live_stream=True, check_dependencies=False)
    result = dl.download(VIDEO_URL, tmp_path / "work")
    assert result.file_path.name == "dQw4w9WgXcQ.mp4"
    assert result.filename == "Live test.mp4"
    assert instances and not instances[0].processed


# --------------------------------------------------------------------------- #
# /stream endpoint
# --------------------------------------------------------------------------- #
class GrowingFileDownloader:
    """Writes a file in steps, announcing it as streamable like the LiveMuxer."""

    ffmpeg_path = "/usr/bin/ffmpeg"
    node_path = "/usr/bin/node"

    def __init__(self, chunks: list[bytes], step: threading.Event):
        self.chunks = chunks
        self.step = step

    def download(self, url, work_dir: Path, *, on_metadata=None, on_progress=None,
                 should_cancel=None, resolution=None) -> DownloadResult:
        work_dir.mkdir(parents=True, exist_ok=True)
        meta = VideoMetadata("dQw4w9WgXcQ", "Growing", None, 4, None)
        on_metadata(meta)
        part = work_dir / "dQw4w9WgXcQ.mp4.part"
        with open(part, "wb") as f:
            for i, chunk in enumerate(self.chunks):
                f.write(chunk)
                f.flush()
                on_progress(ProgressUpdate(10.0 * (i + 1), f.tell(), None, 100.0, 1,
                                           stream_path=part if i == 0 else None))
                while not self.step.wait(0.01):
                    if should_cancel():
                        raise DownloadCancelledError("Download cancelled")
                self.step.clear()
        final = work_dir / "dQw4w9WgXcQ.mp4"
        part.rename(final)
        return DownloadResult(final, "Growing.mp4", meta)


def test_stream_while_downloading_then_completed(make_client):
    step = threading.Event()
    chunks = [b"A" * 1000, b"B" * 1000, b"C" * 1000]
    client = make_client(GrowingFileDownloader(chunks, step))
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["streamable"])

    received = bytearray()
    with client.stream("GET", f"/api/downloads/{job['id']}/stream", timeout=10) as r:
        assert r.status_code == 200
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["cache-control"] == "no-store"
        for data in r.iter_bytes():
            received += data
            # Release the writer step by step as data arrives.
            if len(received) in (1000, 2000):
                step.set()
            if len(received) == 3000:
                step.set()
    assert bytes(received) == b"".join(chunks)

    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "completed")
    done = client.get(f"/api/downloads/{job['id']}").json()
    assert done["streamable"] is True
    full = client.get(f"/api/downloads/{job['id']}/stream")
    assert full.status_code == 200 and full.content == b"".join(chunks)
    assert full.headers["content-disposition"].startswith("inline")
    # Seeking: byte ranges are supported for completed files.
    part = client.get(f"/api/downloads/{job['id']}/stream", headers={"Range": "bytes=1000-1999"})
    assert part.status_code == 206 and part.content == b"B" * 1000


def test_stream_not_ready_and_unknown(make_client):
    step = threading.Event()
    gate_dl = GrowingFileDownloader([b"x"], step)
    client = make_client(gate_dl)
    assert client.get("/api/downloads/" + "0" * 32 + "/stream").status_code == 404
    assert client.get("/api/downloads/..%2F..%2Fetc%2Fpasswd/stream").status_code == 404
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["streamable"])
    client.delete(f"/api/downloads/{job['id']}")  # cancel
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "cancelled")
    r = client.get(f"/api/downloads/{job['id']}/stream")
    assert r.status_code == 409
    assert client.get(f"/api/downloads/{job['id']}").json()["streamable"] is False


def test_stream_ends_when_download_fails(make_client):
    class FailingAfterChunk(GrowingFileDownloader):
        def download(self, url, work_dir, **kw):
            try:
                return super().download(url, work_dir, **kw)
            except DownloadCancelledError:
                raise DownloaderError("Network went away")

    step = threading.Event()
    dl = FailingAfterChunk([b"Z" * 500, b"never"], step)
    cancel_flag = {"v": False}
    client = make_client(dl)
    job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
    wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["streamable"])
    manager = client.app.state.manager

    def fail_soon():
        time.sleep(0.3)
        cancel_flag["v"] = True
        with manager._lock:
            manager._jobs[job["id"]].cancel_requested = True

    threading.Thread(target=fail_soon, daemon=True).start()
    with client.stream("GET", f"/api/downloads/{job['id']}/stream", timeout=10) as r:
        body = b"".join(r.iter_bytes())
    assert body == b"Z" * 500
    assert manager.get_job(job["id"]).status in (JobStatus.FAILED, JobStatus.CANCELLED)
