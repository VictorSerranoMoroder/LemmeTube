# PROMPT_PHASE_2.md
# Phase 2: Frontend and Real-Time Progress

## Objective

Implement a complete, responsive web interface for the existing YouTube Downloader backend.

The application should allow users to submit URLs, monitor downloads in real time, browse completed downloads and retrieve or delete downloaded videos.

This phase builds on Phase 1.

## 1. Inspect existing implementation

Before making changes:

- Inspect the repository.
- Read the backend implementation.
- Identify all available API endpoints.
- Understand the download job schema.
- Verify how progress information is exposed.
- Identify the appropriate static file serving strategy.

Do not rewrite or replace the existing backend.

If the API needs minor adjustments to support the frontend, implement them without breaking existing functionality.

## 2. Frontend technology

Use:

- HTML5.
- CSS3.
- Vanilla JavaScript.
- Server-Sent Events (SSE).
- FastAPI static file serving.

Avoid React, Vue, Angular, Node-based frontend build systems and unnecessary dependencies.

The frontend should be self-contained and easy to maintain.

## 3. Visual design

Create a clean, modern interface inspired by contemporary self-hosted applications.

Design principles:

- Minimalist layout.
- Dark theme by default.
- Good typography.
- Clear visual hierarchy.
- Consistent spacing.
- Responsive design.
- Accessible controls.
- Subtle animations and transitions.
- No unnecessary visual clutter.

The interface must work on desktop, tablet and mobile.

Avoid excessive gradients, excessive shadows and distracting animations.

## 4. Main application layout

Create a main dashboard with the following sections:

### Header

Include:

- Application name: YouTube Downloader.
- Small application icon or logo.
- Application status indicator.
- Current number of active downloads.

### URL submission

Provide:

- YouTube URL input.
- Download button.
- Loading state while submitting.
- URL validation feedback.
- Success and error notifications.

The user should be able to submit URLs using either the button or Enter.

Prevent accidental duplicate submissions while a request is being processed.

### Active downloads

Display all active and pending downloads.

Each download item should show:

- Video thumbnail.
- Video title.
- Current status.
- Progress bar.
- Percentage completed.
- Download speed.
- Estimated remaining time.

Include a cancel action.

Update the interface automatically as download progress changes.

### Completed downloads

Display completed videos with:

- Thumbnail.
- Title.
- File size when available.
- Completion time.
- Download button.
- Delete button.

Allow users to download the completed video directly through the browser.

### Failed downloads

Display failed jobs with:

- Video title when available.
- Error description.
- Failure status.
- Creation time.
- Delete action.

Make error messages understandable to non-technical users.

## 5. Real-time communication

Implement SSE using the backend endpoint:

    GET /api/downloads/{id}/events

Requirements:

- Subscribe to active download events.
- Update progress without refreshing the page.
- Handle connection interruptions.
- Reconnect when appropriate.
- Stop listening when a job completes, fails or is cancelled.
- Handle multiple simultaneous downloads.

Use the existing SSE implementation from Phase 1.

Do not implement polling as the primary progress mechanism.

Use the REST API for initial data loading and reconciliation after reconnection.

## 6. Frontend application behavior

On initial page load:

1. Retrieve all existing download jobs.
2. Render active downloads.
3. Render completed downloads.
4. Render failed downloads.
5. Subscribe to active jobs through SSE.

When a user submits a URL:

1. Validate the input.
2. Submit the request to the backend.
3. Add the returned job to the interface.
4. Subscribe to its progress events.
5. Display updates automatically.

When a download completes:

1. Update its status.
2. Move it to the completed section.
3. Display its download action.
4. Close its SSE connection.

When a download fails:

1. Display the error.
2. Move it to the failed section.
3. Close its SSE connection.

## 7. API integration

Create a dedicated JavaScript module for communicating with the backend.

Keep API calls separate from UI rendering.

Handle:

- Network failures.
- HTTP errors.
- Invalid responses.
- SSE disconnections.
- Missing jobs.
- Failed file downloads.

Do not hardcode backend URLs unnecessarily.

## 8. User experience details

Implement:

- Empty states when there are no downloads.
- Loading indicators.
- Confirmation before deleting files.
- Notifications for successful and failed operations.
- Clear progress indicators.
- Disabled buttons during pending operations.
- Proper handling of browser refreshes.
- Graceful behavior when the backend is unavailable.

Avoid requiring a page refresh to see changes.

## 9. Static file serving

Configure FastAPI to serve the frontend from a static directory.

The root route should display the application.

Suggested structure:

    src/
    ├── static/
    │   ├── index.html
    │   ├── css/
    │   │   └── style.css
    │   └── js/
    │       ├── app.js
    │       ├── api.js
    │       └── downloads.js
    └── ...

Adapt to the existing repository structure.

## 10. Testing

Add appropriate tests for:

- Static frontend serving.
- API integration.
- SSE event handling.
- Error handling.
- Download submission.
- Cancellation.
- Completed download actions.

Use mocked API responses where appropriate.

Ensure the existing Phase 1 tests continue to pass.

## 11. Definition of done

The phase is complete when:

1. Visiting the application root displays the dashboard.
2. Users can submit YouTube URLs.
3. Active downloads appear automatically.
4. Progress updates in real time.
5. Completed downloads can be retrieved.
6. Failed downloads display meaningful errors.
7. Users can cancel active downloads.
8. Users can delete completed downloads.
9. Refreshing the browser restores the visible job list.
10. The interface works on desktop and mobile.
11. Existing backend tests continue to pass.

## Development instructions

Inspect the existing implementation before making changes.

Implement the frontend incrementally.

Verify actual API integration rather than relying exclusively on mocked data.

Keep the interface simple and avoid unnecessary dependencies.

Do not rewrite working backend components.

Run relevant tests after implementation.

Stop when the definition of done is satisfied.