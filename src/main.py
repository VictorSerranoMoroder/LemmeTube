"""FastAPI application entry point.

Run with:  uvicorn main:app --app-dir src
      or:  python src/main.py            (uses HOST / PORT)
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from api.auth import AuthMiddleware, has_credentials, strip_credentials
from api.auth import page_router as auth_page_router
from api.auth import router as auth_router
from api.downloads import APP_VERSION, EventStreams, router
from api.users import router as users_router
from core.config import Settings, configure_logging, get_settings
from core.security import SecurityMiddleware
from services.auth import AuthService
from services.download_manager import DownloadManager
from services.downloader import Downloader, YtDlpDownloader
from services.job_repository import DatabaseError

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

_EXIT_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _on_exit_signal(callback: Callable[[], None]) -> Callable[[], None]:
    """Run ``callback`` when SIGINT/SIGTERM arrives, then defer to the server's
    own handler (uvicorn's graceful shutdown). Returns a restore function.

    Only possible from the main thread; elsewhere (e.g. test clients) it is a no-op.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = {}
    for sig in _EXIT_SIGNALS:
        prev = signal.getsignal(sig)

        def handler(signum, frame, prev=prev):
            callback()
            if callable(prev):
                prev(signum, frame)
            elif prev != signal.SIG_IGN:  # default action: re-deliver without us
                signal.signal(signum, signal.SIG_DFL)
                signal.raise_signal(signum)

        try:
            signal.signal(sig, handler)
            previous[sig] = prev
        except (ValueError, OSError):  # pragma: no cover
            pass

    def restore() -> None:
        for sig, prev in previous.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):  # pragma: no cover
                pass

    return restore


def _wire_ownership(auth: AuthService, manager: DownloadManager) -> None:
    """Let the manager name job owners, and give jobs without an owner (from
    before Phase 4 or from single-user mode) to the first active admin."""

    def owner_name(user_id: int) -> str | None:
        user = auth.repository.get_user_by_id(user_id)
        return user.username if user else None

    manager.owner_lookup = owner_name
    try:
        admins = [u for u in auth.repository.list_users() if u.is_admin and u.is_active]
    except DatabaseError:
        return
    if admins:
        manager.adopt_unowned_jobs(min(admins, key=lambda u: u.id).id)


class _PendingAuth:
    """Placeholder until the lifespan has opened the user database."""

    available = False


def create_app(settings: Settings | None = None, downloader: Downloader | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level, settings.log_format)
        engine = downloader or YtDlpDownloader(
            max_filesize=settings.max_download_size,
            live_stream=settings.live_streaming,
        )
        missing = getattr(engine, "dependency_problems", getattr(engine, "missing_dependencies", lambda: []))()
        if missing:
            logger.warning(
                "Missing dependencies: %s. Downloads will fail until installed.", ", ".join(missing),
                extra={"event": "dependency_missing"},
            )
        auth = None
        if settings.auth_enabled:
            auth = AuthService(settings)
            try:
                auth.open()
            except DatabaseError:
                # Fail closed: every protected route answers 503 until fixed.
                logger.error("Authentication unavailable: the user database cannot be opened",
                             extra={"event": "auth_unavailable"})
        else:
            logger.warning("AUTH_ENABLED=false: anyone who can reach the server can use it",
                           extra={"event": "auth_disabled"})
        app.state.auth = auth
        manager = DownloadManager(settings, engine)
        app.state.manager = manager
        if auth is not None and auth.available:
            _wire_ownership(auth, manager)
        streams = app.state.event_streams = EventStreams()
        # End open SSE streams as soon as shutdown starts; otherwise the server
        # would wait forever for those connections before shutting down.
        restore_signals = _on_exit_signal(streams.close_all)
        logger.info(
            "LemmeTube %s started (max_concurrent=%d, max_queued=%d, max_size=%d, live_streaming=%s, "
            "public_clients=%s, auth=%s)",
            APP_VERSION,
            settings.max_concurrent_downloads,
            settings.max_queued_downloads,
            settings.max_download_size,
            settings.live_streaming,
            settings.allow_public_clients,
            settings.auth_enabled,
            extra={"event": "startup"},
        )
        try:
            yield
        finally:
            logger.info("LemmeTube shutting down", extra={"event": "shutdown"})
            streams.close_all()
            restore_signals()
            manager.shutdown(wait=True)
            if auth is not None:
                auth.close()
            logger.info("LemmeTube stopped", extra={"event": "stopped"})

    app = FastAPI(title="LemmeTube", version=APP_VERSION, lifespan=lifespan)
    # Fail closed: requests arriving before the lifespan ran are treated as
    # "auth enabled but unavailable" rather than unauthenticated access.
    app.state.auth = _PendingAuth() if settings.auth_enabled else None
    app.include_router(auth_router)
    app.include_router(auth_page_router)
    app.include_router(router)
    app.include_router(users_router)
    # Middleware added last runs first: network checks, then authentication.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        SecurityMiddleware,
        allow_public_clients=settings.allow_public_clients,
        trusted_hosts=settings.trusted_hosts,
    )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # Never leak exception details (paths, SQL, ...) to clients.
        logger.error(
            "Unhandled error on %s %s", request.method, request.url.path,
            exc_info=exc, extra={"event": "unhandled_exception"},
        )
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    # Web frontend: static assets under /static, dashboard at the root.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    def _without_credentials(request: Request) -> RedirectResponse | None:
        """Redirect to the same page minus credential parameters, if any are present."""
        query = request.url.query
        if not has_credentials(query):
            return None
        clean = strip_credentials(query)
        # Relative target: same page (works behind a reverse proxy sub-path too).
        target = "./" if request.url.path.endswith("/") else request.url.path.rsplit("/", 1)[-1]
        return RedirectResponse(target + (f"?{clean}" if clean else ""), 303,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/", include_in_schema=False)
    def index(request: Request):
        return _without_credentials(request) or FileResponse(
            STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request):
        return _without_credentials(request) or FileResponse(
            STATIC_DIR / "login.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    _settings = get_settings()
    uvicorn.run(
        app,
        host=_settings.host,
        port=_settings.port,
        log_level=_settings.log_level.lower(),
        timeout_graceful_shutdown=5,
        server_header=False,
    )
