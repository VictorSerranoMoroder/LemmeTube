from __future__ import annotations

import threading

import pytest

from core.validation import InvalidURLError
from models.download import DeleteAction, JobStatus
from services.download_manager import DownloadManager, JobNotFoundError, JobNotReadyError
from services.downloader import DownloaderError

from .conftest import VIDEO_URL, FakeDownloader, wait_for


def status_of(manager, job_id):
    return manager.get_job(job_id).status


def test_create_job_validates_url(manager):
    with pytest.raises(InvalidURLError):
        manager.create_job("https://example.com/video")
    assert manager.list_jobs() == []


def test_job_lifecycle_success(settings):
    gate = threading.Event()
    dl = FakeDownloader(gate=gate, title="My: Video/Title")
    manager = DownloadManager(settings, dl)
    try:
        job = manager.create_job("https://youtu.be/dQw4w9WgXcQ?list=PL123")
        assert job.status in (JobStatus.PENDING, JobStatus.DOWNLOADING)
        assert job.url == VIDEO_URL
        assert len(job.id) == 32 and job.created_at is not None

        wait_for(lambda: status_of(manager, job.id) == JobStatus.DOWNLOADING)
        wait_for(lambda: manager.get_job(job.id).progress == 42.0)
        running = manager.get_job(job.id)
        assert running.started_at is not None
        assert running.title == "My: Video/Title"
        assert running.thumbnail.startswith("https://")
        assert running.speed == 1024.0 and running.eta == 3
        assert running.downloaded_bytes == 42 and running.total_bytes == 100

        gate.set()
        wait_for(lambda: status_of(manager, job.id) == JobStatus.COMPLETED)
        done = manager.get_job(job.id)
        assert done.progress == 100.0
        assert done.completed_at >= done.started_at
        assert done.speed is None and done.eta is None
        assert done.file_size == len(b"fake-mp4-data")

        path, filename = manager.get_file(job.id)
        assert path.parent == settings.download_dir / job.id
        assert path.read_bytes() == b"fake-mp4-data"
        # Untrusted name from the engine is re-sanitised; disk and served names match.
        assert filename == path.name == "My_ Video_Title.mp4"
        # Temporary working directory cleaned up.
        assert not (settings.temp_dir / job.id).exists()
    finally:
        manager.shutdown()


def test_failed_download(settings):
    manager = DownloadManager(settings, FakeDownloader(error=DownloaderError("This video is unavailable.")))
    try:
        job = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, job.id) == JobStatus.FAILED)
        failed = manager.get_job(job.id)
        assert failed.error == "This video is unavailable."
        assert failed.completed_at is not None
        with pytest.raises(JobNotReadyError):
            manager.get_file(job.id)
        assert not (settings.temp_dir / job.id).exists()
    finally:
        manager.shutdown()


def test_unexpected_exception_is_contained(settings):
    manager = DownloadManager(settings, FakeDownloader(error=RuntimeError("boom /secret/path")))
    try:
        job = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, job.id) == JobStatus.FAILED)
        assert "secret" not in manager.get_job(job.id).error
    finally:
        manager.shutdown()


def test_cancel_active_download(settings):
    gate = threading.Event()
    dl = FakeDownloader(gate=gate)
    manager = DownloadManager(settings, dl)
    try:
        job = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, job.id) == JobStatus.DOWNLOADING)
        cancelled = manager.cancel_job(job.id)
        assert cancelled.status == JobStatus.CANCELLED
        wait_for(lambda: dl.running == 0)
        wait_for(lambda: not (settings.temp_dir / job.id).exists())
        assert status_of(manager, job.id) == JobStatus.CANCELLED
        assert not (settings.download_dir / job.id).exists()
        # Late progress must not resurrect the job.
        manager._on_progress(job.id, __import__("services.downloader").downloader.ProgressUpdate(50, 1, 2, 3.0, 4))
        assert status_of(manager, job.id) == JobStatus.CANCELLED
    finally:
        gate.set()
        manager.shutdown()


def test_cancel_pending_job_never_runs(settings):
    gate = threading.Event()
    dl = FakeDownloader(gate=gate)
    settings = settings.__class__(**{**settings.__dict__, "max_concurrent_downloads": 1})
    manager = DownloadManager(settings, dl)
    try:
        first = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, first.id) == JobStatus.DOWNLOADING)
        second = manager.create_job("https://youtu.be/aaaaaaaaaaa")
        assert status_of(manager, second.id) == JobStatus.PENDING
        assert manager.cancel_job(second.id).status == JobStatus.CANCELLED
        gate.set()
        wait_for(lambda: status_of(manager, first.id) == JobStatus.COMPLETED)
        assert dl.calls == [VIDEO_URL]
        assert status_of(manager, second.id) == JobStatus.CANCELLED
    finally:
        manager.shutdown()


def test_concurrency_limit(settings):
    gate = threading.Event()
    dl = FakeDownloader(gate=gate)
    manager = DownloadManager(settings, dl)  # max_concurrent_downloads == 2
    try:
        ids = [manager.create_job(VIDEO_URL).id for _ in range(5)]
        wait_for(lambda: dl.running == 2)
        statuses = [status_of(manager, i) for i in ids]
        assert statuses.count(JobStatus.DOWNLOADING) == 2
        assert statuses.count(JobStatus.PENDING) == 3
        assert manager.stats() == {"active": 2, "pending": 3, "total": 5}
        gate.set()
        wait_for(lambda: all(status_of(manager, i) == JobStatus.COMPLETED for i in ids))
        assert dl.max_running == 2
        assert len(dl.calls) == 5
    finally:
        manager.shutdown()


def test_delete_completed_removes_file(manager, settings):
    job = manager.create_job(VIDEO_URL)
    wait_for(lambda: status_of(manager, job.id) == JobStatus.COMPLETED)
    path, _ = manager.get_file(job.id)
    assert path.exists()
    action, snapshot = manager.delete_job(job.id)
    assert action is DeleteAction.DELETED and snapshot is None
    assert not path.exists() and not path.parent.exists()
    assert settings.download_dir.exists()
    with pytest.raises(JobNotFoundError):
        manager.get_job(job.id)


def test_delete_active_cancels(settings):
    gate = threading.Event()
    manager = DownloadManager(settings, FakeDownloader(gate=gate))
    try:
        job = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, job.id) == JobStatus.DOWNLOADING)
        action, snapshot = manager.delete_job(job.id)
        assert action is DeleteAction.CANCELLED
        assert snapshot.status == JobStatus.CANCELLED
        # A second delete removes the cancelled job record.
        assert manager.delete_job(job.id)[0] is DeleteAction.DELETED
    finally:
        gate.set()
        manager.shutdown()


@pytest.mark.parametrize("bad_id", ["nope", "../../etc", "0" * 32, "", "A" * 32])
def test_unknown_or_malformed_ids(manager, bad_id):
    with pytest.raises(JobNotFoundError):
        manager.get_job(bad_id)
    with pytest.raises(JobNotFoundError):
        manager.delete_job(bad_id)
    with pytest.raises(JobNotFoundError):
        manager.get_file(bad_id)


def test_get_file_detects_missing_file(manager):
    job = manager.create_job(VIDEO_URL)
    wait_for(lambda: status_of(manager, job.id) == JobStatus.COMPLETED)
    path, _ = manager.get_file(job.id)
    path.unlink()
    with pytest.raises(JobNotReadyError):
        manager.get_file(job.id)


def test_stale_temp_files_cleaned_on_startup(settings, fake_downloader):
    stale = settings.temp_dir / "deadbeef"
    stale.mkdir(parents=True)
    (stale / "x.part").write_bytes(b"junk")
    manager = DownloadManager(settings, fake_downloader)
    try:
        assert not stale.exists()
        assert settings.temp_dir.is_dir()
    finally:
        manager.shutdown()


def test_shutdown_interrupts_active_jobs(settings):
    gate = threading.Event()
    dl = FakeDownloader(gate=gate)
    manager = DownloadManager(settings, dl)
    job = manager.create_job(VIDEO_URL)
    wait_for(lambda: status_of(manager, job.id) == JobStatus.DOWNLOADING)
    manager.shutdown(wait=True)
    assert dl.running == 0  # the worker observed the cancellation
    snapshot = manager.get_job(job.id)
    assert snapshot.status == JobStatus.INTERRUPTED
    assert "interrupted" in snapshot.error
    assert not (settings.temp_dir / job.id).exists()


def test_list_jobs_newest_first(manager):
    a = manager.create_job(VIDEO_URL)
    b = manager.create_job("https://youtu.be/bbbbbbbbbbb")
    ids = [j.id for j in manager.list_jobs()]
    assert set(ids) == {a.id, b.id}
    assert ids[0] == b.id


def test_unwritable_download_dir_does_not_crash(tmp_path, fake_downloader):
    import os

    from core.config import Settings
    from services.download_manager import PersistenceError

    root = tmp_path / "ro"
    root.mkdir()
    os.chmod(root, 0o500)
    try:
        # No usable storage at all: the manager starts, but refuses new jobs.
        s = Settings(download_dir=root / "dl", max_concurrent_downloads=1, max_download_size=0, log_level="INFO")
        mgr = DownloadManager(s, fake_downloader)
        assert mgr.database_available is False
        with pytest.raises(PersistenceError):
            mgr.create_job(VIDEO_URL)
        mgr.shutdown()

        # Database elsewhere, download directory unwritable: the job fails cleanly.
        s = Settings(download_dir=root / "dl", max_concurrent_downloads=1, max_download_size=0,
                     log_level="INFO", database_path=tmp_path / "db" / "jobs.db")
        mgr = DownloadManager(s, fake_downloader)
        job = mgr.create_job(VIDEO_URL)
        wait_for(lambda: mgr.get_job(job.id).status.is_terminal)
        assert mgr.get_job(job.id).status == JobStatus.FAILED
        mgr.shutdown()
    finally:
        os.chmod(root, 0o700)


# --------------------------------------------------------------------------- #
# Change notifications (used by the SSE endpoint)
# --------------------------------------------------------------------------- #
def test_subscribe_notifies_on_every_change(settings):
    gate = threading.Event()
    manager = DownloadManager(settings, FakeDownloader(gate=gate))
    try:
        job = manager.create_job(VIDEO_URL)
        calls: list[JobStatus] = []
        unsubscribe = manager.subscribe(job.id, lambda: calls.append(status_of(manager, job.id)))
        wait_for(lambda: manager.get_job(job.id).progress == 42.0)
        gate.set()
        wait_for(lambda: status_of(manager, job.id) is JobStatus.COMPLETED)
        wait_for(lambda: JobStatus.COMPLETED in calls)
        unsubscribe()
        unsubscribe()  # idempotent
        n = len(calls)
        manager.delete_job(job.id)
        assert len(calls) == n
    finally:
        gate.set()
        manager.shutdown()


def test_subscribe_notifies_on_cancel_and_delete(settings):
    gate = threading.Event()
    manager = DownloadManager(settings, FakeDownloader(gate=gate))
    try:
        job = manager.create_job(VIDEO_URL)
        wait_for(lambda: status_of(manager, job.id) is JobStatus.DOWNLOADING)
        events = []
        manager.subscribe(job.id, lambda: events.append("change"))
        manager.cancel_job(job.id)
        assert events
        wait_for(lambda: manager._futures.get(job.id) is None)
        events.clear()
        manager.delete_job(job.id)
        assert events == ["change"]
        assert job.id not in manager._listeners
    finally:
        gate.set()
        manager.shutdown()


def test_subscribe_unknown_job(manager):
    with pytest.raises(JobNotFoundError):
        manager.subscribe("0" * 32, lambda: None)


def test_broken_listener_does_not_break_download(settings):
    gate = threading.Event()
    manager = DownloadManager(settings, FakeDownloader(gate=gate))
    try:
        job = manager.create_job(VIDEO_URL)

        def boom():
            raise RuntimeError("listener failure")

        manager.subscribe(job.id, boom)
        gate.set()
        wait_for(lambda: status_of(manager, job.id) is JobStatus.COMPLETED)
    finally:
        gate.set()
        manager.shutdown()
