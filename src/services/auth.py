"""Username/password authentication and login sessions.

``AuthService`` wraps ``UserRepository`` with the security rules:

* passwords are hashed with scrypt (``core.passwords``) before storage;
* login attempts are throttled per client address and per username;
* sessions are random 256-bit tokens (only their SHA-256 is stored) with a
  fixed lifetime, so they survive restarts but a database leak does not
  grant access.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from core.config import Settings
from core.passwords import (
    PasswordPolicyError,
    dummy_verify,
    hash_password,
    needs_rehash,
    validate_password,
    verify_password,
)
from services.job_repository import DatabaseError
from services.user_repository import User, UserExistsError, UserRepository

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}$")

# Throttling: at most MAX_FAILURES failed logins per window per client / username.
MAX_FAILURES = 10
FAILURE_WINDOW_SECONDS = 15 * 60

__all__ = [
    "AuthError", "AuthService", "LoginThrottled", "PasswordPolicyError", "SetupClosedError",
    "User", "UserExistsError", "validate_username",
]


class AuthError(Exception):
    """Wrong credentials (deliberately vague)."""


class LoginThrottled(Exception):
    def __init__(self, retry_after: int):
        super().__init__("Too many failed login attempts. Try again later.")
        self.retry_after = retry_after


class SetupClosedError(Exception):
    """First-run setup is only possible while no account exists."""


def validate_username(username: str) -> str:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise PasswordPolicyError(
            "Username must be 1-64 characters: letters, digits and . _ @ - (starting with a letter or digit)"
        )
    return username


class LoginThrottle:
    """Sliding-window counter of failed logins (in memory, per key)."""

    def __init__(self, max_failures: int = MAX_FAILURES, window: float = FAILURE_WINDOW_SECONDS,
                 clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float] | None:
        entries = self._failures.get(key)
        if entries is None:
            return None
        while entries and entries[0] <= now - self.window:
            entries.popleft()
        if not entries:
            del self._failures[key]
            return None
        return entries

    def retry_after(self, *keys: str) -> int:
        """Seconds until a new attempt is allowed (0: allowed now)."""
        now = self.clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                entries = self._prune(key, now)
                if entries is not None and len(entries) >= self.max_failures:
                    wait = max(wait, entries[0] + self.window - now)
        return int(wait) + 1 if wait > 0 else 0

    def failure(self, *keys: str) -> None:
        now = self.clock()
        with self._lock:
            if len(self._failures) > 10_000:  # bound memory under a spray attack
                for key in list(self._failures):
                    self._prune(key, now)
            for key in keys:
                self._failures.setdefault(key, deque()).append(now)

    def success(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self._failures.pop(key, None)


class AuthService:
    def __init__(self, settings: Settings, repository: UserRepository | None = None):
        self.settings = settings
        self.repository = repository or UserRepository(settings.db_path, admin_username=settings.admin_username)
        self.throttle = LoginThrottle()
        self.session_ttl = timedelta(hours=settings.session_ttl_hours)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def open(self) -> None:
        self.repository.open()
        purged = self.repository.purge_expired_sessions()
        if purged:
            logger.info("Removed %d expired sessions", purged, extra={"event": "sessions_purged"})
        self._bootstrap_admin()
        if self.repository.count_users() == 0:
            logger.warning(
                "No user account exists yet: open the web UI to create the first one "
                "(or set ADMIN_USERNAME / ADMIN_PASSWORD).",
                extra={"event": "auth_setup_required"},
            )

    def close(self) -> None:
        self.repository.close()

    @property
    def available(self) -> bool:
        return self.repository.is_open

    def _bootstrap_admin(self) -> None:
        """Create (or re-sync) the account configured with ADMIN_USERNAME / ADMIN_PASSWORD.

        The environment is authoritative: if the account already exists but its
        password no longer matches ADMIN_PASSWORD (it was created through the web
        UI first, or the value in ``.env`` was changed), the stored hash is
        replaced and the account's sessions are signed out. Remove ADMIN_PASSWORD
        to manage the password from the UI / CLI instead.

        The ADMIN_USERNAME account is always an active admin: an existing account
        with that name is promoted (and re-enabled) at every start-up, with or
        without ADMIN_PASSWORD. This doubles as a recovery path.
        """
        username, password = self.settings.admin_username, self.settings.admin_password
        if not username:
            return
        try:
            username = validate_username(username)
            if password:
                validate_password(password)
        except PasswordPolicyError as exc:
            logger.error("Invalid ADMIN_USERNAME / ADMIN_PASSWORD: %s", exc,
                         extra={"event": "auth_bootstrap_failed"})
            raise
        user = self.repository.get_user(username)
        if user is None:
            if not password:
                logger.warning("ADMIN_USERNAME is set but ADMIN_PASSWORD is not: no account created",
                               extra={"event": "auth_bootstrap_skipped"})
                return
            self.repository.create_user(username, hash_password(password), is_admin=True)
            logger.info("Created admin %r from ADMIN_USERNAME / ADMIN_PASSWORD", username,
                        extra={"event": "user_created", "username": username, "actor": "bootstrap"})
            return
        if password and not verify_password(password, user.password_hash):
            self.repository.set_password(user.id, hash_password(password))
            logger.warning("Password of %r reset from ADMIN_PASSWORD (its sessions were signed out)",
                           username, extra={"event": "password_changed"})
        # The environment is authoritative for this account: it is always an
        # active admin (this is also the recovery path for a locked-out admin).
        if not user.is_admin:
            self.repository.set_admin(user.id, True)
            logger.warning("Promoted %r to admin (ADMIN_USERNAME)", username,
                           extra={"event": "user_promoted", "username": username, "actor": "bootstrap"})
        if not user.is_active:
            self.repository.set_active(user.id, True)
            logger.warning("Re-enabled %r (ADMIN_USERNAME)", username,
                           extra={"event": "user_enabled", "username": username, "actor": "bootstrap"})

    # ------------------------------------------------------------------ #
    # Accounts
    # ------------------------------------------------------------------ #
    def setup_required(self) -> bool:
        return self.repository.count_users() == 0

    def create_user(self, username: str, password: str) -> User:
        username = validate_username(username)
        validate_password(password)
        return self.repository.create_user(username, hash_password(password))

    def create_first_user(self, username: str, password: str) -> User:
        if not self.setup_required():  # cheap rejection before hashing
            raise SetupClosedError("An account already exists. Sign in instead.")
        username = validate_username(username)
        validate_password(password)
        try:
            user = self.repository.create_user(username, hash_password(password), only_if_empty=True,
                                               is_admin=True)
        except UserExistsError:
            raise SetupClosedError("An account already exists. Sign in instead.") from None
        logger.info("Created first user %r (admin) via setup", username,
                    extra={"event": "user_created", "username": username, "actor": "setup"})
        return user

    def change_password(self, user: User, current: str, new: str, *, keep_session: str | None = None) -> None:
        if not verify_password(current, self.repository.get_user_by_id(user.id).password_hash):
            raise AuthError("Current password is incorrect")
        validate_password(new)
        self.repository.set_password(user.id, hash_password(new), keep_session=keep_session)
        logger.info("Password changed for %r", user.username, extra={"event": "password_changed"})

    # ------------------------------------------------------------------ #
    # Authentication
    # ------------------------------------------------------------------ #
    def authenticate(self, username: str, password: str, client: str | None = None) -> User:
        """Check credentials; raises ``AuthError`` or ``LoginThrottled``."""
        username = (username or "").strip()
        keys = [f"user:{username.lower()[:64]}"] + ([f"ip:{client}"] if client else [])
        wait = self.throttle.retry_after(*keys)
        if wait:
            logger.warning("Login throttled", extra={"event": "login_throttled"})
            raise LoginThrottled(wait)
        user = self.repository.get_user(username) if username else None
        if user is None:
            dummy_verify(password or "")
            ok = False
        else:
            # Disabled accounts get the same vague error as a wrong password
            # (the hash is still verified so timing does not reveal the state).
            ok = verify_password(password or "", user.password_hash) and user.is_active
        if not ok:
            self.throttle.failure(*keys)
            logger.warning("Failed login attempt", extra={"event": "login_failed"})
            raise AuthError("Invalid username or password")
        self.throttle.success(*keys)
        if needs_rehash(user.password_hash):
            try:
                self.repository.update_hash(user.id, hash_password(password))
            except DatabaseError:  # pragma: no cover - best effort
                pass
        return user

    def login(self, username: str, password: str, client: str | None = None) -> tuple[User, str]:
        """Authenticate and open a session; returns (user, session token)."""
        user = self.authenticate(username, password, client)
        token = secrets.token_urlsafe(32)
        self.repository.create_session(user.id, token, datetime.now(timezone.utc) + self.session_ttl)
        self.repository.touch_login(user.id)
        logger.info("User %r logged in", user.username, extra={"event": "login"})
        return user, token

    def session_user(self, token: str | None) -> User | None:
        if not token or len(token) > 256:
            return None
        return self.repository.get_session_user(token)

    def logout(self, token: str | None) -> None:
        if token and len(token) <= 256:
            self.repository.delete_session(token)
