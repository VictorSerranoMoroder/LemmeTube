# /# syntax=docker/dockerfile:1
# ------------------------------------------------------------------------------
# LemmeTube: self-hosted YouTube downloader (FastAPI + yt-dlp + FFmpeg + Node.js)
# ------------------------------------------------------------------------------
# yt-dlp requires Node.js >= 22 (Debian's package is older): take the official binary.
FROM node:22-bookworm-slim AS node

FROM python:3.11-slim

# UID/GID of the unprivileged runtime user (match your host user for bind mounts).
ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# FFmpeg downloads/merges the audio and video streams. No compilers are
# required (wheels only).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${APP_GID}" app \
    && useradd --uid "${APP_UID}" --gid app --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin app \
    && mkdir -p /data/downloads /data/database \
    && chown -R app:app /data

# Node.js is the JavaScript runtime yt-dlp uses to solve YouTube's challenges.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN node --version

WORKDIR /app

# Dependencies first so code changes do not invalidate this layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code stays owned by root: the app user cannot modify it.
COPY src/ ./src/

ENV DOWNLOAD_DIR=/data/downloads \
    DATABASE_URL=sqlite:////data/database/downloads.db \
    MAX_CONCURRENT_DOWNLOADS=2 \
    MAX_QUEUED_DOWNLOADS=20 \
    MAX_DOWNLOAD_SIZE=0 \
    LIVE_STREAMING=true \
    HOST=0.0.0.0 \
    PORT=8000 \
    LOG_LEVEL=INFO \
    LOG_FORMAT=text \
    AUTH_ENABLED=true \
    XDG_CACHE_HOME=/tmp/.cache

USER app

# /data/database holds the SQLite database: download jobs, user accounts
# (scrypt password hashes only) and login sessions. Mount it to persist them.
VOLUME ["/data/downloads", "/data/database"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "/app/src/healthcheck.py"]

# Uvicorn is the entry point; `exec` makes it PID 1's child-free target for signals
# so `docker stop` triggers a graceful shutdown (running downloads are interrupted
# and recorded, queued ones resume on the next start).
CMD ["sh", "-c", "exec uvicorn main:app --app-dir src --host \"$HOST\" --port \"$PORT\" --timeout-graceful-shutdown 10 --no-server-header"]
