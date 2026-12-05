# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job status, progress events, and result schemas for the async job system.

Provides a formal event model so the frontend can render progress
deterministically (no string parsing) with support for:

- Phase-based pipeline tracking
- Monotonic sequence numbers for safe event consumption
- Aggregate progress summaries for progress bars and ETA
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    """Lifecycle states for an async job."""

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


class ProgressPhase(str, Enum):
    """Distinct pipeline phases — used for deterministic UI rendering."""

    UPLOAD = "upload"
    DOWNLOAD = "download"
    ARCHIVE = "archive"
    CLEANUP = "cleanup"
    AI_PIPELINE = "ai_pipeline"

    @classmethod
    def _missing_(cls, value: object) -> Optional["ProgressPhase"]:
        # Jobs stored before #564's C5 name the archive phase "drive_upload"; they read as
        # ARCHIVE. delete_finished_jobs removes them FINISHED_JOB_RETENTION_DAYS (90) after
        # their last update, so this can go 90 days after C5 reaches production.
        return cls.ARCHIVE if value == "drive_upload" else None


class EventType(str, Enum):
    """Structured event categories emitted by the worker."""

    JOB_STARTED = "job_started"
    PHASE_START = "phase_start"
    PHASE_COMPLETE = "phase_complete"
    PROGRESS = "progress"
    FILE_SUCCESS = "file_success"
    FILE_FAILURE = "file_failure"
    FILE_SKIP = "file_skip"
    # No emitter since #564's C4 (the Drive folders). Kept so jobs stored before then still
    # read; it can go with ProgressPhase._missing_, 90 days after C5 reaches production.
    FOLDER_CREATED = "folder_created"
    HEARTBEAT = "heartbeat"
    STALL_WARNING = "stall_warning"


class ProgressEvent(BaseModel):
    """A single structured event emitted by the worker.

    Stored in a separate list (``job:{id}:events``) to avoid
    bloating the main job key.  The ``seq`` field is a monotonic counter
    per job — the frontend uses it to safely consume events even when
    the list is trimmed.
    """

    seq: int = Field(default=0, description="Monotonic sequence number (auto-assigned by store)")
    type: EventType
    phase: ProgressPhase
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    current: Optional[int] = None
    total: Optional[int] = None
    file_index: Optional[int] = None
    filename: Optional[str] = None
    message: str
    batch_index: Optional[int] = None
    job_id: Optional[str] = None
    child_job_id: Optional[str] = Field(
        default=None,
        description="A spawned follow-on job (e.g. AI analysis offloaded to the GPU worker) the UI should chain onto.",
    )


class ProgressSummary(BaseModel):
    """Aggregate counters — the frontend reads this for progress bars and ETA.

    ``current_phase`` lives on ``JobInfo`` only (single source of truth).
    """

    total: int = 0
    downloaded: int = 0
    uploaded: int = 0
    skipped: int = 0
    failed: int = 0
    # WW500 test photos (no deployment set on the camera) left out before upload (#287).
    test_photos_skipped: int = 0
    started_at: Optional[datetime] = None


class BatchWait(BaseModel):
    """A job waiting in ``api_jobs`` for the REANNZ GPU batch (``WORKER_BACKEND=lambda``)."""

    queued_at: Optional[datetime] = Field(None, description="When the job joined the queue (``job_data.dispatch.queued_at``)")
    usual_wait_minutes: int = Field(
        description="The wait the UI states: BATCH_MAX_WAIT_MINUTES plus BATCH_CRON_INTERVAL_MINUTES, rounded up (hours, or 15 minutes below an hour)"
    )
    next_run_at: Optional[datetime] = Field(
        None,
        description=(
            "The scheduled cluster run that takes the job (BATCH_CRON_UTC_TIMES): the first after it has waited "
            "BATCH_MAX_WAIT_MINUTES. Up to an hour in the past while that run starts; null without a schedule"
        ),
    )


class JobInfo(BaseModel):
    """Public representation of a job's full state."""

    job_id: str
    user_id: Optional[str] = Field(None, description="Owner — used to scope status polling to the creator")
    organisation_id: Optional[str] = Field(None, description="The organisation whose API key started the job; only its keys may read it")
    status: JobStatus = JobStatus.QUEUED
    progress: float = Field(0.0, ge=0.0, le=1.0, description="0.0–1.0 weighted progress")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: Optional[datetime] = Field(None, description="Last time the job state was modified")
    result_url: Optional[str] = None
    result: Optional[dict[str, Any]] = Field(None, description="What a finished job produced when it is data, not a file (CamtrapDP import)")
    error: Optional[str] = None
    message: Optional[str] = Field(None, description="Latest human-readable status message")
    current_phase: Optional[ProgressPhase] = Field(None, description="Current pipeline phase (single source of truth)")
    summary: Optional[ProgressSummary] = Field(None, description="Aggregate progress counters")
    events: list[ProgressEvent] = Field(default_factory=list, description="Recent progress events (last N)")
    event_count: int = Field(0, description="Total number of events ever emitted")
    batch_wait: Optional[BatchWait] = Field(
        None, description="Set while the job waits for the GPU batch; null once it runs, and for a job that never waits"
    )
    gpu_batch: bool = Field(False, description="The job runs through the REANNZ GPU batch, so it reports every few minutes, not seconds")


class JobCreateResponse(BaseModel):
    """Returned when a new job is enqueued."""

    job_id: str
    status: JobStatus = JobStatus.QUEUED
