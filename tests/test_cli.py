import download_youtube
from services.downloader import DownloadResult, VideoMetadata


def test_cli_rejects_invalid_url(capsys):
    assert download_youtube.main(["https://vimeo.com/1"]) == 2
    assert "Only YouTube URLs" in capsys.readouterr().err


def test_cli_download_moves_file(tmp_path, monkeypatch):
    seen = {}

    def fake_download(self, url, work_dir, *, on_metadata=None, on_progress=None, resolution=None, **kw):
        seen.update(url=url, resolution=resolution)
        work_dir.mkdir(parents=True)
        out = work_dir / "dQw4w9WgXcQ.mp4"
        out.write_bytes(b"x")
        return DownloadResult(out, "Title.mp4", VideoMetadata("dQw4w9WgXcQ", "Title", None, 1, 1))

    monkeypatch.setattr(download_youtube.YtDlpDownloader, "download", fake_download)
    rc = download_youtube.main(["https://youtu.be/dQw4w9WgXcQ", "--output-dir", str(tmp_path), "--resolution", "720p"])
    assert rc == 0
    assert seen == {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "resolution": "720p"}
    assert [p.name for p in tmp_path.iterdir()] == ["Title.mp4"]
