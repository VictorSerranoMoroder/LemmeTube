"""Static checks of the Docker deployment configuration (no Docker daemon needed)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COMPOSE_PATH = ROOT / "docker-compose.yml"
COMPOSE = COMPOSE_PATH.read_text()


def instructions(name: str) -> list[str]:
    return [line for line in DOCKERFILE.splitlines() if line.startswith(name + " ")]


def test_base_image_and_dependencies():
    assert instructions("FROM")[-1] == "FROM python:3.11-slim"  # final stage
    assert re.search(r"apt-get install -y --no-install-recommends ffmpeg", DOCKERFILE)
    # yt-dlp needs Node.js >= 22, newer than Debian's package.
    assert re.search(r"FROM node:(2[2-9]|[3-9]\d)[\w.-]* AS node", DOCKERFILE)
    assert "COPY --from=node /usr/local/bin/node /usr/local/bin/node" in DOCKERFILE
    assert "rm -rf /var/lib/apt/lists/*" in DOCKERFILE
    assert "pip install --no-cache-dir -r requirements.txt" in DOCKERFILE


def test_layer_caching_order():
    """requirements.txt is installed before the source is copied."""
    req = DOCKERFILE.index("COPY requirements.txt")
    pip = DOCKERFILE.index("pip install")
    src = DOCKERFILE.index("COPY src/")
    assert req < pip < src


def test_runs_as_non_root_with_writable_data():
    users = instructions("USER")
    assert users == ["USER app"]
    assert DOCKERFILE.index("USER app") > DOCKERFILE.index("chown -R app:app /data")
    assert "mkdir -p /data/downloads /data/database" in DOCKERFILE


def test_port_entrypoint_and_healthcheck():
    assert instructions("EXPOSE") == ["EXPOSE 8000"]
    cmd = instructions("CMD")[-1]
    assert "exec uvicorn main:app" in cmd and "--timeout-graceful-shutdown" in cmd
    assert "HEALTHCHECK" in DOCKERFILE and "healthcheck.py" in DOCKERFILE
    assert (ROOT / "src/healthcheck.py").is_file()


def test_requirements_are_pinned():
    lines = [l.strip() for l in (ROOT / "requirements.txt").read_text().splitlines()
             if l.strip() and not l.startswith("#")]
    assert lines and all("==" in l for l in lines), lines
    assert any(l.startswith("yt-dlp[default]==") for l in lines)


def test_compose_configuration():
    for expected in (
        "build:",
        "restart: unless-stopped",
        "8000",
        "${DOWNLOADS_VOLUME:-downloads}:/data/downloads",
        "${DATABASE_VOLUME:-database}:/data/database",
        "AUTH_ENABLED",
        "ADMIN_USERNAME",
        "DATABASE_URL: sqlite:////data/database/downloads.db",
        "DOWNLOAD_DIR: /data/downloads",
        "MAX_CONCURRENT_DOWNLOADS",
        "MAX_DOWNLOAD_SIZE",
        "LOG_LEVEL",
        "healthcheck:",
        "no-new-privileges:true",
        "cap_drop:",
        "read_only: true",
    ):
        assert expected in COMPOSE, expected
    assert "privileged: true" not in COMPOSE
    assert "network_mode: host" not in COMPOSE


def test_dockerignore_keeps_data_out_of_the_image():
    ignored = (ROOT / ".dockerignore").read_text().split()
    for entry in (".venv", "downloads", ".env", "tests"):
        assert entry in ignored


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_compose_file_is_valid():
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "--quiet"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 and "Cannot connect" in result.stderr:  # pragma: no cover
        pytest.skip("docker unavailable")
    assert result.returncode == 0, result.stderr


def test_healthcheck_script(make_client, monkeypatch):
    """The probe exits 0 only for status "ok"."""
    import io
    import json

    import healthcheck

    responses = {"body": {"status": "ok"}}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen",
                        lambda url, timeout: FakeResponse(json.dumps(responses["body"]).encode()))
    assert healthcheck.main() == 0
    responses["body"] = {"status": "degraded", "dependencies": {"ffmpeg": False}}
    assert healthcheck.main() == 1

    def refuse(url, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", refuse)
    assert healthcheck.main() == 1
