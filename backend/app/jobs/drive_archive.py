# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""``migrate_archive_job``: a project's Drive originals copied to S3 (#465), batch by batch.

Started by hand, one project at a time: on AWS as a ``cpu`` function event,
``{"ww-job": "migrate_archive_job", "kwargs": {"project_id": ..., "dry_run": true}}``, which
makes the job's ``api_jobs`` row; how to run it and check it: the migration report's
"Running step 7". Each call works for at most :data:`BATCH_SECONDS` (``domain/drive_archive.run``)
and then queues itself again through ``enqueue_job`` with where it stopped and its counts so far,
so every call ends well inside Lambda's 15 minutes. A call that finds its job already finished
(failed by the reaper, say) does nothing, so a late event cannot bring the job back.

``dry_run`` is true unless the event says ``false``: a dry run reads Drive's metadata and S3, and
writes nothing but its log lines and its job. ``reverse`` puts the ``gdrive://`` paths back.
"""

from __future__ import annotations

from typing import Any, Optional

import structlog

from app.config import settings
from app.domain import drive_archive
from app.jobs.store import create_job, get_job, update_job
from app.schemas.job import JobStatus

logger = structlog.get_logger()

JOB_KIND = "drive_archive"
# A call stops taking photos after this long, leaving the rest of the function's 15 minutes
# for the photo in hand and the job writes.
BATCH_SECONDS = 600.0
_FINISHED = (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_ERRORS, JobStatus.FAILED)


def _label(project_id: str, dry_run: bool, reverse: bool) -> str:
    what = "Drive archive restore" if reverse else "Drive archive copy to S3"
    return f"{what}, project {project_id[:8]}{' (dry run)' if dry_run else ''}"


async def migrate_archive_job(
    job_id: Optional[str] = None,
    project_id: str = "",
    dry_run: bool = True,
    reverse: bool = False,
    cursor: Optional[dict[str, str]] = None,
    totals: Optional[dict[str, Any]] = None,
) -> None:
    """One batch of the copy (or the restore) for ``project_id``; without ``job_id``, the first, which makes the job."""
    if not project_id or not isinstance(dry_run, bool) or not isinstance(reverse, bool):
        logger.error(
            "drive_archive_refused",
            project_id=project_id,
            dry_run=dry_run,
            reverse=reverse,
            reason="needs project_id; dry_run and reverse true or false",
        )
        return
    if job_id is None:
        job_id = await create_job(kind=JOB_KIND, label=_label(project_id, dry_run, reverse))
        logger.info("drive_archive_started", job_id=job_id, project_id=project_id, dry_run=dry_run, reverse=reverse)
    else:
        job = await get_job(job_id)
        if job is None or job.status in _FINISHED:
            logger.warning("drive_archive_not_continued", job_id=job_id, status=job.status.value if job else None)
            return
    totals = totals or {"counts": {}, "problems": []}
    await update_job(job_id, status=JobStatus.PROCESSING, message=f"{drive_archive.summary(totals['counts'], dry_run=dry_run)} so far")

    try:
        if not settings.S3_BUCKET:
            raise RuntimeError("S3_BUCKET is not set, so there is no bucket to copy to")
        from app.services.google_drive import GoogleDriveService

        batch = await drive_archive.run(
            project_id, GoogleDriveService(), reverse=reverse, dry_run=dry_run, cursor=cursor, budget_seconds=BATCH_SECONDS
        )
    except Exception as exc:
        logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=f"{exc}. Run it again to carry on.", result=totals)
        return

    totals = drive_archive.merge(totals, batch)
    counts = totals["counts"]
    message = drive_archive.summary(counts, dry_run=dry_run)
    logger.info("drive_archive_batch", job_id=job_id, project_id=project_id, cursor=batch.cursor, halted=batch.halted, **counts)
    if batch.halted:
        await update_job(job_id, status=JobStatus.FAILED, error=f"{batch.halted}. Run it again to carry on.", message=message, result=totals)
        return
    if batch.cursor:
        await update_job(job_id, message=f"{message} so far", result=totals)
        from app.jobs.dispatch import enqueue_job

        try:
            await enqueue_job(
                "migrate_archive_job", job_id, project_id=project_id, dry_run=dry_run, reverse=reverse, cursor=batch.cursor, totals=totals
            )
        except Exception as exc:
            logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
            await update_job(job_id, status=JobStatus.FAILED, error=f"The next batch could not be queued: {exc}. Run it again to carry on.")
        return
    problems = any(counts.get(kind) for kind in drive_archive.PROBLEMS)
    await update_job(
        job_id, status=JobStatus.COMPLETED_WITH_ERRORS if problems else JobStatus.COMPLETED, progress=1.0, message=message, result=totals
    )
    logger.info("drive_archive_done", job_id=job_id, project_id=project_id, dry_run=dry_run, reverse=reverse, message=message)
