"""Validation helpers for user input and untrusted metadata."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

ALLOWED_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PATH_PREFIXES = ("shorts", "embed", "live", "v", "e")
MAX_URL_LENGTH = 2048


class InvalidURLError(ValueError):
    """Raised when a URL is not an accepted YouTube video URL."""


def extract_video_id(url: str) -> str:
    """Return the YouTube video id contained in ``url`` or raise InvalidURLError."""
    if not isinstance(url, str):
        raise InvalidURLError("URL must be a string")
    url = url.strip()
    if not url:
        raise InvalidURLError("URL must not be empty")
    if len(url) > MAX_URL_LENGTH:
        raise InvalidURLError("URL is too long")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise InvalidURLError("URL contains invalid characters")

    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError on invalid port
    except ValueError as exc:
        raise InvalidURLError("Malformed URL") from exc

    if parts.scheme.lower() not in ("http", "https"):
        raise InvalidURLError("Only http and https URLs are supported")
    if parts.username or parts.password:
        raise InvalidURLError("URLs with credentials are not allowed")
    if port not in (None, 80, 443):
        raise InvalidURLError("Custom ports are not allowed")

    host = (parts.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_HOSTS:
        raise InvalidURLError("Only YouTube URLs are supported")

    segments = [s for s in parts.path.split("/") if s]
    candidate: str | None = None
    if host.endswith("youtu.be"):
        if len(segments) == 1:
            candidate = segments[0]
    elif segments == ["watch"]:
        values = parse_qs(parts.query).get("v")
        if values:
            candidate = values[0]
    elif len(segments) == 2 and segments[0] in _PATH_PREFIXES:
        candidate = segments[1]

    if candidate is None:
        raise InvalidURLError("URL does not point to a single YouTube video")
    if not VIDEO_ID_RE.match(candidate):
        raise InvalidURLError("Invalid YouTube video id")
    return candidate


def normalize_youtube_url(url: str) -> str:
    """Validate ``url`` and return a canonical single-video URL.

    Normalizing drops any playlist/tracking parameters, so the URL handed to
    yt-dlp can only ever reference one video.
    """
    return f"https://www.youtube.com/watch?v={extract_video_id(url)}"


_UNSAFE_CHARS_RE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
MAX_FILENAME_STEM = 150


def safe_filename(name: str | None, fallback: str = "video") -> str:
    """Turn untrusted text (e.g. a video title) into a safe filename stem."""
    if not name:
        return fallback
    text = unicodedata.normalize("NFKC", str(name))
    text = _UNSAFE_CHARS_RE.sub("_", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" ._")
    while ".." in text:
        text = text.replace("..", ".")
    if not text or text.upper() in _WINDOWS_RESERVED:
        return fallback
    encoded = text.encode("utf-8")[: MAX_FILENAME_STEM * 2]
    text = encoded.decode("utf-8", errors="ignore")[:MAX_FILENAME_STEM].rstrip(" ._")
    return text or fallback


_SAFE_EXT_RE = re.compile(r"^[a-z0-9]{1,5}$")


def safe_extension(ext: str | None, fallback: str = "mp4") -> str:
    ext = (ext or "").lower().lstrip(".")
    return ext if _SAFE_EXT_RE.match(ext) else fallback


def safe_http_url(value: object) -> str | None:
    """Return ``value`` if it is a plain http(s) URL, else None (used for thumbnails)."""
    if not isinstance(value, str) or len(value) > MAX_URL_LENGTH:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return value
