"""Download job lifecycle management.

Jobs are executed on a bounded thread pool (``MAX_CONCURRENT_DOWNLOADS``
workers) because yt-dlp is synchronous. All job state is guarded by a single
lock; callers only ever receive immutable snapshots (pydantic models).

Job records are written through to SQLite (``JobRepository``) on every state
transition; live progress is only persisted every few seconds. On startup the
persisted history is loaded and jobs interrupted by a crash or shutdown are
recovered (see ``_recover``).
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core.config import Settings
from core.validation import normalize_youtube_url, safe_extension, safe_filename
from models.download import DeleteAction, DownloadJob, DownloadJobResponse, JobStatus, utcnow
from services.downloader import (
    DownloadCancelledError,
    Downloader,
    DownloaderError,
    ProgressUpdate,
    VideoMetadata,
)
from services.job_repository import DatabaseError, JobRepository

logger = logging.getLogger(__name__)

# Persist live progress at most this often per job (state changes are always persisted).
PROGRESS_PERSIST_INTERVAL = 15.0

INTERRUPTED_BY_RESTART = "The download was interrupted because the server stopped. Press Retry to download it again."
INTERRUPTED_BY_SHUTDOWN = "The download was interrupted by a server shutdown. Press Retry to download it again."

MEDIA_TYPES = {
    "mp4": "video/mp4",
    "m4a": "audio/mp4",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
}


class JobNotFoundError(KeyError):
    pass


class JobNotReadyError(Exception):
    """The job has no downloadable file (not finished, failed or cancelled)."""


class ManagerClosedError(RuntimeError):
    pass


class QueueFullError(RuntimeError):
    """Too many pending/active downloads."""


class PersistenceError(RuntimeError):
    """The job database is unavailable; message is safe to show to users."""


class NotAllowedError(PermissionError):
    """The caller may not perform this operation (e.g. non-admin ``?all=true``)."""


@dataclass(frozen=True)
class Actor:
    """Who is calling the manager.

    Ownership is enforced here, in ``_get``, and nowhere else: a job that
    belongs to another user is reported as *not found* (never "forbidden"), so
    its existence is not revealed. Admins may read and act on any job by ID but
    only list everyone's jobs when they ask for it (``all_users=True``).

    ``LOCAL_ACTOR`` is the implicit identity used when ``AUTH_ENABLED=false``:
    an admin with ``user_id=None`` that sees every job, so single-user mode
    behaves exactly as before ownership existed. Its jobs keep ``user_id=NULL``.
    """

    user_id: int | None
    is_admin: bool = False
    username: str | None = None
    local: bool = False  # single-user mode (no authentication)

    def owns(self, job: DownloadJob) -> bool:
        return self.local or job.user_id == self.user_id

    def can_access(self, job: DownloadJob) -> bool:
        return self.owns(job) or self.is_admin


LOCAL_ACTOR = Actor(user_id=None, is_admin=True, username=None, local=True)


@dataclass(frozen=True)
class StreamSource:
    """What ``GET /downloads/{id}/stream`` should serve."""

    path: Path
    media_type: str
    live: bool  # True: the file is still being written
    filename: str | None = None


_ID_CHARS = frozenset("0123456789abcdef")


def _is_valid_job_id(job_id: str) -> bool:
    return isinstance(job_id, str) and len(job_id) == 32 and set(job_id) <= _ID_CHARS


def media_type_for(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext == "part":
        ext = Path(path.stem).suffix.lower().lstrip(".")
    return MEDIA_TYPES.get(ext, "application/octet-stream")


class DownloadManager:
    def __init__(self, settings: Settings, downloader: Downloader, repository: JobRepository | None = None):
        self.settings = settings
        self.downloader = downloader
        self._lock = threading.RLock()
        self._jobs: dict[str, DownloadJob] = {}
        self._futures: dict[str, Future[None]] = {}
        self._last_persist: dict[str, float] = {}
        # Change listeners per job (used by the SSE endpoint). Callbacks run on
        # whichever thread mutated the job and must not block.
        self._listeners: dict[str, set[Callable[[], None]]] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_downloads,
            thread_name_prefix="download-worker",
        )
        self._closed = False
        # Resolves an owner's user_id to a username (set by the app when
        # authentication is enabled); used for admin views and audit logs.
        self.owner_lookup: Callable[[int], str | None] | None = None
        self._prepare_directories()
        self.repository = repository or JobRepository(settings.db_path, settings.download_dir)
        self._recover()

    # ------------------------------------------------------------------ #
    # Filesystem helpers
    # ------------------------------------------------------------------ #
    @property
    def download_dir(self) -> Path:
        return self.settings.download_dir

    @property
    def temp_dir(self) -> Path:
        return self.settings.temp_dir

    def _prepare_directories(self) -> None:
        try:
            self.download_dir.mkdir(parents=True, exist_ok=True)
            # Remove leftovers of downloads interrupted by a previous shutdown/crash.
            if self.temp_dir.exists():
                self._remove_tree(self.temp_dir, self.download_dir)
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Keep the API up (health reports it); downloads fail with a clear error.
            logger.error("Download directory is not usable: %s", exc, extra={"event": "storage_error"})

    def _job_dir(self, job_id: str) -> Path:
        return self.download_dir / job_id

    def _work_dir(self, job_id: str) -> Path:
        return self.temp_dir / job_id

    def _inside(self, path: Path, root: Path) -> bool:
        try:
            return path.resolve().is_relative_to(root.resolve())
        except OSError:
            return False

    def _remove_tree(self, path: Path, root: Path) -> None:
        """Remove ``path`` only if it lives strictly inside ``root``."""
        resolved = path.resolve()
        if resolved == root.resolve() or not self._inside(resolved, root):
            logger.error("Refusing to delete a path outside of the managed directory")
            return
        if resolved.is_symlink() or resolved.is_file():
            resolved.unlink(missing_ok=True)
        else:
            shutil.rmtree(resolved, ignore_errors=True)

    # ------------------------------------------------------------------ #
    # Persistence helpers
    # ------------------------------------------------------------------ #
    @property
    def database_available(self) -> bool:
        return self.repository.is_open and self.repository.ping()

    def _persist(self, job: DownloadJob | None) -> None:
        """Best-effort write-through from worker threads (in-memory state stays correct)."""
        if job is None or not self.repository.is_open:
            return
        try:
            self.repository.save(job)
            self._last_persist[job.id] = time.monotonic()
        except DatabaseError:
            logger.error("Could not persist job state", extra={"event": "database_error", "job_id": job.id})

    def _recover(self) -> None:
        """Load the persisted history and repair jobs a previous run left unfinished.

        * ``downloading`` jobs were interrupted (crash/kill): marked ``interrupted``
          and their partial files removed. They are not restarted automatically.
        * ``pending`` jobs never started: they are queued again.
        * ``completed`` jobs keep their files; missing files are reported.
        """
        try:
            self.repository.open()
            jobs = self.repository.load_all()
        except DatabaseError:
            logger.error(
                "Job database unavailable; new downloads are refused until it is fixed",
                extra={"event": "database_error"},
            )
            return

        changed: list[DownloadJob] = []
        requeue: list[str] = []
        now = utcnow()
        for job in jobs:
            if job.status is JobStatus.DOWNLOADING:
                job.status = JobStatus.INTERRUPTED
                job.error = INTERRUPTED_BY_RESTART
                job.completed_at = now
                changed.append(job)
            elif job.status is JobStatus.PENDING:
                requeue.append(job.id)
            elif job.status is JobStatus.COMPLETED:
                path = job.file_path
                if path is None or not self._inside(path, self._job_dir(job.id)) or not path.is_file():
                    logger.warning("File of completed job is missing", extra={"job_id": job.id})
            if job.status in (JobStatus.INTERRUPTED, JobStatus.FAILED, JobStatus.CANCELLED):
                # Never a finished download: anything left on disk is incomplete.
                if self._job_dir(job.id).exists():
                    self._remove_tree(self._job_dir(job.id), self.download_dir)
            self._jobs[job.id] = job

        if changed:
            try:
                self.repository.save_many(changed)
            except DatabaseError:
                pass  # already logged; in-memory state is still recovered
        for job_id in requeue:
            self._futures[job_id] = self._executor.submit(self._run_job, job_id)
        logger.info(
            "Recovered %d jobs (%d interrupted, %d re-queued)",
            len(jobs), len(changed), len(requeue),
            extra={"event": "recovery"},
        )
        for job in changed:
            logger.info("Marked interrupted download", extra={"event": "job_interrupted", "job_id": job.id})

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def create_job(self, url: str, actor: Actor | None = None) -> DownloadJobResponse:
        """Validate ``url`` and enqueue a download owned by ``actor``.

        Raises InvalidURLError, QueueFullError, ManagerClosedError or PersistenceError.
        """
        normalized = normalize_youtube_url(url)
        owner_id = actor.user_id if actor is not None else None
        job = DownloadJob(id=uuid.uuid4().hex, url=normalized, user_id=owner_id)
        with self._lock:
            if self._closed:
                raise ManagerClosedError("Download manager is shutting down")
            active = sum(1 for j in self._jobs.values() if j.status.is_active)
            if active >= self.settings.max_queued_downloads:
                raise QueueFullError(
                    f"Too many downloads in progress ({active}). Wait for some to finish and try again."
                )
            if not self.repository.is_open:
                raise PersistenceError("The job database is unavailable. Check the server logs.")
            try:
                self.repository.save(job)
            except DatabaseError:
                raise PersistenceError("Could not save the download. Check the server logs.") from None
            self._jobs[job.id] = job
            snapshot = self._response(job, actor)
            future = self._executor.submit(self._run_job, job.id)
            self._futures[job.id] = future
        logger.info("Download job created",
                    extra={"event": "job_created", "job_id": job.id, "owner": owner_id})
        return snapshot

    def get_job(self, job_id: str, actor: Actor | None = None) -> DownloadJobResponse:
        with self._lock:
            return self._response(self._get(job_id, actor), actor)

    def list_jobs(self, actor: Actor | None = None, *, all_users: bool = False) -> list[DownloadJobResponse]:
        """The caller's jobs, newest first. ``all_users`` (admins only) lists
        every user's jobs. ``actor=None`` (internal use) lists everything.

        Raises NotAllowedError when a non-admin asks for ``all_users``.
        """
        if all_users and actor is not None and not actor.is_admin:
            raise NotAllowedError("Administrator access required")
        with self._lock:
            jobs = [
                j for j in self._jobs.values()
                if actor is None or all_users or actor.owns(j)
            ]
            jobs.sort(key=lambda j: j.created_at, reverse=True)
            names: dict[int | None, str | None] = {}
            return [self._response(job, actor, names) for job in jobs]

    def cancel_job(self, job_id: str, actor: Actor | None = None) -> DownloadJobResponse:
        with self._lock:
            job = self._get(job_id, actor)
            if job.status.is_active:
                job.cancel_requested = True
                job.status = JobStatus.CANCELLED
                job.completed_at = utcnow()
                job.speed = None
                job.eta = None
                job.stream_path = None
                future = self._futures.get(job_id)
                if future is not None and future.cancel():
                    # Never started: no worker will clean up after it.
                    self._futures.pop(job_id, None)
                self._persist(job)
                extra = {"event": "job_cancelled", "job_id": job_id}
                if actor is not None and not actor.owns(job):
                    extra.update(actor=actor.username, owner=self._owner_name(job.user_id))
                logger.info("Download job cancelled", extra=extra)
                self._notify(job_id)
            return self._response(job, actor)

    def delete_job(self, job_id: str, actor: Actor | None = None) -> tuple[DeleteAction, DownloadJobResponse | None]:
        """Cancel an active job, or delete a finished job and its file.

        An admin removing *another user's* job always removes it, even when it
        is still active (cancel + delete), which frees the owner's slot and ends
        their SSE stream with a ``deleted`` event. Only files inside the job's
        own directory are ever removed.
        """
        with self._lock:
            job = self._get(job_id, actor)
            by_admin = actor is not None and not actor.owns(job)
            if job.status.is_active:
                cancelled = self.cancel_job(job_id, actor)
                if not by_admin:
                    return DeleteAction.CANCELLED, cancelled
            owner_id = job.user_id
            if self.repository.is_open:
                try:
                    self.repository.delete(job_id)
                except DatabaseError:
                    raise PersistenceError("Could not delete the download. Check the server logs.") from None
            del self._jobs[job_id]
            self._last_persist.pop(job_id, None)
        self._notify(job_id)
        with self._lock:
            self._listeners.pop(job_id, None)
        self._remove_tree(self._job_dir(job_id), self.download_dir)
        if by_admin:
            logger.info(
                "Download job deleted by an administrator",
                extra={"event": "job_deleted_by_admin", "job_id": job_id,
                       "actor": actor.username, "owner": self._owner_name(owner_id)},
            )
        else:
            logger.info("Download job deleted", extra={"event": "job_deleted", "job_id": job_id})
        return DeleteAction.DELETED, None

    def get_file(self, job_id: str, actor: Actor | None = None) -> tuple[Path, str]:
        """Return (path, download filename) for a completed job."""
        with self._lock:
            job = self._get(job_id, actor)
            if job.status is not JobStatus.COMPLETED or job.file_path is None:
                raise JobNotReadyError(f"Download is {job.status.value}; no file is available")
            path, filename = job.file_path, job.filename or job.file_path.name
        job_dir = self._job_dir(job_id)
        if not self._inside(path, job_dir) or not path.is_file():
            raise JobNotReadyError("The downloaded file is no longer available")
        return path.resolve(), filename

    def get_stream(self, job_id: str, actor: Actor | None = None) -> StreamSource:
        """Return what can be played for ``job_id``: the finished file, or the
        growing fragmented MP4 while the download is still running."""
        with self._lock:
            job = self._get(job_id, actor)
            status, stream_path = job.status, job.stream_path
        if status is JobStatus.COMPLETED:
            path, filename = self.get_file(job_id, actor)
            return StreamSource(path, media_type_for(path), live=False, filename=filename)
        if status is JobStatus.DOWNLOADING and stream_path is not None:
            if self._inside(stream_path, self._work_dir(job_id)) and stream_path.is_file():
                return StreamSource(stream_path.resolve(), media_type_for(stream_path), live=True)
        if status.is_active:
            raise JobNotReadyError("The video cannot be played yet. Try again in a moment.")
        raise JobNotReadyError(f"Download is {status.value}; nothing can be played")

    def is_downloading(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return job is not None and job.status is JobStatus.DOWNLOADING

    def subscribe(self, job_id: str, callback: Callable[[], None],
                  actor: Actor | None = None) -> Callable[[], None]:
        """Call ``callback()`` whenever job ``job_id`` changes (or is deleted).

        Returns an idempotent unsubscribe function. Raises JobNotFoundError.
        """
        with self._lock:
            self._get(job_id, actor)
            self._listeners.setdefault(job_id, set()).add(callback)

        def unsubscribe() -> None:
            with self._lock:
                listeners = self._listeners.get(job_id)
                if listeners is not None:
                    listeners.discard(callback)
                    if not listeners:
                        del self._listeners[job_id]

        return unsubscribe

    def _notify(self, job_id: str) -> None:
        with self._lock:
            callbacks = list(self._listeners.get(job_id, ()))
        for callback in callbacks:
            try:
                callback()
            except Exception:  # a broken listener must never break a download
                logger.debug("Job listener for %s failed", job_id, exc_info=True)

    def stats(self) -> dict[str, int]:
        with self._lock:
            statuses = [j.status for j in self._jobs.values()]
        return {
            "active": statuses.count(JobStatus.DOWNLOADING),
            "pending": statuses.count(JobStatus.PENDING),
            "total": len(statuses),
        }

    # -- Per-owner helpers (user management) ------------------------------ #
    def adopt_unowned_jobs(self, user_id: int) -> int:
        """Assign jobs without an owner (created before ownership existed, or
        in single-user mode) to ``user_id``. Returns the number adopted."""
        with self._lock:
            orphans = [j for j in self._jobs.values() if j.user_id is None]
            if not orphans:
                return 0
            if self.repository.is_open:
                try:
                    self.repository.assign_unowned(user_id)
                except DatabaseError:
                    return 0  # already logged; retried at the next start
            for job in orphans:
                job.user_id = user_id
        logger.info("Assigned %d existing jobs to user %s", len(orphans), self._owner_name(user_id),
                    extra={"event": "jobs_adopted", "owner": self._owner_name(user_id)})
        return len(orphans)

    def active_counts_by_owner(self) -> dict[int | None, int]:
        """Number of pending + downloading jobs per owner ``user_id``."""
        counts: dict[int | None, int] = {}
        with self._lock:
            for job in self._jobs.values():
                if job.status.is_active:
                    owner = job.user_id
                    counts[owner] = counts.get(owner, 0) + 1
        return counts

    def delete_jobs_of_owner(self, user_id: int) -> int:
        """Cancel the owner's active jobs, then delete all their jobs and files
        through the regular (path-safe) ``delete_job``. Returns the count."""
        with self._lock:
            ids = [j.id for j in self._jobs.values() if j.user_id == user_id]
        removed = 0
        for job_id in ids:
            try:
                action, _ = self.delete_job(job_id)  # internal: no ownership check
                if action is DeleteAction.CANCELLED:
                    self.delete_job(job_id)
                removed += 1
            except JobNotFoundError:
                continue
        return removed

    @property
    def closed(self) -> bool:
        return self._closed

    def shutdown(self, wait: bool = True) -> None:
        """Stop accepting jobs, abort running downloads and release resources.

        Running downloads are marked ``interrupted``; queued (``pending``) jobs
        stay queued in the database and resume on the next start.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for job_id, job in self._jobs.items():
                if job.status is JobStatus.DOWNLOADING:
                    job.cancel_requested = True
                    job.status = JobStatus.INTERRUPTED
                    job.error = INTERRUPTED_BY_SHUTDOWN
                    job.completed_at = utcnow()
                    job.speed = None
                    job.eta = None
                    job.stream_path = None
                    self._persist(job)
                    logger.info("Download interrupted by shutdown", extra={"event": "job_interrupted", "job_id": job_id})
                    self._notify(job_id)
                elif job.status is JobStatus.PENDING:
                    future = self._futures.pop(job_id, None)
                    if future is not None:
                        future.cancel()
        self._executor.shutdown(wait=wait, cancel_futures=True)
        if wait:
            self._remove_tree(self.temp_dir, self.download_dir)
            self.repository.close()

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _get(self, job_id: str, actor: Actor | None = None) -> DownloadJob:
        """The single ownership check: other users' jobs are "not found".

        ``actor=None`` is reserved for internal callers (workers, recovery).
        """
        job = self._jobs.get(job_id) if _is_valid_job_id(job_id) else None
        if job is None or (actor is not None and not actor.can_access(job)):
            raise JobNotFoundError(job_id)
        return job

    def _owner_name(self, user_id: int | None) -> str | None:
        if user_id is None or self.owner_lookup is None:
            return None
        try:
            return self.owner_lookup(user_id)
        except Exception:  # lookup failures must never break a request
            logger.debug("Owner lookup failed", exc_info=True)
            return None

    def _response(self, job: DownloadJob, actor: Actor | None,
                  names: dict[int | None, str | None] | None = None) -> DownloadJobResponse:
        """Snapshot for ``actor``; admins (with accounts) also get the owner's
        name. ``names`` memoises lookups across one listing."""
        if actor is None or not actor.is_admin or actor.local:
            return job.to_response()
        if names is None:
            return job.to_response(owner=self._owner_name(job.user_id))
        if job.user_id not in names:
            names[job.user_id] = self._owner_name(job.user_id)
        return job.to_response(owner=names[job.user_id])

    def _cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return job is None or job.cancel_requested

    def _on_metadata(self, job_id: str, meta: VideoMetadata) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status is not JobStatus.DOWNLOADING:
                return
            job.title = meta.title
            job.thumbnail = meta.thumbnail
            job.duration = meta.duration
            if meta.estimated_size:
                job.total_bytes = meta.estimated_size
            self._persist(job)
        self._notify(job_id)

    def _on_progress(self, job_id: str, update: ProgressUpdate) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status is not JobStatus.DOWNLOADING:
                return
            job.progress = max(job.progress, min(float(update.percent), 100.0))
            if update.downloaded_bytes is not None:
                job.downloaded_bytes = update.downloaded_bytes
            if update.total_bytes is not None:
                job.total_bytes = update.total_bytes
            if update.stage == "processing":
                job.speed = None
                job.eta = None
            else:
                job.speed = update.speed
                job.eta = update.eta
            stream_path = getattr(update, "stream_path", None)
            if stream_path is not None and job.stream_path is None:
                if self._inside(Path(stream_path), self._work_dir(job_id)):
                    job.stream_path = Path(stream_path)
            if time.monotonic() - self._last_persist.get(job_id, 0.0) >= PROGRESS_PERSIST_INTERVAL:
                self._persist(job)
        self._notify(job_id)

    def _run_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                self._closed
                or job is None
                or job.cancel_requested
                or job.status is not JobStatus.PENDING
            ):
                self._futures.pop(job_id, None)
                return
            job.status = JobStatus.DOWNLOADING
            job.started_at = utcnow()
            url = job.url
            self._persist(job)
        self._notify(job_id)
        logger.info("Download started", extra={"event": "job_started", "job_id": job_id})

        work_dir = self._work_dir(job_id)
        try:
            result = self.downloader.download(
                url,
                work_dir,
                on_metadata=lambda meta: self._on_metadata(job_id, meta),
                on_progress=lambda upd: self._on_progress(job_id, upd),
                should_cancel=lambda: self._cancel_requested(job_id),
            )
            if self._cancel_requested(job_id):
                raise DownloadCancelledError("Download cancelled")
            final_path = self._store_result(job_id, result.file_path, result.filename)
            filename = final_path.name
        except DownloadCancelledError:
            self._finish(job_id, JobStatus.CANCELLED)
            logger.info("Download stopped", extra={"event": "job_stopped", "job_id": job_id})
        except DownloaderError as exc:
            self._finish(job_id, JobStatus.FAILED, error=str(exc))
            logger.warning("Download failed: %s", exc, extra={"event": "job_failed", "job_id": job_id})
        except Exception:
            logger.exception("Unexpected failure in download job", extra={"event": "job_failed", "job_id": job_id})
            self._finish(job_id, JobStatus.FAILED, error="Unexpected internal error during download.")
        else:
            with self._lock:
                job = self._jobs.get(job_id)
                still_wanted = job is not None and not job.cancel_requested
                if still_wanted:
                    job.status = JobStatus.COMPLETED
                    job.completed_at = utcnow()
                    job.file_path = final_path
                    job.filename = filename
                    job.file_size = final_path.stat().st_size
                    job.progress = 100.0
                    job.downloaded_bytes = job.file_size
                    job.total_bytes = job.file_size
                    job.speed = None
                    job.eta = None
                    job.stream_path = None
                    job.error = None
                    if result.metadata.title:
                        job.title = result.metadata.title
                    if result.metadata.thumbnail:
                        job.thumbnail = result.metadata.thumbnail
                    self._persist(job)
            if still_wanted:
                self._notify(job_id)
                logger.info(
                    "Download completed (%d bytes)", final_path.stat().st_size,
                    extra={"event": "job_completed", "job_id": job_id},
                )
            else:  # cancelled/deleted in the instant after completion
                self._remove_tree(self._job_dir(job_id), self.download_dir)
        finally:
            self._remove_tree(work_dir, self.temp_dir)
            with self._lock:
                self._futures.pop(job_id, None)

    def _store_result(self, job_id: str, source: Path, filename: str) -> Path:
        source = Path(source).resolve()
        work_dir = self._work_dir(job_id)
        if not self._inside(source, work_dir) or not source.is_file():
            raise DownloaderError("The download did not produce a valid file.")
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        # Defence in depth: never trust the name handed back by the engine.
        stem, dot, ext = filename.rpartition(".")
        if not dot:
            stem, ext = filename, source.suffix
        target = job_dir / f"{safe_filename(stem)}.{safe_extension(ext or source.suffix)}"
        if not self._inside(target, job_dir):
            raise DownloaderError("Unsafe output filename.")
        shutil.move(str(source), str(target))
        return target

    def _finish(self, job_id: str, status: JobStatus, error: str | None = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            if not job.status.is_terminal:  # keep cancelled/interrupted
                job.status = status
                job.completed_at = utcnow()
                if status is JobStatus.FAILED:
                    job.error = error
            job.speed = None
            job.eta = None
            job.stream_path = None
            self._persist(job)
        self._notify(job_id)
