"""Tests for the yt-dlp engine using a mocked YoutubeDL (no network)."""

from __future__ import annotations

from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

from services.downloader import (
    DependencyMissingError,
    DownloadCancelledError,
    DownloaderError,
    FileTooLargeError,
    YtDlpDownloader,
    build_format_selector,
    clean_error_message,
)

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def make_info(**overrides):
    info = {
        "id": "dQw4w9WgXcQ",
        "title": "Rick Astley - Never Gonna Give You Up / ../../evil",
        "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
        "duration": 212,
        "ext": "mp4",
        "requested_formats": [
            {"format_id": "137", "filesize": 600},
            {"format_id": "140", "filesize": 400},
        ],
    }
    info.update(overrides)
    return info


class FakeYDL:
    """Mimics the subset of yt_dlp.YoutubeDL used by YtDlpDownloader."""

    instances: list["FakeYDL"] = []

    def __init__(self, params, *, info=None, extract_error=None, process_error=None,
                 chunks=((600, 600), (400, 400)), output_name="dQw4w9WgXcQ.mp4",
                 on_chunk=None):
        self.params = params
        self.info = info or make_info()
        self.extract_error = extract_error
        self.process_error = process_error
        self.chunks = chunks
        self.output_name = output_name
        self.on_chunk = on_chunk
        self.processed = False
        FakeYDL.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        assert download is False
        if self.extract_error:
            raise self.extract_error
        return self.info

    def process_ie_result(self, info, download=True):
        work_dir = Path(self.params["paths"]["home"])
        hooks = self.params["progress_hooks"]
        for idx, (total, step) in enumerate(self.chunks):
            name = str(work_dir / f"stream{idx}.part")
            done = 0
            while done < total:
                done = min(total, done + step // 2 or 1)
                for h in hooks:
                    h({"status": "downloading", "filename": name, "downloaded_bytes": done,
                       "total_bytes": total, "speed": 2048.0, "eta": 5})
                if self.on_chunk:
                    self.on_chunk()
            for h in hooks:
                h({"status": "finished", "filename": name, "downloaded_bytes": total, "total_bytes": total})
        if self.process_error:
            raise self.process_error
        for h in self.params["postprocessor_hooks"]:
            h({"status": "started", "postprocessor": "Merger"})
        out = work_dir / self.output_name
        out.write_bytes(b"merged")
        self.processed = True
        return {**info, "requested_downloads": [{"filepath": str(out)}]}

    def prepare_filename(self, info):
        return str(Path(self.params["paths"]["home"]) / self.output_name)


def make_downloader(max_filesize=0, **ydl_kwargs):
    FakeYDL.instances.clear()
    return YtDlpDownloader(
        max_filesize=max_filesize,
        ffmpeg_path="/usr/bin/ffmpeg",
        node_path="/usr/bin/node",
        ydl_factory=lambda params: FakeYDL(params, **ydl_kwargs),
    )


def test_options_are_fixed_and_safe(tmp_path):
    d = make_downloader(max_filesize=1000)
    opts = d.build_options(tmp_path)
    assert opts["noplaylist"] is True
    assert opts["format"] == "bv*+ba/b"
    assert opts["merge_output_format"].startswith("mp4")
    assert "ext:mp4:m4a" in opts["format_sort"]
    assert opts["js_runtimes"] == {"node": {"path": "/usr/bin/node"}}
    assert opts["ffmpeg_location"] == "/usr/bin/ffmpeg"
    assert opts["outtmpl"]["default"] == "%(id)s.%(ext)s"
    assert opts["paths"]["home"] == str(tmp_path)
    assert opts["max_filesize"] == 1000
    assert opts["restrictfilenames"] is True


def test_options_accepted_by_real_yt_dlp(tmp_path):
    import yt_dlp

    d = YtDlpDownloader(ffmpeg_path="/usr/bin/ffmpeg", node_path="/usr/bin/node")
    with yt_dlp.YoutubeDL(d.build_options(tmp_path)) as ydl:
        assert ydl.params["noplaylist"] is True
        assert "node" in ydl.params["js_runtimes"]


def test_format_selector_resolution():
    assert "height<=720" in build_format_selector("720p")
    assert "height<=1080" in build_format_selector("1080")
    with pytest.raises(ValueError):
        build_format_selector("best; rm -rf /")


def test_successful_download_reports_metadata_and_progress(tmp_path):
    d = make_downloader()
    metas, updates = [], []
    result = d.download(URL, tmp_path / "work", on_metadata=metas.append, on_progress=updates.append)

    assert result.file_path == (tmp_path / "work" / "dQw4w9WgXcQ.mp4").resolve()
    assert result.file_path.read_bytes() == b"merged"
    # Title from YouTube is sanitised: no path separators.
    assert "/" not in result.filename and result.filename.endswith(".mp4")
    assert metas[0].title.startswith("Rick Astley")
    assert metas[0].estimated_size == 1000
    assert metas[0].thumbnail.startswith("https://")

    dl_updates = [u for u in updates if u.stage == "downloading"]
    percents = [u.percent for u in dl_updates]
    assert percents == sorted(percents)
    assert 0 < percents[0] < 50
    assert percents[-1] == pytest.approx(99.0)  # capped until post-processing finishes
    assert dl_updates[0].speed == 2048.0 and dl_updates[0].eta == 5
    assert dl_updates[-1].total_bytes == 1000
    assert updates[-1].stage == "processing"


def test_progress_without_known_sizes(tmp_path):
    info = make_info(requested_formats=[{"format_id": "a"}, {"format_id": "b"}])
    d = make_downloader(info=info)
    updates = []
    d.download(URL, tmp_path / "w", on_progress=updates.append)
    percents = [u.percent for u in updates if u.stage == "downloading"]
    assert percents == sorted(percents)
    assert max(percents) <= 99.0


def test_unavailable_video_maps_to_friendly_error(tmp_path):
    d = make_downloader(extract_error=DownloadError("ERROR: [youtube] dQw4w9WgXcQ: Video unavailable"))
    with pytest.raises(DownloaderError, match="unavailable"):
        d.download(URL, tmp_path / "w")


def test_generic_error_message_is_cleaned(tmp_path):
    d = make_downloader(process_error=DownloadError("\x1b[0;31mERROR:\x1b[0m [youtube] dQw4w9WgXcQ: Something odd\nTraceback..."))
    with pytest.raises(DownloaderError) as exc:
        d.download(URL, tmp_path / "w")
    assert str(exc.value) == "Something odd"


def test_playlist_and_live_rejected(tmp_path):
    with pytest.raises(DownloaderError, match="Playlists"):
        make_downloader(info={"_type": "playlist", "entries": []}).download(URL, tmp_path / "a")
    with pytest.raises(DownloaderError, match="Live"):
        make_downloader(info=make_info(is_live=True)).download(URL, tmp_path / "b")


def test_cancellation_during_download(tmp_path):
    calls = {"n": 0}

    def should_cancel():
        calls["n"] += 1
        return calls["n"] > 3

    d = make_downloader()
    with pytest.raises(DownloadCancelledError):
        d.download(URL, tmp_path / "w", should_cancel=should_cancel)
    assert FakeYDL.instances[-1].processed is False


def test_estimated_size_over_limit_rejected_before_download(tmp_path):
    d = make_downloader(max_filesize=500)
    with pytest.raises(FileTooLargeError):
        d.download(URL, tmp_path / "w")
    assert FakeYDL.instances[-1].processed is False


def test_size_limit_enforced_during_download_when_unknown(tmp_path):
    info = make_info(requested_formats=[{"format_id": "a"}])
    d = make_downloader(max_filesize=500, info=info, chunks=((2000, 400),))
    with pytest.raises(FileTooLargeError):
        d.download(URL, tmp_path / "w")


def test_missing_dependencies(tmp_path, monkeypatch):
    monkeypatch.setattr("services.downloader.shutil.which", lambda name: None)
    d = YtDlpDownloader(ydl_factory=lambda p: pytest.fail("must not start yt-dlp"))
    assert d.missing_dependencies() == ["FFmpeg", "Node.js"]
    with pytest.raises(DependencyMissingError, match="FFmpeg, Node.js"):
        d.download(URL, tmp_path / "w")


def test_output_outside_work_dir_is_not_trusted(tmp_path):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"x")

    class EvilYDL(FakeYDL):
        def process_ie_result(self, info, download=True):
            return {**info, "requested_downloads": [{"filepath": str(outside)}]}

        def prepare_filename(self, info):
            return str(outside)

    d = YtDlpDownloader(ffmpeg_path="/x", node_path="/y", ydl_factory=lambda p: EvilYDL(p))
    with pytest.raises(DownloaderError, match="did not produce"):
        d.download(URL, tmp_path / "w")


def test_clean_error_message_fallback():
    assert clean_error_message("") == "Download failed for an unknown reason."
    assert clean_error_message("ERROR: Private video. Sign in") == "This video is private."


def test_old_node_is_reported_as_missing(tmp_path):
    import os

    fake_node = tmp_path / "node"
    fake_node.write_text("#!/bin/sh\necho v20.19.2\n")
    os.chmod(fake_node, 0o755)
    dl = YtDlpDownloader(ffmpeg_path="/usr/bin/ffmpeg", node_path=str(fake_node))
    assert dl.node_version() == (20, 19, 2)
    assert dl.node_supported() is False
    assert dl.missing_dependencies() == []  # downloads may still work partially
    assert dl.dependency_problems() == ["Node.js >= 22 (yt-dlp ignores older versions)"]

    fake_node.write_text("#!/bin/sh\necho v22.11.0\n")
    dl = YtDlpDownloader(ffmpeg_path="/usr/bin/ffmpeg", node_path=str(fake_node))
    assert dl.node_supported() is True and dl.dependency_problems() == []
