# PROMPT_PHASE_1.md
# Phase 1: Backend and Download Engine

## Objective

Implement the backend foundation of a YouTube Downloader Web Service using FastAPI and the existing yt-dlp downloader.

The goal is to produce a fully functional REST API capable of managing asynchronous video downloads, tracking their progress, and serving completed files.

Do not implement the frontend in this phase.

## 1. Inspect the existing repository

Before making changes:

- Inspect the complete repository structure.
- Read the existing `src/download_youtube.py`.
- Understand the current yt-dlp configuration.
- Identify reusable functionality.
- Preserve existing functionality whenever possible.

Do not blindly replace the existing downloader.

## 2. Technology stack

Use:

- Python 3.11+
- FastAPI
- Uvicorn
- Pydantic
- yt-dlp
- FFmpeg
- Node.js (yt-dlp JavaScript runtime)

Use standard Python libraries wherever possible.

## 3. Project architecture

Create a maintainable structure similar to:

    src/
    ├── main.py
    ├── api/
    │   └── downloads.py
    ├── core/
    │   └── config.py
    ├── models/
    │   └── download.py
    ├── services/
    │   ├── download_manager.py
    │   └── downloader.py
    └── ...

Adapt this structure if the existing repository suggests a better organization.

Keep HTTP handling separate from download execution.

## 4. Download engine

Implement a downloader service using yt-dlp.

Requirements:

- Download the best available video and audio streams.
- Merge streams using FFmpeg.
- Prefer MP4 output when possible.
- Disable playlist downloads.
- Use Node.js as the JavaScript runtime.
- Extract video metadata.
- Track download progress through yt-dlp progress hooks.
- Capture download speed and estimated remaining time.
- Capture errors and provide meaningful error messages.
- Use a configurable output directory.

Never expose arbitrary yt-dlp options through the API.

## 5. Download job manager

Implement a job manager responsible for the complete lifecycle of downloads.

Each job should contain:

- Unique ID.
- Original YouTube URL.
- Video title when available.
- Thumbnail URL when available.
- Output filename.
- Creation timestamp.
- Start and completion timestamps.
- Current status.
- Download percentage.
- Download speed.
- Estimated remaining time.
- Error message when applicable.

Supported states:

- pending
- downloading
- completed
- failed
- cancelled

Implement:

- Job creation.
- Job lookup.
- Job listing.
- Job cancellation.
- Job deletion.
- Progress updates.
- Configurable maximum concurrent downloads.

Use a dedicated thread pool or equivalent execution mechanism for synchronous yt-dlp operations.

Do not execute downloads directly inside HTTP request handlers.

Ensure shared job state is accessed safely across threads.

## 6. REST API

Implement these endpoints:

### POST /api/downloads

Accept:

    {
      "url": "https://www.youtube.com/watch?v=VIDEO_ID"
    }

Validate the URL and create a download job.

Return the job ID and initial job information.

### GET /api/downloads

Return all known jobs.

### GET /api/downloads/{id}

Return the complete state of a specific job.

### DELETE /api/downloads/{id}

Cancel an active download or delete a completed download.

### GET /api/downloads/{id}/file

Serve the completed video as a downloadable attachment.

Reject requests for unfinished or failed downloads.

### GET /api/health

Return application health information.

Use appropriate HTTP status codes and Pydantic response models.

## 7. Configuration

Implement environment-based configuration:

- DOWNLOAD_DIR
- MAX_CONCURRENT_DOWNLOADS
- MAX_DOWNLOAD_SIZE
- LOG_LEVEL

Provide sensible defaults.

## 8. Reliability and security

Pay particular attention to:

- URL validation.
- Filesystem path traversal.
- Safe filename handling.
- Thread safety.
- Concurrent job limits.
- Cancellation of active yt-dlp processes.
- Temporary file cleanup.
- Handling unavailable videos.
- Missing FFmpeg or Node.js.
- Proper exception handling.

Do not trust filenames or metadata supplied by YouTube.

Restrict accepted URLs to supported YouTube domains.

## 9. Testing

Implement automated tests using pytest.

Test:

- URL validation.
- Job creation.
- Job state transitions.
- Progress updates.
- Successful downloads using mocked yt-dlp.
- Failed downloads.
- Cancellation.
- File serving.
- API error responses.
- Concurrent download limits.

Tests must not access YouTube or require external network connectivity.

## 10. Definition of done

The phase is complete when:

1. FastAPI starts successfully.
2. The health endpoint works.
3. Jobs can be created through the REST API.
4. Downloads execute asynchronously.
5. Progress information is available through the API.
6. Completed files can be retrieved.
7. Cancellation and error handling work.
8. Automated tests pass.
9. Existing downloader functionality is preserved.

## Development instructions

Work incrementally.

First inspect the repository and formulate a short implementation plan.

Then implement the backend, run tests, inspect the changes and fix any problems.

Do not implement frontend functionality.

Do not introduce Redis, Celery, PostgreSQL or other external infrastructure.

Do not leave placeholder implementations for core functionality.

Stop when the definition of done is satisfied.