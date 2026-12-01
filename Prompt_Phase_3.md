# PROMPT_PHASE_3.md
# Phase 3: Docker Deployment, Persistence and Hardening

## Objective

Prepare the YouTube Downloader application for reliable self-hosted deployment.

Improve persistence, Docker configuration, application security, error recovery, logging and documentation.

This phase builds on Phases 1 and 2.

Do not unnecessarily rewrite working backend or frontend components.

## 1. Inspect the existing project

Before making changes:

- Inspect the complete repository.
- Read the Dockerfile.
- Read docker-compose.yml if present.
- Inspect the backend and frontend.
- Review existing tests.
- Identify current storage and job management mechanisms.
- Identify deployment and security limitations.
- Videos must be able to be streamed while is being downloaded in an built in video player

Produce a concise plan before implementing changes.

## 2. Persistent job storage

Replace the in-memory job storage with SQLite.

Use SQLite for:

- Job IDs.
- Original URLs.
- Video metadata.
- Download status.
- Progress information where appropriate.
- Output filenames.
- Creation timestamps.
- Completion timestamps.
- Error information.

Requirements:

- Use a configurable SQLite database location.
- Persist jobs across container restarts.
- Implement proper database transactions.
- Handle concurrent access safely.
- Avoid storing unnecessary download progress updates.
- Keep database access separate from business logic.

Use SQLAlchemy or another lightweight SQLite abstraction if appropriate.

Do not introduce PostgreSQL or Redis.

## 3. Application recovery

Implement startup recovery.

When the application starts:

- Load persisted jobs.
- Identify jobs that were downloading when the application stopped.
- Mark interrupted jobs appropriately.
- Clean up incomplete temporary files where safe.
- Preserve completed downloads.
- Ensure the frontend can retrieve the recovered job history.

Do not automatically restart interrupted downloads unless this can be implemented safely and reliably.

## 4. Dockerfile

Review and improve the Dockerfile.

Requirements:

- Use python:3.11-slim.
- Install FFmpeg.
- Install Node.js.
- Install Python dependencies efficiently.
- Avoid unnecessary build dependencies.
- Use Docker layer caching effectively.
- Create and use a non-root application user.
- Set an appropriate working directory.
- Expose port 8000.
- Run Uvicorn as the application entry point.
- Keep the final image reasonably small.

Use a requirements.txt file for Python dependencies.

Pin dependency versions where appropriate.

Ensure yt-dlp has access to both FFmpeg and the Node.js JavaScript runtime.

## 5. Docker Compose

Create or update docker-compose.yml.

Requirements:

- Build the application from the local Dockerfile.
- Expose port 8000.
- Persist downloaded videos using a named volume or bind mount.
- Persist SQLite database files.
- Configure environment variables.
- Restart the container automatically unless explicitly stopped.
- Include a health check.
- Avoid unnecessary privileged permissions.

Suggested environment variables:

    DOWNLOAD_DIR=/data/downloads
    DATABASE_URL=sqlite:////data/database/downloads.db
    MAX_CONCURRENT_DOWNLOADS=2
    MAX_DOWNLOAD_SIZE=0
    HOST=0.0.0.0
    PORT=8000
    LOG_LEVEL=INFO

Ensure the database directory is created automatically and is writable by the application user.

Use sensible volume mappings.

## 6. Resource management

Make the application configurable for limited hardware.

Implement:

- Maximum concurrent downloads.
- Maximum download size when configured.
- Proper cleanup of temporary files.
- Graceful shutdown.
- Cancellation of active downloads during shutdown where possible.
- Appropriate thread pool management.

Do not allow unlimited concurrent downloads.

Ensure that downloads do not block the API from responding.

## 7. Security hardening

Review the complete application for common security issues.

Pay particular attention to:

### Input validation

- Restrict accepted URLs to supported YouTube domains.
- Reject malformed URLs.
- Reject unexpected URL schemes.
- Avoid arbitrary yt-dlp options.
- Apply sensible input length limits.

### Filesystem security

- Prevent path traversal.
- Never trust remote filenames.
- Validate resolved output paths.
- Prevent arbitrary file retrieval.
- Restrict deletion to files belonging to known jobs.

### HTTP security

- Avoid exposing internal exception details.
- Configure appropriate response headers.
- Restrict unnecessary HTTP methods.
- Avoid unsafe CORS configurations.
- Protect the service from accidental public exposure.

### Resource protection

- Limit concurrent downloads.
- Enforce configurable download size limits.
- Avoid unbounded job creation.
- Clean up temporary files safely.

The application is initially intended for a single trusted user on a private network.

Do not introduce an elaborate authentication system unless the existing deployment requires it.

Document the risks of exposing the service to the public internet.

## 8. Logging and monitoring

Implement structured application logging.

Include:

- Application startup and shutdown.
- Download job creation.
- Download completion.
- Download failures.
- Cancellation events.
- Database errors.
- Unexpected exceptions.

Avoid logging sensitive information unnecessarily.

Improve the health endpoint to report application availability and essential dependency status.

Do not expose internal filesystem paths or secrets through the public API.

## 9. Testing

Expand the test suite to cover:

- SQLite persistence.
- Application restart recovery.
- Interrupted jobs.
- Database initialization.
- Concurrent job handling.
- Docker configuration where practical.
- Filesystem permissions.
- Path traversal attempts.
- Invalid URLs.
- Download size limits.
- Graceful shutdown.
- Existing API and frontend functionality.

All automated tests must run without actual YouTube downloads or external network access.

Ensure tests do not modify production download directories or databases.

## 10. Documentation

Create or update README.md.

Include:

### Overview
- Application purpose.
- Main features.
- Technology stack.

### Deployment
- Docker installation requirements.
- Docker Compose startup.
- Port configuration.
- Volume configuration.
- Updating the application.

### Configuration
Document every supported environment variable and its default value.

### Storage
Explain:

- Where downloaded videos are stored.
- Where the SQLite database is stored.
- How to back up the application.
- How to restore data.

### Usage
Explain how to access the web interface and manage downloads.

### Troubleshooting
Include common problems involving:

- FFmpeg.
- Node.js.
- yt-dlp.
- Network connectivity.
- Permissions.
- Interrupted downloads.
- Insufficient storage.

### Security
Explain the recommended private-network deployment and risks of public exposure.

## 11. Deployment verification

Verify the application using Docker Compose.

The following workflow should work:

    docker compose up --build -d

Then:

    docker compose ps

    docker compose logs -f

Verify:

- The container starts.
- The health check passes.
- The frontend loads.
- The API responds.
- A download can be submitted.
- Progress updates work.
- Completed files are accessible.
- Restarting the container preserves completed downloads and job history.

Use mocked downloads for automated testing.

Do not rely on an actual YouTube download to establish basic test success.

## 12. Definition of done

The phase is complete when:

1. The application builds successfully.
2. Docker Compose starts the application.
3. The application runs as a non-root user.
4. FFmpeg and Node.js are available.
5. Videos persist outside the container.
6. Job history survives restarts.
7. Interrupted jobs are recovered safely.
8. The health check works.
9. Security and reliability tests pass.
10. All previous tests continue to pass.
11. README.md documents deployment and maintenance.

## Development instructions

Work incrementally.

Do not rewrite the application simply to introduce a preferred architecture.

Preserve working features from previous phases.

Prioritize reliability and simplicity over unnecessary abstractions.

Run the complete test suite before declaring completion.

Inspect the final Docker configuration and verify that the documented deployment commands work.

Do not leave core functionality as placeholders.

Stop when the definition of done is satisfied.