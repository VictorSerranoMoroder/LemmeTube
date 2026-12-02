"""Authentication: login/logout routes and the middleware guarding everything else.

Browsers authenticate with an HttpOnly session cookie set by
``POST /api/auth/login``; scripts may instead send HTTP Basic credentials
(``curl -u user:password``). Only the health probe, the login page, static
assets and the ``/api/auth`` endpoints are reachable without logging in.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.passwords import MAX_PASSWORD_LENGTH, PasswordPolicyError
from services.auth import AuthError, AuthService, LoginThrottled, SetupClosedError, User
from services.job_repository import DatabaseError

logger = logging.getLogger(__name__)

SESSION_COOKIE = "lemmetube_session"

# Reachable without authentication (paths relative to the application root).
PUBLIC_PATHS = frozenset({
    "/login",
    "/api/health",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/setup",
    "/favicon.ico",
})
PUBLIC_PREFIXES = ("/static/",)
# Pages a browser navigates to: send unauthenticated visitors to the login page.
LOGIN_REDIRECT_PATHS = frozenset({"/", "/docs", "/redoc"})
# Query parameters that must never survive in a URL (browser history, server and
# proxy logs, Referer headers): a login form submitted as GET would put them there.
CREDENTIAL_PARAMS = frozenset({
    "username", "password", "password-confirm", "password_confirm",
    "current_password", "new_password",
})
MAX_FORM_BYTES = 8 * 1024


def strip_credentials(query: str) -> str:
    """Return ``query`` without credential parameters (other parameters are kept)."""
    if not query:
        return ""
    pairs = parse_qsl(query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k.lower() not in CREDENTIAL_PARAMS]
    return query if len(kept) == len(pairs) else urlencode(kept)


def has_credentials(query: str) -> bool:
    return any(k.lower() in CREDENTIAL_PARAMS for k, _ in parse_qsl(query, keep_blank_values=True))


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class Credentials(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)


class PasswordChange(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)


class AuthStatus(BaseModel):
    auth_enabled: bool
    authenticated: bool
    username: str | None = None
    is_admin: bool = False
    setup_required: bool = False


class LoginResponse(BaseModel):
    username: str


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def get_auth(request: Request) -> AuthService | None:
    return getattr(request.app.state, "auth", None)


def _require_service(request: Request) -> AuthService:
    auth = get_auth(request)
    if auth is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Authentication is disabled")
    if not auth.available:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The user database is unavailable")
    return auth


def _client(request: Request) -> str | None:
    return request.client.host if request.client else None


def _cookie_path(request: Request) -> str:
    return (request.scope.get("root_path") or "").rstrip("/") + "/"


def _set_session_cookie(request: Request, response: Response, auth: AuthService, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(auth.session_ttl.total_seconds()),
        path=_cookie_path(request),
        httponly=True,
        # Lax (not Strict) so links shared into the app (?url=...) keep the session;
        # cross-site POSTs are blocked by SecurityMiddleware anyway.
        samesite="lax",
        secure=auth.settings.cookie_secure or request.url.scheme == "https",
    )


def _clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path=_cookie_path(request), httponly=True, samesite="lax")


def _login_and_respond(request: Request, response: Response, auth: AuthService,
                       username: str, password: str) -> LoginResponse:
    try:
        user, token = auth.login(username, password, _client(request))
    except LoginThrottled as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc), headers={"Retry-After": str(exc.retry_after)},
        ) from None
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from None
    except DatabaseError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The user database is unavailable") from None
    old = request.cookies.get(SESSION_COOKIE)
    if old:  # session fixation: never keep a pre-login token around
        try:
            auth.logout(old)
        except DatabaseError:  # pragma: no cover
            pass
    _set_session_cookie(request, response, auth, token)
    return LoginResponse(username=user.username)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/status", response_model=AuthStatus)
def auth_status(request: Request):
    auth = get_auth(request)
    if auth is None:
        # Single-user mode: every request acts as one implicit local admin.
        return AuthStatus(auth_enabled=False, authenticated=True, is_admin=True)
    if not auth.available:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The user database is unavailable")
    user = auth.session_user(request.cookies.get(SESSION_COOKIE))
    return AuthStatus(
        auth_enabled=True,
        authenticated=user is not None,
        username=user.username if user else None,
        is_admin=bool(user and user.is_admin),
        setup_required=user is None and auth.setup_required(),
    )


@router.post("/login", response_model=LoginResponse,
             responses={401: {"description": "Invalid credentials"}, 429: {"description": "Too many attempts"}})
def login(payload: Credentials, request: Request, response: Response):
    auth = _require_service(request)
    return _login_and_respond(request, response, auth, payload.username, payload.password)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response):
    auth = get_auth(request)
    token = request.cookies.get(SESSION_COOKIE)
    if auth is not None and auth.available and token:
        try:
            auth.logout(token)
        except DatabaseError:  # pragma: no cover
            pass
    _clear_session_cookie(request, response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/setup", response_model=LoginResponse, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "An account already exists"}})
def setup(payload: Credentials, request: Request, response: Response):
    """Create the first account. Only possible while no account exists."""
    auth = _require_service(request)
    try:
        first = auth.create_first_user(payload.username, payload.password)
    except SetupClosedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    manager = getattr(request.app.state, "manager", None)
    if manager is not None:
        # Downloads made before any account existed belong to the first admin.
        manager.adopt_unowned_jobs(first.id)
    return _login_and_respond(request, response, auth, payload.username, payload.password)


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT,
             responses={401: {"description": "Not logged in"}, 403: {"description": "Wrong current password"}})
def change_password(payload: PasswordChange, request: Request, response: Response):
    """Change the current user's password; other sessions are logged out."""
    auth = _require_service(request)
    user: User | None = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    try:
        auth.change_password(user, payload.current_password, payload.new_password,
                             keep_session=request.cookies.get(SESSION_COOKIE))
    except AuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --------------------------------------------------------------------------- #
# Login page form fallback
# --------------------------------------------------------------------------- #
page_router = APIRouter(include_in_schema=False)


@page_router.post("/login")
async def login_form(request: Request):
    """Handle the login form when it is submitted natively (before or without JavaScript).

    The form uses ``method="post"`` so credentials travel in the request body and
    never end up in the URL. Errors redirect back to the login page with a code only.
    """
    body = await request.body()
    fields = dict(parse_qsl(body[:MAX_FORM_BYTES].decode("utf-8", "replace"), keep_blank_values=True))
    username = fields.get("username", "").strip()[:64]
    password = fields.get("password", "")[:MAX_PASSWORD_LENGTH]
    auth = get_auth(request)
    if auth is None:
        return RedirectResponse("./", status.HTTP_303_SEE_OTHER)
    error = None
    redirect = RedirectResponse("./", status.HTTP_303_SEE_OTHER, headers={"Cache-Control": "no-store"})
    if not auth.available:
        error = "unavailable"
    elif not username or not password:
        error = "invalid"
    else:
        try:
            await run_in_threadpool(_login_and_respond, request, redirect, auth, username, password)
        except HTTPException as exc:
            error = {429: "throttled", 503: "unavailable"}.get(exc.status_code, "invalid")
    if error:
        return RedirectResponse(f"login?error={error}", status.HTTP_303_SEE_OTHER,
                                headers={"Cache-Control": "no-store"})
    return redirect


# --------------------------------------------------------------------------- #
# Middleware
# --------------------------------------------------------------------------- #
def _parse_cookie(header: str, name: str) -> str | None:
    for part in header.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value.strip().strip('"') or None
    return None


def _parse_basic(header: str) -> tuple[str, str] | None:
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic" or not value:
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    return (username, password) if sep else None


class AuthMiddleware:
    """Pure ASGI guard: streaming responses (SSE, video) are not buffered."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        auth: AuthService | None = getattr(scope["app"].state, "auth", None) if "app" in scope else None
        if auth is None:  # authentication disabled
            await self.app(scope, receive, send)
            return

        root = scope.get("root_path") or ""
        path = scope.get("path", "")
        if root and path.startswith(root):
            path = path[len(root):] or "/"
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return

        if not auth.available:
            await self._json(send, 503, "The user database is unavailable.")
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        user = None
        try:
            token = _parse_cookie(headers.get("cookie", ""), SESSION_COOKIE)
            if token:
                user = await run_in_threadpool(auth.session_user, token)
            if user is None and (basic := _parse_basic(headers.get("authorization", ""))):
                client = scope.get("client")
                try:
                    user = await run_in_threadpool(auth.authenticate, *basic, client[0] if client else None)
                except LoginThrottled as exc:
                    await self._json(send, 429, str(exc), [(b"retry-after", str(exc.retry_after).encode())])
                    return
                except AuthError:
                    user = None
        except DatabaseError:
            await self._json(send, 503, "The user database is unavailable.")
            return

        if user is None:
            if scope.get("method") in ("GET", "HEAD") and path in LOGIN_REDIRECT_PATHS:
                # Keep the query string: links shared to the app (?url=...) survive the login.
                query = strip_credentials(scope.get("query_string", b"").decode("latin-1"))
                await self._redirect(send, f"{root.rstrip('/')}/login" + (f"?{query}" if query else ""))
            else:
                await self._json(send, 401, "Authentication required.",
                                 [(b"www-authenticate", b'Session realm="LemmeTube"')])
            return

        scope.setdefault("state", {})["user"] = user
        await self.app(scope, receive, send)

    @staticmethod
    async def _json(send, code: int, detail: str, extra: list[tuple[bytes, bytes]] | None = None) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start",
            "status": code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *(extra or []),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _redirect(send, location: str) -> None:
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [(b"location", location.encode("latin-1")), (b"content-length", b"0"),
                        (b"cache-control", b"no-store")],
        })
        await send({"type": "http.response.body", "body": b""})
