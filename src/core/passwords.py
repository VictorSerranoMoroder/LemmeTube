"""Password hashing with scrypt (standard library only).

Hashes are self-describing strings so the cost parameters can be raised later
without invalidating stored hashes::

    scrypt$<n>$<r>$<p>$<salt (base64)>$<hash (base64)>

Plain-text passwords are never stored or logged; only these strings go to the
database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

ALGORITHM = "scrypt"
# OWASP-recommended minimum for scrypt: N=2^17, r=8, p=1 (128 MiB, ~0.1-0.3 s).
# 2^15 keeps logins fast on small home servers (Raspberry Pi) while staying
# far beyond the reach of GPU brute force for decent passwords.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
HASH_BYTES = 32

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024


class PasswordPolicyError(ValueError):
    """The password does not satisfy the policy (message is safe to show)."""


def validate_password(password: str) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters long")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen,
        maxmem=256 * r * (n + p + 2) * 2,  # room for the parameters actually stored
    )


def hash_password(password: str) -> str:
    """Return a salted scrypt hash string for ``password``."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, HASH_BYTES)
    return f"{ALGORITHM}${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def _parse(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    algorithm, n, r, p, salt, digest = encoded.split("$")
    if algorithm != ALGORITHM:
        raise ValueError("unsupported algorithm")
    n_i, r_i, p_i = int(n), int(r), int(p)
    # Refuse absurd parameters from a tampered database (memory exhaustion).
    # scrypt needs about 128 * n * r bytes: cap it at 256 MiB.
    if not (2 <= n_i and n_i & (n_i - 1) == 0 and 1 <= r_i <= 32 and 1 <= p_i <= 16 and n_i * r_i <= 2**21):
        raise ValueError("invalid parameters")
    return n_i, r_i, p_i, _unb64(salt), _unb64(digest)


def verify_password(password: str, encoded: str | None) -> bool:
    """Constant-time check of ``password`` against a stored hash string."""
    if not encoded or not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        n, r, p, salt, digest = _parse(encoded)
    except (ValueError, TypeError):
        return False
    candidate = _scrypt(password, salt, n, r, p, len(digest))
    return hmac.compare_digest(candidate, digest)


def needs_rehash(encoded: str) -> bool:
    """True when the hash uses weaker parameters than the current defaults."""
    try:
        n, r, p, _, digest = _parse(encoded)
    except (ValueError, TypeError):
        return True
    return (n, r, p, len(digest)) != (SCRYPT_N, SCRYPT_R, SCRYPT_P, HASH_BYTES)


# Verified when a username does not exist so response timing does not reveal
# which accounts exist.
_DUMMY_HASH: str | None = None


def dummy_verify(password: str) -> None:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY_HASH)
