#!/usr/bin/env python3
"""Command-line YouTube downloader (standalone usage of the download engine).

Usage:
    python src/download_youtube.py URL [--output-dir DIR] [--resolution 720p]

Downloads the best available video+audio (optionally capped at a resolution),
merged with FFmpeg into MP4 when possible.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.config import parse_size  # noqa: E402
from core.validation import InvalidURLError, extract_video_id, normalize_youtube_url  # noqa: E402
from services.downloader import (  # noqa: E402
    DownloadCancelledError,
    DownloaderError,
    ProgressUpdate,
    VideoMetadata,
    YtDlpDownloader,
)


def _fmt_bytes(n: float | None) -> str:
    if not n:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PiB"


def _fmt_eta(seconds: int | None) -> str:
    if seconds is None:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download a YouTube video with yt-dlp.")
    parser.add_argument("url", help="YouTube video URL")
    parser.add_argument("--output-dir", "-o", default="downloads", help="Destination directory (default: downloads)")
    parser.add_argument("--resolution", "-r", default=None, help="Maximum resolution, e.g. 1080p or 720p (default: best)")
    parser.add_argument("--max-size", default="0", help="Maximum download size, e.g. 2G (default: unlimited)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        url = normalize_youtube_url(args.url)
    except InvalidURLError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    output_dir = Path(args.output_dir).expanduser().resolve()
    work_dir = output_dir / f".tmp-cli-{extract_video_id(url)}"
    downloader = YtDlpDownloader(max_filesize=parse_size(args.max_size))

    def on_metadata(meta: VideoMetadata) -> None:
        print(f"Title: {meta.title or 'unknown'}")

    def on_progress(p: ProgressUpdate) -> None:
        if p.stage == "processing":
            line = "Merging/processing with FFmpeg..."
        else:
            line = (
                f"{p.percent:5.1f}% of {_fmt_bytes(p.total_bytes)} "
                f"at {_fmt_bytes(p.speed)}/s ETA {_fmt_eta(p.eta)}"
            )
        print(f"\r{line:<70}", end="", flush=True)

    try:
        result = downloader.download(
            url, work_dir, on_metadata=on_metadata, on_progress=on_progress, resolution=args.resolution
        )
        target = output_dir / result.filename
        shutil.move(str(result.file_path), str(target))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except (DownloaderError, DownloadCancelledError, ValueError) as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    print(f"\nSaved to: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
