from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

import pytest
from fastapi.testclient import TestClient

from core.config import Settings
from services.download_manager import DownloadManager
from services.downloader import (
    DownloadCancelledError,
    DownloadResult,
    ProgressUpdate,
    VideoMetadata,
)

VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.fixture(autouse=True, scope="session")
def _isolate_from_production(tmp_path_factory):
    """Point every environment-based setting at a throwaway directory so no
    test can touch real download directories or databases."""
    import os

    from core.config import get_settings

    root = tmp_path_factory.mktemp("isolated-env")
    saved = {k: os.environ.get(k) for k in ("DOWNLOAD_DIR", "DATABASE_URL")}
    os.environ["DOWNLOAD_DIR"] = str(root / "downloads")
    os.environ["DATABASE_URL"] = f"sqlite:///{root / 'db' / 'downloads.db'}"
    get_settings.cache_clear()
    yield root
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    get_settings.cache_clear()


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


class FakeDownloader:
    """Stand-in for YtDlpDownloader; never touches the network.

    ``gate`` (if set) blocks the download until released, while still polling
    ``should_cancel`` like the real progress hooks do.
    """

    def __init__(self, *, title: str = "Test Video", content: bytes = b"fake-mp4-data",
                 error: Exception | None = None, gate: threading.Event | None = None,
                 ext: str = "mp4"):
        self.title = title
        self.content = content
        self.error = error
        self.gate = gate
        self.ext = ext
        self.ffmpeg_path = "/usr/bin/ffmpeg"
        self.node_path = "/usr/bin/node"
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0
        self.calls: list[str] = []
        self.started = threading.Event()

    def download(self, url, work_dir: Path, *, on_metadata=None, on_progress=None,
                 should_cancel=None, resolution=None) -> DownloadResult:
        should_cancel = should_cancel or (lambda: False)
        with self.lock:
            self.calls.append(url)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        self.started.set()
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            meta = VideoMetadata("dQw4w9WgXcQ", self.title, "https://i.ytimg.com/vi/x/hq.jpg", 212, 100)
            if on_metadata:
                on_metadata(meta)
            (work_dir / f"dQw4w9WgXcQ.{self.ext}.part").write_bytes(b"partial")
            if on_progress:
                on_progress(ProgressUpdate(42.0, 42, 100, 1024.0, 3))
            if self.gate is not None:
                while not self.gate.wait(0.01):
                    if should_cancel():
                        raise DownloadCancelledError("Download cancelled")
            if should_cancel():
                raise DownloadCancelledError("Download cancelled")
            if self.error is not None:
                raise self.error
            (work_dir / f"dQw4w9WgXcQ.{self.ext}.part").unlink()
            out = work_dir / f"dQw4w9WgXcQ.{self.ext}"
            out.write_bytes(self.content)
            return DownloadResult(out, f"{self.title}.{self.ext}", meta)
        finally:
            with self.lock:
                self.running -= 1


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        download_dir=(tmp_path / "downloads").resolve(),
        max_concurrent_downloads=2,
        max_download_size=0,
        log_level="DEBUG",
        database_path=(tmp_path / "database" / "downloads.db").resolve(),
        # Download/API behaviour is tested without logins; authentication has
        # its own tests (test_auth.py) using ``auth_settings``.
        auth_enabled=False,
    )


@pytest.fixture
def auth_settings(settings) -> Settings:
    from dataclasses import replace

    return replace(settings, auth_enabled=True)


@pytest.fixture
def fake_downloader() -> FakeDownloader:
    return FakeDownloader()


@pytest.fixture
def manager(settings, fake_downloader):
    mgr = DownloadManager(settings, fake_downloader)
    yield mgr
    mgr.shutdown(wait=True)


@pytest.fixture
def make_client(settings):
    clients = []

    def _make(downloader) -> TestClient:
        from main import create_app

        client = TestClient(create_app(settings, downloader))
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for c in clients:
        c.__exit__(None, None, None)
