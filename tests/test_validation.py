import pytest

from core.config import Settings, parse_size
from core.validation import (
    InvalidURLError,
    extract_video_id,
    normalize_youtube_url,
    safe_extension,
    safe_filename,
    safe_http_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "http://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=10s",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
        "  https://www.youtube.com/watch?v=dQw4w9WgXcQ  ",
        "https://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1234567890",
    ],
)
def test_valid_urls(url):
    assert extract_video_id(url) == "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "ftp://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://evil.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
        "https://evilyoutube.com/watch?v=dQw4w9WgXcQ",
        "https://user:pass@www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com:8080/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=PL1234567890",
        "https://www.youtube.com/@channel",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ%00",
        "https://www.youtube.com/watch",
        "https://youtu.be/",
        "https://youtu.be/../../etc/passwd",
        "https://www.youtube.com/watch?v=dQw4w9WgX Q",
        "https://www.youtube.com/watch?v=" + "a" * 3000,
    ],
)
def test_invalid_urls(url):
    with pytest.raises(InvalidURLError):
        extract_video_id(url)


def test_normalize_strips_playlist_and_extra_params():
    assert (
        normalize_youtube_url("https://youtu.be/dQw4w9WgXcQ?list=PLxyz&t=3")
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Rick Astley - Never Gonna Give You Up", "Rick Astley - Never Gonna Give You Up"),
        ("../../etc/passwd", "etc_passwd"),
        ("a/b\\c:d*e?f\"g<h>i|j", "a_b_c_d_e_f_g_h_i_j"),
        ("   ", "video"),
        ("..", "video"),
        (None, "video"),
        ("CON", "video"),
        ("line\nbreak\x00null", "line_break_null"),
    ],
)
def test_safe_filename(title, expected):
    assert safe_filename(title) == expected


def test_safe_filename_never_contains_separators_and_is_bounded():
    name = safe_filename("/" * 10 + "x" * 1000 + "\\..")
    assert "/" not in name and "\\" not in name and ".." not in name
    assert len(name) <= 150


def test_safe_extension_and_thumbnail_url():
    assert safe_extension("MP4") == "mp4"
    assert safe_extension("../sh") == "mp4"
    assert safe_http_url("https://i.ytimg.com/vi/x/hq.jpg") == "https://i.ytimg.com/vi/x/hq.jpg"
    assert safe_http_url("javascript:alert(1)") is None
    assert safe_http_url(None) is None


def test_parse_size():
    assert parse_size("1024") == 1024
    assert parse_size("1K") == 1024
    assert parse_size("2G") == 2 * 1024**3
    assert parse_size("1.5MiB") == int(1.5 * 1024**2)
    assert parse_size("0") == 0
    with pytest.raises(ValueError):
        parse_size("lots")


def test_settings_from_env(tmp_path):
    s = Settings.from_env(
        {
            "DOWNLOAD_DIR": str(tmp_path / "dl"),
            "MAX_CONCURRENT_DOWNLOADS": "5",
            "MAX_DOWNLOAD_SIZE": "500M",
            "LOG_LEVEL": "debug",
        }
    )
    assert s.download_dir == (tmp_path / "dl").resolve()
    assert s.max_concurrent_downloads == 5
    assert s.max_download_size == 500 * 1024**2
    assert s.log_level == "DEBUG"
    assert s.temp_dir == s.download_dir / ".tmp"


def test_settings_defaults():
    s = Settings.from_env({})
    assert s.max_concurrent_downloads >= 1
    assert s.max_download_size > 0
    assert s.log_level == "INFO"


@pytest.mark.parametrize(
    "env",
    [{"MAX_CONCURRENT_DOWNLOADS": "0"}, {"MAX_CONCURRENT_DOWNLOADS": "x"},
     {"LOG_LEVEL": "LOUD"}, {"MAX_DOWNLOAD_SIZE": "huge"}],
)
def test_settings_invalid(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)
