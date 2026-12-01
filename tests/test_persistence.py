"""SQLite persistence, startup recovery and configuration."""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from core.config import Settings, parse_database_url
from models.download import DownloadJob, JobStatus, utcnow
from services.download_manager import (
    INTERRUPTED_BY_RESTART,
    DownloadManager,
    JobNotReadyError,
    PersistenceError,
    QueueFullError,
)
from services.job_repository import SCHEMA_VERSION, DatabaseError, JobRepository

from .conftest import VIDEO_URL, FakeDownloader, wait_for


def rows(db: Path) -> dict[str, sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return {r["id"]: r for r in conn.execute("SELECT * FROM jobs")}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Database initialisation
# --------------------------------------------------------------------------- #
def test_database_created_with_schema(settings, tmp_path):
    db = tmp_path / "nested" / "dir" / "jobs.db"
    s = replace(settings, database_path=db)
    mgr = DownloadManager(s, FakeDownloader())
    try:
        assert db.is_file()
        conn = sqlite3.connect(db)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        conn.close()
        assert mgr.database_available
    finally:
        mgr.shutdown()


def test_default_database_location_is_inside_download_dir(settings):
    assert replace(settings, database_path=None).db_path == settings.download_dir / ".lemmetube.db"


def test_newer_schema_is_refused(tmp_path):
    db = tmp_path / "jobs.db"
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(DatabaseError):
        JobRepository(db, tmp_path).open()


def test_corrupt_database_keeps_api_up(settings):
    settings.download_dir.mkdir(parents=True)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    settings.db_path.write_bytes(b"this is not a sqlite database" * 100)
    mgr = DownloadManager(settings, FakeDownloader())
    try:
        assert mgr.database_available is False
        with pytest.raises(PersistenceError):
            mgr.create_job(VIDEO_URL)
        assert mgr.list_jobs() == []
    finally:
        mgr.shutdown()


@pytest.mark.parametrize(
    "url, expected",
    [
        ("sqlite:////data/database/downloads.db", Path("/data/database/downloads.db")),
        ("sqlite:///rel/jobs.db", Path("/base/rel/jobs.db")),
    ],
)
def test_parse_database_url(url, expected):
    assert parse_database_url(url, base_dir=Path("/base")) == expected


@pytest.mark.parametrize("url", ["postgresql://x/y", "sqlite:///:memory:", "sqlite:///", "/data/x.db"])
def test_parse_database_url_rejects(url):
    with pytest.raises(ValueError):
        parse_database_url(url)


def test_settings_from_env_full():
    s = Settings.from_env({
        "DOWNLOAD_DIR": "/data/downloads",
        "DATABASE_URL": "sqlite:////data/database/downloads.db",
        "MAX_CONCURRENT_DOWNLOADS": "3",
        "MAX_QUEUED_DOWNLOADS": "7",
        "MAX_DOWNLOAD_SIZE": "0",
        "HOST": "127.0.0.1",
        "PORT": "9000",
        "LOG_LEVEL": "debug",
        "LOG_FORMAT": "json",
        "LIVE_STREAMING": "false",
        "ALLOW_PUBLIC_CLIENTS": "yes",
        "TRUSTED_HOSTS": "nas.lan, localhost",
    })
    assert s.download_dir == Path("/data/downloads")
    assert s.db_path == Path("/data/database/downloads.db")
    assert (s.max_concurrent_downloads, s.max_queued_downloads, s.max_download_size) == (3, 7, 0)
    assert (s.host, s.port, s.log_level, s.log_format) == ("127.0.0.1", 9000, "DEBUG", "json")
    assert s.live_streaming is False and s.allow_public_clients is True
    assert s.trusted_hosts == ("nas.lan", "localhost")


def test_settings_defaults():
    s = Settings.from_env({})
    assert s.max_concurrent_downloads == 2
    assert s.max_queued_downloads == 20
    assert s.max_download_size == 4 * 1024**3
    assert s.live_streaming is True and s.allow_public_clients is False
    assert (s.host, s.port) == ("0.0.0.0", 8000)


@pytest.mark.parametrize(
    "env",
    [
        {"MAX_CONCURRENT_DOWNLOADS": "0"},
        {"MAX_CONCURRENT_DOWNLOADS": "1000"},  # never unlimited
        {"MAX_CONCURRENT_DOWNLOADS": "two"},
        {"MAX_QUEUED_DOWNLOADS": "0"},
        {"MAX_DOWNLOAD_SIZE": "lots"},
        {"PORT": "70000"},
        {"LOG_LEVEL": "LOUD"},
        {"LOG_FORMAT": "xml"},
        {"LIVE_STREAMING": "maybe"},
        {"DATABASE_URL": "mysql://db"},
    ],
)
def test_settings_validation(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def test_job_lifecycle_is_persisted(settings):
    gate = threading.Event()
    mgr = DownloadManager(settings, FakeDownloader(gate=gate, title="Persisted"))
    try:
        job = mgr.create_job(VIDEO_URL)
        row = rows(settings.db_path)[job.id]
        assert row["url"] == VIDEO_URL and row["status"] in ("pending", "downloading")
        assert row["created_at"]

        wait_for(lambda: rows(settings.db_path)[job.id]["title"] == "Persisted")
        row = rows(settings.db_path)[job.id]
        assert row["status"] == "downloading" and row["started_at"] and row["duration"] == 212

        gate.set()
        wait_for(lambda: rows(settings.db_path)[job.id]["status"] == "completed")
        row = rows(settings.db_path)[job.id]
        assert row["filename"] == "Persisted.mp4"
        assert row["file_path"] == f"{job.id}/Persisted.mp4"  # relative to DOWNLOAD_DIR
        assert row["file_size"] == len(b"fake-mp4-data")
        assert row["completed_at"] and row["progress"] == 100.0
    finally:
        gate.set()
        mgr.shutdown()


def test_failure_and_cancel_are_persisted(settings):
    from services.downloader import DownloaderError

    mgr = DownloadManager(settings, FakeDownloader(error=DownloaderError("This video is private.")))
    try:
        job = mgr.create_job(VIDEO_URL)
        wait_for(lambda: rows(settings.db_path)[job.id]["status"] == "failed")
        assert rows(settings.db_path)[job.id]["error"] == "This video is private."
    finally:
        mgr.shutdown()

    gate = threading.Event()
    mgr = DownloadManager(settings, FakeDownloader(gate=gate))
    try:
        job2 = mgr.create_job(VIDEO_URL)
        wait_for(lambda: mgr.get_job(job2.id).status is JobStatus.DOWNLOADING)
        mgr.cancel_job(job2.id)
        assert rows(settings.db_path)[job2.id]["status"] == "cancelled"
        mgr.delete_job(job2.id)
        assert job2.id not in rows(settings.db_path)
    finally:
        gate.set()
        mgr.shutdown()


def test_progress_updates_are_throttled(settings, monkeypatch):
    import services.download_manager as dm
    from services.downloader import ProgressUpdate

    gate = threading.Event()
    mgr = DownloadManager(settings, FakeDownloader(gate=gate))
    writes = []
    original = mgr.repository.save
    monkeypatch.setattr(mgr.repository, "save", lambda job: (writes.append(job.progress), original(job)))
    try:
        job = mgr.create_job(VIDEO_URL)
        wait_for(lambda: mgr.get_job(job.id).progress == 42.0)
        writes.clear()
        for pct in range(43, 90):
            mgr._on_progress(job.id, ProgressUpdate(float(pct), pct, 100, 1.0, 1))
        assert len(writes) <= 1  # not one write per progress tick
        monkeypatch.setattr(dm, "PROGRESS_PERSIST_INTERVAL", 0.0)
        mgr._on_progress(job.id, ProgressUpdate(95.0, 95, 100, 1.0, 1))
        assert writes and writes[-1] == 95.0
    finally:
        gate.set()
        mgr.shutdown()


def test_history_survives_restart(settings):
    mgr = DownloadManager(settings, FakeDownloader(title="Keep me"))
    job = mgr.create_job(VIDEO_URL)
    wait_for(lambda: mgr.get_job(job.id).status is JobStatus.COMPLETED)
    before = mgr.get_job(job.id)
    mgr.shutdown()

    mgr2 = DownloadManager(settings, FakeDownloader())
    try:
        after = mgr2.get_job(job.id)
        assert after.model_dump() == before.model_dump()
        path, filename = mgr2.get_file(job.id)
        assert path.read_bytes() == b"fake-mp4-data" and filename == "Keep me.mp4"
        assert mgr2.list_jobs()[0].id == job.id
    finally:
        mgr2.shutdown()


# --------------------------------------------------------------------------- #
# Recovery
# --------------------------------------------------------------------------- #
def seed(settings: Settings, *jobs: DownloadJob) -> None:
    repo = JobRepository(settings.db_path, settings.download_dir)
    repo.open()
    repo.save_many(jobs)
    repo.close()


def test_crash_recovery_marks_interrupted_and_requeues_pending(settings):
    settings.download_dir.mkdir(parents=True)
    crashed = DownloadJob(id="a" * 32, url=VIDEO_URL, status=JobStatus.DOWNLOADING,
                          started_at=utcnow(), progress=37.0, title="Was running")
    queued = DownloadJob(id="b" * 32, url="https://www.youtube.com/watch?v=bbbbbbbbbbb")
    done_dir = settings.download_dir / ("c" * 32)
    done_dir.mkdir()
    (done_dir / "Done.mp4").write_bytes(b"done")
    completed = DownloadJob(id="c" * 32, url=VIDEO_URL, status=JobStatus.COMPLETED,
                            file_path=done_dir / "Done.mp4", filename="Done.mp4", file_size=4,
                            completed_at=utcnow(), progress=100.0)
    seed(settings, crashed, queued, completed)
    # Leftovers of the crashed download.
    (settings.temp_dir / crashed.id).mkdir(parents=True)
    (settings.temp_dir / crashed.id / "x.mp4.part").write_bytes(b"partial")
    (settings.download_dir / crashed.id).mkdir()
    (settings.download_dir / crashed.id / "half.mp4").write_bytes(b"half")

    dl = FakeDownloader()
    mgr = DownloadManager(settings, dl)
    try:
        interrupted = mgr.get_job(crashed.id)
        assert interrupted.status is JobStatus.INTERRUPTED
        assert interrupted.error == INTERRUPTED_BY_RESTART
        assert interrupted.completed_at is not None and interrupted.title == "Was running"
        assert rows(settings.db_path)[crashed.id]["status"] == "interrupted"
        # Incomplete files removed, never restarted automatically.
        assert not (settings.temp_dir / crashed.id).exists()
        assert not (settings.download_dir / crashed.id).exists()
        with pytest.raises(JobNotReadyError):
            mgr.get_file(crashed.id)

        # The queued job was never started, so it resumes.
        wait_for(lambda: mgr.get_job(queued.id).status is JobStatus.COMPLETED)
        assert dl.calls == [queued.url]

        # Completed downloads are preserved.
        path, _ = mgr.get_file(completed.id)
        assert path.read_bytes() == b"done"
    finally:
        mgr.shutdown()


def test_graceful_shutdown_then_restart(settings):
    """Shutdown interrupts running jobs and keeps queued ones for the next start."""
    gate = threading.Event()
    s = replace(settings, max_concurrent_downloads=1)
    dl = FakeDownloader(gate=gate)
    mgr = DownloadManager(s, dl)
    running = mgr.create_job(VIDEO_URL)
    wait_for(lambda: mgr.get_job(running.id).status is JobStatus.DOWNLOADING)
    queued = mgr.create_job("https://youtu.be/ccccccccccc")
    mgr.shutdown(wait=True)
    assert dl.running == 0
    assert rows(s.db_path)[running.id]["status"] == "interrupted"
    assert rows(s.db_path)[queued.id]["status"] == "pending"
    assert len(dl.calls) == 1
    assert not any(s.temp_dir.iterdir()) if s.temp_dir.exists() else True

    dl2 = FakeDownloader()
    mgr2 = DownloadManager(s, dl2)
    try:
        assert mgr2.get_job(running.id).status is JobStatus.INTERRUPTED
        wait_for(lambda: mgr2.get_job(queued.id).status is JobStatus.COMPLETED)
        assert dl2.calls == ["https://www.youtube.com/watch?v=ccccccccccc"]
    finally:
        mgr2.shutdown()


def test_shutdown_refuses_new_jobs(settings):
    from services.download_manager import ManagerClosedError

    mgr = DownloadManager(settings, FakeDownloader())
    mgr.shutdown()
    with pytest.raises(ManagerClosedError):
        mgr.create_job(VIDEO_URL)
    mgr.shutdown()  # idempotent


def test_tampered_database_paths_are_not_trusted(settings):
    settings.download_dir.mkdir(parents=True)
    seed(settings, DownloadJob(id="d" * 32, url=VIDEO_URL, status=JobStatus.COMPLETED,
                               filename="x.mp4", completed_at=utcnow()))
    conn = sqlite3.connect(settings.db_path)
    with conn:
        conn.execute("UPDATE jobs SET file_path = '../../../../etc/passwd' WHERE id = ?", ("d" * 32,))
    conn.close()
    mgr = DownloadManager(settings, FakeDownloader())
    try:
        with pytest.raises(JobNotReadyError):
            mgr.get_file("d" * 32)
        # Deleting the record must not touch anything outside the job directory.
        mgr.delete_job("d" * 32)
        assert Path("/etc/passwd").exists()
    finally:
        mgr.shutdown()


def test_unknown_status_rows_are_skipped(settings):
    settings.download_dir.mkdir(parents=True)
    seed(settings, DownloadJob(id="e" * 32, url=VIDEO_URL))
    conn = sqlite3.connect(settings.db_path)
    with conn:
        conn.execute("UPDATE jobs SET status = 'weird'")
    conn.close()
    mgr = DownloadManager(settings, FakeDownloader())
    try:
        assert mgr.list_jobs() == []
    finally:
        mgr.shutdown()


# --------------------------------------------------------------------------- #
# Concurrency and resource limits
# --------------------------------------------------------------------------- #
def test_concurrent_job_creation_is_consistent(settings):
    gate = threading.Event()
    s = replace(settings, max_queued_downloads=200)
    mgr = DownloadManager(s, FakeDownloader(gate=gate))
    errors = []

    def worker():
        try:
            for _ in range(10):
                mgr.create_job(VIDEO_URL)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert len(mgr.list_jobs()) == 80
        assert len(rows(s.db_path)) == 80
        gate.set()
        wait_for(lambda: all(j.status is JobStatus.COMPLETED for j in mgr.list_jobs()), timeout=20)
        wait_for(lambda: all(r["status"] == "completed" for r in rows(s.db_path).values()))
    finally:
        gate.set()
        mgr.shutdown()


def test_queue_limit(settings):
    gate = threading.Event()
    s = replace(settings, max_queued_downloads=3, max_concurrent_downloads=1)
    mgr = DownloadManager(s, FakeDownloader(gate=gate))
    try:
        for _ in range(3):
            mgr.create_job(VIDEO_URL)
        with pytest.raises(QueueFullError):
            mgr.create_job(VIDEO_URL)
        assert len(mgr.list_jobs()) == 3
        gate.set()
        wait_for(lambda: all(j.status.is_terminal for j in mgr.list_jobs()))
        mgr.create_job(VIDEO_URL)  # room again once jobs finish
    finally:
        gate.set()
        mgr.shutdown()


def test_queue_limit_through_api(make_client, settings, monkeypatch):
    gate = threading.Event()
    client = make_client(FakeDownloader(gate=gate))
    manager = client.app.state.manager
    monkeypatch.setattr(manager, "settings", replace(manager.settings, max_queued_downloads=1))
    try:
        assert client.post("/api/downloads", json={"url": VIDEO_URL}).status_code == 201
        r = client.post("/api/downloads", json={"url": VIDEO_URL})
        assert r.status_code == 429 and "Too many" in r.json()["detail"]
    finally:
        gate.set()


def test_database_write_failure_returns_503(make_client, monkeypatch):
    client = make_client(FakeDownloader())
    manager = client.app.state.manager

    def broken(job):
        raise DatabaseError("disk I/O error")

    monkeypatch.setattr(manager.repository, "save", broken)
    r = client.post("/api/downloads", json={"url": VIDEO_URL})
    assert r.status_code == 503
    assert "disk" not in r.json()["detail"]
    assert client.get("/api/downloads").json()["total"] == 0


def test_health_reports_database(make_client):
    client = make_client(FakeDownloader())
    body = client.get("/api/health").json()
    assert body["dependencies"]["database"] is True
    assert body["status"] == "ok"
    client.app.state.manager.repository.close()
    body = client.get("/api/health").json()
    assert body["dependencies"]["database"] is False and body["status"] == "degraded"


def test_api_restart_preserves_history(settings):
    """Two application instances sharing storage, as with a container restart."""
    from fastapi.testclient import TestClient

    from main import create_app

    with TestClient(create_app(settings, FakeDownloader(title="Restart me"))) as client:
        job = client.post("/api/downloads", json={"url": VIDEO_URL}).json()
        wait_for(lambda: client.get(f"/api/downloads/{job['id']}").json()["status"] == "completed")
    with TestClient(create_app(settings, FakeDownloader())) as client:
        listing = client.get("/api/downloads").json()
        assert listing["total"] == 1 and listing["downloads"][0]["title"] == "Restart me"
        f = client.get(f"/api/downloads/{job['id']}/file")
        assert f.status_code == 200 and f.content == b"fake-mp4-data"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_read_only_database_file_is_reported(settings):
    settings.download_dir.mkdir(parents=True)
    seed(settings, DownloadJob(id="f" * 32, url=VIDEO_URL, status=JobStatus.FAILED, error="x"))
    os.chmod(settings.db_path, 0o400)
    os.chmod(settings.download_dir, 0o500)  # no -wal/-shm files can be created either
    try:
        mgr = DownloadManager(settings, FakeDownloader())
        try:
            with pytest.raises(PersistenceError):
                mgr.create_job(VIDEO_URL)
        finally:
            mgr.shutdown()
    finally:
        os.chmod(settings.download_dir, 0o700)
        os.chmod(settings.db_path, 0o600)
