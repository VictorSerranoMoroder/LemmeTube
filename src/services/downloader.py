"""yt-dlp based download engine.

This module knows nothing about HTTP or jobs: it downloads one video into a
working directory, reports metadata/progress through callbacks and honours a
cancellation predicate. It is shared by the web service and the CLI
(``download_youtube.py``).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError, ExtractorError

from core.validation import safe_extension, safe_filename, safe_http_url

logger = logging.getLogger(__name__)

RESOLUTION_RE = re.compile(r"^(\d{3,4})p?$")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class DownloaderError(Exception):
    """A download failed; ``str(exc)`` is safe to show to end users."""


class DependencyMissingError(DownloaderError):
    pass


class FileTooLargeError(DownloaderError):
    pass


class DownloadCancelledError(Exception):
    """The download was cancelled by request."""


class _Abort(DownloadCancelled):
    """Raised from yt-dlp hooks to abort; yt-dlp re-raises DownloadCancelled."""

    def __init__(self, error: BaseException):
        super().__init__(str(error))
        self.error = error


# --------------------------------------------------------------------------- #
# Data passed to callers
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class VideoMetadata:
    video_id: str | None
    title: str | None
    thumbnail: str | None
    duration: int | None
    estimated_size: int | None


@dataclass(frozen=True)
class ProgressUpdate:
    percent: float
    downloaded_bytes: int | None
    total_bytes: int | None
    speed: float | None
    eta: int | None
    stage: str = "downloading"  # "downloading" | "processing"
    # Playable file (fragmented MP4) that grows while downloading, if any.
    stream_path: Path | None = None


@dataclass(frozen=True)
class DownloadResult:
    file_path: Path
    filename: str  # safe, human friendly name for the final file
    metadata: VideoMetadata


MetadataCallback = Callable[[VideoMetadata], None]
ProgressCallback = Callable[[ProgressUpdate], None]
CancelCheck = Callable[[], bool]


class Downloader(Protocol):
    def download(
        self,
        url: str,
        work_dir: Path,
        *,
        on_metadata: MetadataCallback | None = None,
        on_progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
        resolution: str | None = None,
    ) -> DownloadResult: ...


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PREFIX_RE = re.compile(r"^(ERROR:\s*)?(\[[^\]]+\]\s*)?([A-Za-z0-9_-]{11}:\s*)?")

_KNOWN_ERRORS: tuple[tuple[str, str], ...] = (
    ("private video", "This video is private."),
    ("video unavailable", "This video is unavailable."),
    ("video is unavailable", "This video is unavailable."),
    ("has been removed", "This video has been removed."),
    ("not available in your country", "This video is not available in this region."),
    ("sign in to confirm your age", "This video is age-restricted and requires sign-in."),
    ("sign in to confirm you", "YouTube requires sign-in to access this video."),
    ("members-only", "This video is available to channel members only."),
    ("premieres in", "This video has not premiered yet."),
    ("live event will begin", "This live event has not started yet."),
    ("ffmpeg is not installed", "FFmpeg is required but not installed."),
    ("requested format is not available", "No downloadable format is available for this video."),
    ("unable to download webpage", "Could not reach YouTube. Check network connectivity."),
    ("timed out", "The connection to YouTube timed out."),
)


def clean_error_message(error: BaseException | str) -> str:
    """Convert a yt-dlp error into a short, user-facing message."""
    text = _ANSI_RE.sub("", str(error)).strip()
    text = text.splitlines()[0] if text else ""
    lowered = text.lower()
    for needle, friendly in _KNOWN_ERRORS:
        if needle in lowered:
            return friendly
    text = _PREFIX_RE.sub("", text).strip()
    if not text:
        return "Download failed for an unknown reason."
    return text[:500]


def _as_int(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _format_size(fmt: dict[str, Any]) -> int | None:
    return _as_int(fmt.get("filesize") or fmt.get("filesize_approx"))


def _estimate_size(info: dict[str, Any]) -> tuple[int | None, list[int | None]]:
    formats = info.get("requested_formats") or [info]
    sizes = [_format_size(f) for f in formats]
    total = sum(sizes) if sizes and all(s is not None for s in sizes) else None
    return total, sizes


def build_format_selector(resolution: str | None = None) -> str:
    if resolution:
        match = RESOLUTION_RE.match(resolution.strip().lower())
        if not match:
            raise ValueError(f"Invalid resolution: {resolution!r} (expected e.g. 720p)")
        h = int(match.group(1))
        return f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
    return "bv*+ba/b"


# yt-dlp ignores older Node.js releases for solving YouTube's JavaScript challenges.
MIN_NODE_VERSION = (22, 0, 0)


def _node_version(path: str | None) -> tuple[int, ...] | None:
    if not path:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", out.strip())
    return tuple(int(x) for x in match.groups()) if match else None


class _YtDlpLogger:
    """Route yt-dlp output to the standard logging module."""

    def __init__(self, log: logging.Logger):
        self._log = log

    def debug(self, msg: str) -> None:
        self._log.debug(msg)

    def info(self, msg: str) -> None:
        self._log.debug(msg)

    def warning(self, msg: str) -> None:
        self._log.warning(_ANSI_RE.sub("", msg))

    def error(self, msg: str) -> None:
        self._log.error(_ANSI_RE.sub("", msg))


class _ProgressTracker:
    """Aggregates per-stream yt-dlp progress into overall job progress."""

    def __init__(self, expected_sizes: list[int | None], max_size: int):
        self.expected_sizes = expected_sizes
        self.n_streams = max(len(expected_sizes), 1)
        self.max_size = max_size
        self.streams: dict[str, tuple[int, int | None]] = {}
        self.finished: set[str] = set()

    def update(self, d: dict[str, Any]) -> ProgressUpdate:
        key = str(d.get("filename") or d.get("tmpfilename") or len(self.streams))
        downloaded = _as_int(d.get("downloaded_bytes")) or 0
        total = _as_int(d.get("total_bytes")) or _as_int(d.get("total_bytes_estimate"))
        if d.get("status") == "finished":
            total = total or downloaded
            downloaded = max(downloaded, total or 0)
            self.finished.add(key)
        self.streams[key] = (downloaded, total)

        downloaded_sum = sum(dl for dl, _ in self.streams.values())
        if self.max_size:
            if total and total > self.max_size:
                raise FileTooLargeError(self._too_large_msg())
            if downloaded_sum > self.max_size:
                raise FileTooLargeError(self._too_large_msg())

        # Expected total: known sizes of seen streams + estimates for unseen ones.
        seen_totals = [t for _, t in self.streams.values()]
        unseen = self.expected_sizes[len(self.streams):]
        total_sum: int | None
        if all(t is not None for t in seen_totals) and all(s is not None for s in unseen):
            total_sum = sum(t for t in seen_totals if t) + sum(s for s in unseen if s)
        else:
            total_sum = None

        if total_sum:
            percent = downloaded_sum / total_sum * 100
        else:
            current = downloaded / total if total else 0.0
            done = len(self.finished - {key})
            percent = (done + min(current, 1.0)) / self.n_streams * 100
        percent = max(0.0, min(percent, 99.0))  # 100 only once post-processing is done

        eta = _as_int(d.get("eta"))
        return ProgressUpdate(
            percent=percent,
            downloaded_bytes=downloaded_sum,
            total_bytes=total_sum,
            speed=_as_float(d.get("speed")),
            eta=eta,
        )

    def _too_large_msg(self) -> str:
        return f"Video exceeds the maximum allowed download size of {self.max_size} bytes."


# --------------------------------------------------------------------------- #
# Downloader
# --------------------------------------------------------------------------- #
class YtDlpDownloader:
    """Downloads a single YouTube video with yt-dlp (best video+audio, merged by FFmpeg)."""

    def __init__(
        self,
        *,
        max_filesize: int = 0,
        ffmpeg_path: str | None = None,
        node_path: str | None = None,
        ydl_factory: Callable[[dict[str, Any]], Any] = yt_dlp.YoutubeDL,
        check_dependencies: bool = True,
        live_stream: bool = False,
        stream_input_schemes: tuple[str, ...] = ("http", "https"),
    ):
        self.max_filesize = max_filesize
        self._ffmpeg_path = ffmpeg_path
        self._node_path = node_path
        self._ydl_factory = ydl_factory
        self._check_dependencies = check_dependencies
        self.live_stream = live_stream
        self.stream_input_schemes = stream_input_schemes

    # -- dependency handling ------------------------------------------------ #
    @property
    def ffmpeg_path(self) -> str | None:
        return self._ffmpeg_path or shutil.which("ffmpeg")

    @property
    def node_path(self) -> str | None:
        return self._node_path or shutil.which("node") or shutil.which("nodejs")

    def node_version(self) -> tuple[int, ...] | None:
        """Version of the Node.js runtime (cached), or None if unavailable."""
        if not hasattr(self, "_node_version_cache"):
            self._node_version_cache = _node_version(self.node_path)
        return self._node_version_cache

    def node_supported(self) -> bool:
        version = self.node_version()
        return version is not None and version >= MIN_NODE_VERSION

    def missing_dependencies(self) -> list[str]:
        """Dependencies without which downloads cannot work at all."""
        missing = []
        if not self.ffmpeg_path:
            missing.append("FFmpeg")
        if not self.node_path:
            missing.append("Node.js")
        return missing

    def dependency_problems(self) -> list[str]:
        """Missing dependencies plus unsupported versions (logged at startup, shown in health)."""
        problems = self.missing_dependencies()
        if self.node_path and not self.node_supported():
            problems.append(f"Node.js >= {MIN_NODE_VERSION[0]} (yt-dlp ignores older versions)")
        return problems

    def ensure_dependencies(self) -> None:
        missing = self.missing_dependencies()
        if missing:
            raise DependencyMissingError(
                f"Required dependencies are not installed: {', '.join(missing)}."
            )

    # -- options ------------------------------------------------------------ #
    def build_options(
        self,
        work_dir: Path,
        *,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
        postprocessor_hook: Callable[[dict[str, Any]], None] | None = None,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        """Build the fixed yt-dlp option set. Never derived from user input
        except for the validated ``resolution``."""
        node = self.node_path
        ffmpeg = self.ffmpeg_path
        opts: dict[str, Any] = {
            "format": build_format_selector(resolution),
            # Highest resolution/fps first, then prefer MP4/M4A streams.
            "format_sort": ["res", "fps", "ext:mp4:m4a"],
            "merge_output_format": "mp4/mkv",
            "noplaylist": True,
            "playlist_items": "1",
            "paths": {"home": str(work_dir), "temp": str(work_dir)},
            "outtmpl": {"default": "%(id)s.%(ext)s"},
            "restrictfilenames": True,
            "windowsfilenames": True,
            "overwrites": True,
            "continuedl": False,
            "noprogress": True,
            "quiet": True,
            "no_warnings": False,
            "color": {"stdout": "no_color", "stderr": "no_color"},
            "logger": _YtDlpLogger(logger),
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "writethumbnail": False,
            "writesubtitles": False,
            "cachedir": False,
            "js_runtimes": {"node": {"path": node} if node else {}},
            "progress_hooks": [progress_hook] if progress_hook else [],
            "postprocessor_hooks": [postprocessor_hook] if postprocessor_hook else [],
        }
        if ffmpeg:
            opts["ffmpeg_location"] = ffmpeg
        if self.max_filesize:
            opts["max_filesize"] = self.max_filesize
        return opts

    # -- main entry point --------------------------------------------------- #
    def download(
        self,
        url: str,
        work_dir: Path,
        *,
        on_metadata: MetadataCallback | None = None,
        on_progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
        resolution: str | None = None,
    ) -> DownloadResult:
        should_cancel = should_cancel or (lambda: False)
        if self._check_dependencies:
            self.ensure_dependencies()

        work_dir = Path(work_dir).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)

        tracker: _ProgressTracker | None = None

        def check_cancel() -> None:
            if should_cancel():
                raise _Abort(DownloadCancelledError("Download cancelled"))

        def progress_hook(d: dict[str, Any]) -> None:
            check_cancel()
            if tracker is None or d.get("status") not in ("downloading", "finished"):
                return
            try:
                update = tracker.update(d)
            except DownloaderError as exc:
                raise _Abort(exc) from exc
            if on_progress:
                on_progress(update)

        def postprocessor_hook(d: dict[str, Any]) -> None:
            check_cancel()
            if on_progress and d.get("status") == "started" and tracker is not None:
                on_progress(ProgressUpdate(99.0, None, None, None, None, stage="processing"))

        opts = self.build_options(
            work_dir,
            progress_hook=progress_hook,
            postprocessor_hook=postprocessor_hook,
            resolution=resolution,
        )

        try:
            with self._ydl_factory(opts) as ydl:
                check_cancel()
                info = ydl.extract_info(url, download=False)
                if not info:
                    raise DownloaderError("Could not retrieve video information.")
                if info.get("_type") in ("playlist", "multi_video"):
                    raise DownloaderError("Playlists are not supported.")
                if info.get("is_live"):
                    raise DownloaderError("Live streams are not supported.")

                estimated, sizes = _estimate_size(info)
                metadata = VideoMetadata(
                    video_id=info.get("id") if isinstance(info.get("id"), str) else None,
                    title=str(info["title"])[:500] if info.get("title") else None,
                    thumbnail=safe_http_url(info.get("thumbnail")),
                    duration=_as_int(info.get("duration")),
                    estimated_size=estimated,
                )
                if on_metadata:
                    on_metadata(metadata)
                if self.max_filesize and estimated and estimated > self.max_filesize:
                    raise FileTooLargeError(
                        f"Video exceeds the maximum allowed download size of {self.max_filesize} bytes."
                    )

                check_cancel()
                file_path = None
                if self.live_stream and self.ffmpeg_path and LiveMuxer.supports(info, self.stream_input_schemes):
                    muxer = LiveMuxer(
                        self.ffmpeg_path,
                        max_filesize=self.max_filesize,
                        input_schemes=self.stream_input_schemes,
                    )
                    try:
                        file_path = muxer.run(
                            info, work_dir,
                            on_progress=on_progress, should_cancel=should_cancel,
                            estimated_size=estimated, duration=metadata.duration,
                        )
                    except LiveMuxUnsupported as exc:
                        # e.g. codecs MP4 cannot hold: retry with the regular engine.
                        logger.warning("Live streaming not possible (%s); using the regular downloader", exc)
                        for leftover in work_dir.iterdir():
                            if leftover.is_file():
                                leftover.unlink(missing_ok=True)
                if file_path is None:
                    tracker = _ProgressTracker(sizes, self.max_filesize)
                    result_info = ydl.process_ie_result(info, download=True)
                    check_cancel()
                    file_path = self._locate_output(ydl, result_info or info, work_dir)
        except _Abort as exc:
            raise exc.error from None
        except DownloadCancelled as exc:  # e.g. max_filesize/other yt-dlp aborts
            if should_cancel():
                raise DownloadCancelledError("Download cancelled") from None
            raise DownloaderError(clean_error_message(exc)) from None
        except (DownloadError, ExtractorError) as exc:
            if should_cancel():
                raise DownloadCancelledError("Download cancelled") from None
            raise DownloaderError(clean_error_message(exc)) from None
        except (DownloaderError, DownloadCancelledError):
            raise
        except OSError as exc:
            raise DownloaderError(f"File system error: {exc.strerror or exc}") from None
        except Exception as exc:  # defensive: never leak tracebacks to users
            logger.exception("Unexpected error while downloading %s", url)
            raise DownloaderError(clean_error_message(exc)) from None

        ext = safe_extension(file_path.suffix)
        filename = f"{safe_filename(metadata.title, fallback=metadata.video_id or 'video')}.{ext}"
        return DownloadResult(file_path=file_path, filename=filename, metadata=metadata)

    @staticmethod
    def _locate_output(ydl: Any, info: dict[str, Any], work_dir: Path) -> Path:
        candidates: list[str] = []
        for entry in info.get("requested_downloads") or []:
            if entry.get("filepath"):
                candidates.append(entry["filepath"])
        if info.get("filepath"):
            candidates.append(info["filepath"])
        try:
            candidates.append(ydl.prepare_filename(info))
        except Exception:  # pragma: no cover - best effort
            pass

        for candidate in candidates:
            path = Path(candidate).resolve()
            if path.is_file() and path.is_relative_to(work_dir):
                return path

        # Fall back to the single media file in the working directory.
        files = [
            p for p in work_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp")) and ".part-Frag" not in p.name
        ]
        if len(files) == 1:
            return files[0].resolve()
        raise DownloaderError(
            "The download did not produce a file. The video may exceed the size limit or be unavailable."
        )


# --------------------------------------------------------------------------- #
# Live muxing: download + merge in one FFmpeg pass into a fragmented MP4
# --------------------------------------------------------------------------- #
class LiveMuxUnsupported(Exception):
    """FFmpeg could not produce a streamable MP4; the caller falls back."""


_URL_IN_TEXT_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_MP4_VIDEO_CODECS = ("avc1", "avc3", "h264", "hev1", "hvc1", "h265", "vp09", "vp9", "av01", "mp4v")
_MP4_AUDIO_CODECS = ("mp4a", "aac", "opus", "mp3", "ac-3", "ec-3", "flac")
_LIVE_PROTOCOLS = ("http", "https", "m3u8", "m3u8_native")
# Formats whose codecs FFmpeg cannot put into MP4 produce this kind of error.
_UNSUPPORTED_HINTS = ("could not find tag for codec", "not currently supported in container",
                      "could not write header", "codec not currently supported")


def _codec_ok(codec: Any, allowed: tuple[str, ...]) -> bool:
    if codec in (None, "", "none"):
        return True
    return str(codec).lower().split(".")[0] in allowed


class LiveMuxer:
    """Runs FFmpeg to download the selected streams and write a fragmented MP4.

    A fragmented MP4 (``empty_moov``) is playable while it grows, which is
    what the built-in player streams. When FFmpeg finishes, the file is
    remuxed once more with ``+faststart`` so the final file seeks quickly in
    every player.

    Only http(s)/HLS inputs are accepted and FFmpeg's protocol whitelist
    excludes ``file`` so a malicious manifest cannot read local files.
    """

    POLL_INTERVAL = 0.5
    STALL_TIMEOUT = 120.0
    TERMINATE_TIMEOUT = 5.0
    # Upper bound for the wait YouTube imposes before stream URLs work (ad length).
    MAX_AVAILABILITY_WAIT = 300.0

    def __init__(self, ffmpeg_path: str, *, max_filesize: int = 0,
                 input_schemes: tuple[str, ...] = ("http", "https")):
        self.ffmpeg_path = ffmpeg_path
        self.max_filesize = max_filesize
        self.input_schemes = input_schemes

    @staticmethod
    def formats_of(info: dict[str, Any]) -> list[dict[str, Any]]:
        return list(info.get("requested_formats") or [info])

    @classmethod
    def supports(cls, info: dict[str, Any], schemes: tuple[str, ...] = ("http", "https")) -> bool:
        formats = cls.formats_of(info)
        if not formats or len(formats) > 2:
            return False
        for fmt in formats:
            url = fmt.get("url")
            if not isinstance(url, str) or "\n" in url:
                return False
            if (urlsplit(url).scheme or "").lower() not in schemes:
                return False
            protocol = fmt.get("protocol")
            if protocol and protocol not in _LIVE_PROTOCOLS and protocol not in schemes:
                return False
            if not (_codec_ok(fmt.get("vcodec"), _MP4_VIDEO_CODECS) and _codec_ok(fmt.get("acodec"), _MP4_AUDIO_CODECS)):
                return False
        return True

    def build_command(self, info: dict[str, Any], output: Path) -> list[str]:
        cmd = [self.ffmpeg_path, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
        # Never includes "file": manifests must not be able to pull in local files.
        whitelist = ",".join(sorted({*self.input_schemes, "tls", "tcp", "crypto", "httpproxy"} - {"file"}))
        maps: list[str] = []
        for index, fmt in enumerate(self.formats_of(info)):
            url = fmt["url"]
            scheme = urlsplit(url).scheme.lower()
            if scheme not in self.input_schemes:  # re-checked: never hand FFmpeg other protocols
                raise DownloaderError("Unsupported stream URL.")
            if scheme in ("http", "https"):
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                        "-reconnect_delay_max", "10", "-rw_timeout", "30000000"]
                headers = fmt.get("http_headers") or info.get("http_headers") or {}
                header_text = "".join(
                    f"{k}: {v}\r\n" for k, v in headers.items()
                    if isinstance(k, str) and isinstance(v, str) and "\n" not in k + v and "\r" not in k + v
                )
                if header_text:
                    cmd += ["-headers", header_text]
            cmd += ["-protocol_whitelist", whitelist, "-i", url]
            vcodec, acodec = fmt.get("vcodec"), fmt.get("acodec")
            if vcodec == "none":
                maps += ["-map", f"{index}:a:0"]
            elif acodec == "none":
                maps += ["-map", f"{index}:v:0"]
            else:
                maps += ["-map", f"{index}:v:0?", "-map", f"{index}:a:0?"]
        cmd += maps
        cmd += [
            "-c", "copy",
            "-f", "mp4",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-progress", "pipe:1", "-nostats",
            str(output),
        ]
        return cmd

    @staticmethod
    def _sanitize(text: str) -> str:
        text = _URL_IN_TEXT_RE.sub("<url>", text)
        return text.strip()[:300]

    def run(
        self,
        info: dict[str, Any],
        work_dir: Path,
        *,
        on_progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
        estimated_size: int | None = None,
        duration: int | None = None,
    ) -> Path:
        should_cancel = should_cancel or (lambda: False)
        video_id = info.get("id") if isinstance(info.get("id"), str) else "video"
        stem = safe_filename(video_id, fallback="video")
        part = work_dir / f"{stem}.mp4.part"
        final = work_dir / f"{stem}.mp4"
        cmd = self.build_command(info, part)

        self._wait_until_available(info, on_progress, should_cancel)

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,  # Ctrl+C on the server does not hit FFmpeg first
        )
        latest: dict[str, str] = {}
        errors: deque[str] = deque(maxlen=20)

        def read_progress() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                key, _, value = line.strip().partition("=")
                if key:
                    latest[key] = value

        def read_errors() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                if line.strip():
                    errors.append(line.rstrip())

        readers = [threading.Thread(target=read_progress, daemon=True),
                   threading.Thread(target=read_errors, daemon=True)]
        for t in readers:
            t.start()

        def stop() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(self.TERMINATE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        started = time.monotonic()
        last_growth = started
        last_size = 0
        speed: float | None = None
        sample_time, sample_size = started, 0
        announced = False
        try:
            while True:
                try:
                    proc.wait(self.POLL_INTERVAL)
                    finished = True
                except subprocess.TimeoutExpired:
                    finished = False
                if should_cancel():
                    stop()
                    raise DownloadCancelledError("Download cancelled")
                size = part.stat().st_size if part.exists() else 0
                now = time.monotonic()
                if size > last_size:
                    last_growth = now
                if self.max_filesize and size > self.max_filesize:
                    stop()
                    raise FileTooLargeError(
                        f"Video exceeds the maximum allowed download size of {self.max_filesize} bytes."
                    )
                if not finished and now - last_growth > self.STALL_TIMEOUT:
                    stop()
                    raise DownloaderError("The download stalled. Check network connectivity and try again.")
                if now - sample_time >= 1.0:
                    instant = (size - sample_size) / (now - sample_time)
                    speed = instant if speed is None else 0.7 * speed + 0.3 * instant
                    sample_time, sample_size = now, size
                last_size = size

                if on_progress and size and not finished:
                    out_us = _as_int(latest.get("out_time_us"))
                    if duration and out_us:
                        percent = out_us / 1_000_000 / duration * 100
                    elif estimated_size:
                        percent = size / estimated_size * 100
                    else:
                        percent = 0.0
                    eta = None
                    if speed and estimated_size and estimated_size > size:
                        eta = int((estimated_size - size) / speed)
                    on_progress(ProgressUpdate(
                        percent=max(0.0, min(percent, 99.0)),
                        downloaded_bytes=size,
                        total_bytes=estimated_size if estimated_size and estimated_size >= size else None,
                        speed=speed,
                        eta=eta,
                        stream_path=part if not announced else None,
                    ))
                    announced = True
                if finished:
                    break
        except BaseException:
            stop()
            raise
        finally:
            for t in readers:
                t.join(timeout=1)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

        if proc.returncode != 0 or not part.is_file() or part.stat().st_size == 0:
            detail = " ".join(errors).lower()
            if any(hint in detail for hint in _UNSUPPORTED_HINTS):
                part.unlink(missing_ok=True)
                raise LiveMuxUnsupported(self._sanitize(errors[-1] if errors else "unsupported"))
            logger.warning("FFmpeg failed (exit %s): %s", proc.returncode,
                           self._sanitize(" | ".join(errors)) or "no output")
            message = clean_error_message(self._sanitize(errors[-1]) if errors else "")
            if "403" in detail or "forbidden" in detail:
                message = "HTTP Error 403: Forbidden"
            elif "timed out" in detail or "connection" in detail or "network" in detail:
                message = "Could not reach YouTube. Check network connectivity."
            raise DownloaderError(message if errors else "FFmpeg could not download the video.")

        if on_progress:
            on_progress(ProgressUpdate(99.0, part.stat().st_size, None, None, None, stage="processing"))
        if should_cancel():
            raise DownloadCancelledError("Download cancelled")
        self._finalize(part, final)
        return final

    def _wait_until_available(
        self,
        info: dict[str, Any],
        on_progress: ProgressCallback | None,
        should_cancel: CancelCheck,
    ) -> None:
        """Sleep until YouTube allows the stream URLs to be fetched.

        YouTube may attach a pre-roll ad to the player response; the stream
        URLs answer 403 until the ad would have finished. yt-dlp exposes that
        moment as ``available_at`` (and its own downloader waits for it), so
        FFmpeg must wait too.
        """
        available_at = max((_as_float(f.get("available_at")) or 0.0) for f in self.formats_of(info))
        wait = min(available_at - time.time(), self.MAX_AVAILABILITY_WAIT)
        if wait <= 0:
            return
        logger.info("Waiting %.1fs before downloading, as required by YouTube", wait)
        if on_progress:
            on_progress(ProgressUpdate(0.0, None, None, None, int(wait) + 1))
        deadline = time.monotonic() + wait
        while (remaining := deadline - time.monotonic()) > 0:
            if should_cancel():
                raise DownloadCancelledError("Download cancelled")
            time.sleep(min(self.POLL_INTERVAL, remaining))
        if should_cancel():
            raise DownloadCancelledError("Download cancelled")

    def _finalize(self, part: Path, final: Path) -> None:
        """Rewrite the fragmented file as a regular MP4 with the index up front.

        Falls back to keeping the fragmented file (still valid) if that fails.
        Unlinking ``part`` is safe for live viewers: open handles keep the data.
        """
        tmp = final.with_name(final.stem + ".faststart.tmp")
        cmd = [self.ffmpeg_path, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
               "-i", str(part), "-map", "0", "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
        try:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            ok = result.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            os.replace(tmp, final)
            part.unlink(missing_ok=True)
        else:
            tmp.unlink(missing_ok=True)
            logger.warning("Could not optimise the MP4 for seeking; keeping the fragmented file")
            os.replace(part, final)
