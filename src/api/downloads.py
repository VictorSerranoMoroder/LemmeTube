"""HTTP routes. Handlers only validate input and delegate to the DownloadManager."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from core.validation import InvalidURLError
from models.download import (
    DeleteResponse,
    DependencyStatus,
    DownloadJobResponse,
    DownloadListResponse,
    DownloadRequest,
    ErrorResponse,
    HealthResponse,
)
from services.download_manager import (
    LOCAL_ACTOR,
    Actor,
    DownloadManager,
    JobNotFoundError,
    JobNotReadyError,
    ManagerClosedError,
    NotAllowedError,
    PersistenceError,
    QueueFullError,
)

APP_VERSION = "1.3.0"

# Live stream tailing.
STREAM_CHUNK_SIZE = 256 * 1024
STREAM_POLL_SECONDS = 0.5

# Server-Sent Events tuning.
SSE_HEARTBEAT_SECONDS = 15.0   # comment line keeping proxies from closing idle streams
SSE_MIN_INTERVAL_SECONDS = 0.25  # coalesce bursts of progress updates
SSE_RETRY_MS = 3000            # browser reconnection delay hint

router = APIRouter(prefix="/api")

_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Download not found"}}


def get_manager(request: Request) -> DownloadManager:
    return request.app.state.manager


def get_actor(request: Request) -> Actor:
    """The caller's identity for ownership checks (enforced by the manager).

    With ``AUTH_ENABLED=false`` every request is the implicit local admin
    (``LOCAL_ACTOR``), which sees every job: single-user mode is unchanged.
    """
    if getattr(request.app.state, "auth", None) is None:
        return LOCAL_ACTOR
    user = getattr(request.state, "user", None)
    if user is None:  # pragma: no cover - AuthMiddleware already answers 401
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return Actor(user_id=user.id, is_admin=bool(user.is_admin), username=user.username)


class EventStreams:
    """Registry of open SSE streams so they can be ended on server shutdown.

    Uvicorn waits for open connections before running the lifespan shutdown,
    so infinite event streams must be closed as soon as a shutdown starts.
    ``close_all`` may be called from a signal handler: no locks are taken.
    """

    def __init__(self) -> None:
        self.closing = False
        self._wakers: set = set()

    def register(self, wake) -> None:
        self._wakers.add(wake)

    def unregister(self, wake) -> None:
        self._wakers.discard(wake)

    def close_all(self) -> None:
        self.closing = True
        for wake in list(self._wakers):
            wake()

    def __len__(self) -> int:
        return len(self._wakers)


def get_event_streams(request: Request) -> EventStreams:
    streams = getattr(request.app.state, "event_streams", None)
    if streams is None:
        streams = request.app.state.event_streams = EventStreams()
    return streams


def _not_found(job_id: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Download {job_id!r} not found")


@router.post(
    "/downloads",
    response_model=DownloadJobResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        422: {"model": ErrorResponse, "description": "Invalid URL"},
        429: {"model": ErrorResponse, "description": "Too many queued downloads"},
        503: {"model": ErrorResponse, "description": "Shutting down or database unavailable"},
    },
)
def create_download(
    payload: DownloadRequest,
    manager: DownloadManager = Depends(get_manager),
    actor: Actor = Depends(get_actor),
):
    try:
        return manager.create_job(payload.url, actor)
    except InvalidURLError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    except QueueFullError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from None
    except (ManagerClosedError, PersistenceError) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from None


@router.get(
    "/downloads",
    response_model=DownloadListResponse,
    responses={403: {"model": ErrorResponse, "description": "all=true requires an administrator"}},
)
def list_downloads(
    all: bool = Query(False, description="Admins only: list every user's downloads (with `owner`)"),  # noqa: A002
    manager: DownloadManager = Depends(get_manager),
    actor: Actor = Depends(get_actor),
):
    """The caller's downloads. Admins may pass ``all=true`` to see everyone's."""
    try:
        jobs = manager.list_jobs(actor, all_users=all)
    except NotAllowedError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    return DownloadListResponse(downloads=jobs, total=len(jobs))


@router.get("/downloads/{job_id}", response_model=DownloadJobResponse, responses=_NOT_FOUND)
def get_download(
    job_id: str,
    manager: DownloadManager = Depends(get_manager),
    actor: Actor = Depends(get_actor),
):
    try:
        return manager.get_job(job_id, actor)
    except JobNotFoundError:
        raise _not_found(job_id) from None


@router.delete("/downloads/{job_id}", response_model=DeleteResponse, responses=_NOT_FOUND)
def delete_download(
    job_id: str,
    manager: DownloadManager = Depends(get_manager),
    actor: Actor = Depends(get_actor),
):
    """Cancel an active download, or remove a finished one and its file.

    Admins removing another user's download always remove it (an active one is
    cancelled first). Other users' downloads are reported as 404.
    """
    try:
        action, job = manager.delete_job(job_id, actor)
    except JobNotFoundError:
        raise _not_found(job_id) from None
    except PersistenceError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from None
    return DeleteResponse(id=job_id, action=action, job=job)


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


@router.get(
    "/downloads/{job_id}/events",
    response_class=StreamingResponse,
    responses={
        **_NOT_FOUND,
        200: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events stream"},
    },
)
async def download_events(
    job_id: str,
    manager: DownloadManager = Depends(get_manager),
    streams: EventStreams = Depends(get_event_streams),
    actor: Actor = Depends(get_actor),
):
    """Stream job updates as Server-Sent Events.

    * ``job``: the full job snapshot (same schema as ``GET /downloads/{id}``),
      sent immediately and after every change (bursts are coalesced).
    * ``deleted``: the job no longer exists.

    The stream ends after the job reaches a terminal state (completed, failed,
    cancelled) or is deleted; clients should close their EventSource then.
    It also ends when the server shuts down (clients reconnect).
    """
    if streams.closing:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Server is shutting down")
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def on_change() -> None:  # runs on a worker thread
        try:
            loop.call_soon_threadsafe(changed.set)
        except RuntimeError:  # event loop already closed
            pass

    try:
        # Subscribe before taking the first snapshot so no change is missed.
        unsubscribe = manager.subscribe(job_id, on_change, actor)
        snapshot = manager.get_job(job_id, actor)
    except JobNotFoundError:
        raise _not_found(job_id) from None

    streams.register(on_change)

    async def stream() -> AsyncIterator[str]:
        nonlocal snapshot
        try:
            yield f"retry: {SSE_RETRY_MS}\n\n"
            while True:
                yield _sse("job", snapshot.model_dump_json())
                if snapshot.status.is_terminal:
                    return
                while True:
                    try:
                        await asyncio.wait_for(changed.wait(), timeout=SSE_HEARTBEAT_SECONDS)
                        break
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                if streams.closing:
                    return
                await asyncio.sleep(SSE_MIN_INTERVAL_SECONDS)
                changed.clear()
                if streams.closing:
                    return
                try:
                    snapshot = manager.get_job(job_id, actor)
                except JobNotFoundError:
                    yield _sse("deleted", f'{{"id": "{job_id}"}}')
                    return
        finally:
            streams.unregister(on_change)
            unsubscribe()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.api_route(
    "/downloads/{job_id}/file",
    methods=["GET", "HEAD"],
    response_class=FileResponse,
    responses={
        **_NOT_FOUND,
        409: {"model": ErrorResponse, "description": "Download not completed"},
        200: {"content": {"application/octet-stream": {}}, "description": "The video file"},
    },
)
def get_download_file(
    job_id: str,
    manager: DownloadManager = Depends(get_manager),
    actor: Actor = Depends(get_actor),
):
    try:
        path, filename = manager.get_file(job_id, actor)
    except JobNotFoundError:
        raise _not_found(job_id) from None
    except JobNotReadyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
    media_type = "video/mp4" if path.suffix.lower() == ".mp4" else "application/octet-stream"
    # Starlette encodes the filename (RFC 5987) in Content-Disposition.
    return FileResponse(path, media_type=media_type, filename=filename, content_disposition_type="attachment")


@router.get(
    "/downloads/{job_id}/stream",
    responses={
        **_NOT_FOUND,
        409: {"model": ErrorResponse, "description": "Nothing playable yet"},
        200: {"content": {"video/mp4": {}}, "description": "The video, also while it is downloading"},
    },
)
async def stream_download(
    job_id: str,
    manager: DownloadManager = Depends(get_manager),
    streams: EventStreams = Depends(get_event_streams),
    actor: Actor = Depends(get_actor),
):
    """Play a video in the browser.

    Completed downloads are served inline with HTTP range support (seeking).
    While a download is running, the growing fragmented MP4 is streamed as it
    is written; the response ends when the download finishes.
    """
    if streams.closing:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Server is shutting down")
    for _attempt in range(3):
        try:
            source = manager.get_stream(job_id, actor)
        except JobNotFoundError:
            raise _not_found(job_id) from None
        except JobNotReadyError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
        if not source.live:
            return FileResponse(
                source.path,
                media_type=source.media_type,
                filename=source.filename,
                content_disposition_type="inline",
                headers={"Cache-Control": "no-cache"},
            )
        try:
            handle = open(source.path, "rb")  # noqa: SIM115 - closed by the generator
            break
        except FileNotFoundError:  # just finished and moved: look again
            await asyncio.sleep(0.1)
    else:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="The video cannot be played right now.")

    async def tail() -> AsyncIterator[bytes]:
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, STREAM_CHUNK_SIZE)
                if chunk:
                    yield chunk
                    continue
                if streams.closing:
                    return
                if not manager.is_downloading(job_id):
                    # The writer has finished: send whatever is left, then stop.
                    while chunk := await asyncio.to_thread(handle.read, STREAM_CHUNK_SIZE):
                        yield chunk
                    return
                await asyncio.sleep(STREAM_POLL_SECONDS)
        finally:
            handle.close()

    return StreamingResponse(
        tail(),
        media_type=source.media_type,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Accept-Ranges": "none"},
        background=BackgroundTask(handle.close),  # also closed if the body never started
    )


@router.get("/health", response_model=HealthResponse)
def health(request: Request, manager: DownloadManager = Depends(get_manager)):
    downloader = manager.downloader
    ffmpeg = bool(getattr(downloader, "ffmpeg_path", None) or shutil.which("ffmpeg"))
    node = bool(getattr(downloader, "node_path", None) or shutil.which("node"))
    if node and hasattr(downloader, "node_supported"):
        node = downloader.node_supported()  # yt-dlp needs a recent Node.js
    try:
        from yt_dlp.version import __version__ as ytdlp_version
    except Exception:  # pragma: no cover
        ytdlp_version = None
    writable = os.access(manager.download_dir, os.W_OK)
    database = manager.database_available
    stats = manager.stats()
    healthy = ffmpeg and node and writable and database and ytdlp_version is not None
    return HealthResponse(
        status="ok" if healthy else "degraded",
        version=APP_VERSION,
        dependencies=DependencyStatus(
            ffmpeg=ffmpeg, nodejs=node, yt_dlp_version=ytdlp_version, database=database
        ),
        download_dir_writable=writable,
        max_concurrent_downloads=manager.settings.max_concurrent_downloads,
        max_download_size=manager.settings.max_download_size,
        max_queued_downloads=manager.settings.max_queued_downloads,
        live_streaming=manager.settings.live_streaming,
        active_downloads=stats["active"],
        pending_downloads=stats["pending"],
        total_jobs=stats["total"],
    )
