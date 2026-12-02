"""Domain and API models for download jobs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"  # the server stopped while the job was downloading

    @property
    def is_terminal(self) -> bool:
        return self in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.INTERRUPTED)

    @property
    def is_active(self) -> bool:
        return not self.is_terminal


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class DownloadJob:
    """Internal mutable job record. Always mutated under the manager's lock."""

    id: str
    url: str
    created_at: datetime = field(default_factory=utcnow)
    status: JobStatus = JobStatus.PENDING
    title: str | None = None
    thumbnail: str | None = None
    duration: int | None = None
    filename: str | None = None
    file_path: Path | None = None
    file_size: int | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    progress: float = 0.0
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed: float | None = None
    eta: int | None = None
    error: str | None = None
    cancel_requested: bool = False
    # In-progress, playable file (fragmented MP4) while downloading; never persisted.
    stream_path: Path | None = None
    # Owner (users.id). ``None``: created with AUTH_ENABLED=false (single-user mode).
    user_id: int | None = None

    @property
    def streamable(self) -> bool:
        if self.status is JobStatus.COMPLETED:
            return self.file_path is not None
        return self.status is JobStatus.DOWNLOADING and self.stream_path is not None

    def to_response(self, owner: str | None = None) -> "DownloadJobResponse":
        return DownloadJobResponse(
            id=self.id,
            owner=owner,
            url=self.url,
            status=self.status,
            title=self.title,
            thumbnail=self.thumbnail,
            duration=self.duration,
            filename=self.filename,
            file_size=self.file_size,
            created_at=self.created_at,
            started_at=self.started_at,
            completed_at=self.completed_at,
            progress=round(self.progress, 2),
            downloaded_bytes=self.downloaded_bytes,
            total_bytes=self.total_bytes,
            speed=self.speed,
            eta=self.eta,
            error=self.error,
            streamable=self.streamable,
        )


class DownloadRequest(BaseModel):
    url: str = Field(..., max_length=2048, examples=["https://www.youtube.com/watch?v=dQw4w9WgXcQ"])


class DownloadJobResponse(BaseModel):
    id: str
    url: str
    status: JobStatus
    title: str | None = None
    thumbnail: str | None = None
    duration: int | None = Field(None, description="Video duration in seconds")
    filename: str | None = None
    file_size: int | None = Field(None, description="Size of the completed file in bytes")
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    progress: float = Field(0.0, ge=0, le=100, description="Download percentage (0-100)")
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed: float | None = Field(None, description="Download speed in bytes per second")
    eta: int | None = Field(None, description="Estimated remaining time in seconds")
    error: str | None = None
    streamable: bool = Field(
        False, description="Whether GET /downloads/{id}/stream can play the video now (also while downloading)"
    )
    owner: str | None = Field(
        None, description="Owner's username; only included for admins listing with ?all=true"
    )


class DownloadListResponse(BaseModel):
    downloads: list[DownloadJobResponse]
    total: int


class DeleteAction(str, Enum):
    CANCELLED = "cancelled"
    DELETED = "deleted"


class DeleteResponse(BaseModel):
    id: str
    action: DeleteAction
    job: DownloadJobResponse | None = None


class DependencyStatus(BaseModel):
    ffmpeg: bool
    nodejs: bool
    yt_dlp_version: str | None
    database: bool


class HealthResponse(BaseModel):
    status: str
    version: str
    dependencies: DependencyStatus
    download_dir_writable: bool
    max_concurrent_downloads: int
    max_download_size: int
    max_queued_downloads: int
    live_streaming: bool
    active_downloads: int
    pending_downloads: int
    total_jobs: int


class ErrorResponse(BaseModel):
    detail: str
