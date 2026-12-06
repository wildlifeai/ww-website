# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""``rewrite_gps_job``: a corrected deployment's archived originals take its point in their GPS (#582).

The Lambda tick and the reaper's loop call :func:`maybe_queue`, which queues a job for each
deployment corrected since its last rewrite (``domain/gps_rewrite.due_deployments``). The job runs
on the ``cpu`` function: each call works for at most :data:`BATCH_SECONDS` and queues itself again
with where it stopped and its counts so far, recorded for the reaper
(``jobs/store.next_call_reap_decision``). A call that finds its job already finished (failed by the reaper, say) does nothing. The
result keeps the deployment's ``location_changed_at`` the job read.

Never raises into the tick that calls it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Optional

import structlog

from app.domain import gps_rewrite
from app.jobs.store import create_job, get_job, update_job
from app.schemas.job import JobStatus

logger = structlog.get_logger()

JOB_KIND = gps_rewrite.JOB_KIND
# A call stops taking photos after this long, leaving the rest of the function's 15 minutes.
BATCH_SECONDS = 600.0
_FINISHED = (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_ERRORS, JobStatus.FAILED)


async def maybe_queue(now: Optional[datetime] = None) -> list[str]:
    """A rewrite job for each deployment that is due; returns their ids. The lock keeps two API
    replicas from queueing the same deployment twice."""
    now = now or datetime.now(timezone.utc)
    try:
        from app.jobs.dispatch import enqueue_job
        from app.services.locks import LockBusy, exclusive
        from app.services.supabase_client import create_service_client

        queued: list[tuple[str, str]] = []
        try:
            async with exclusive("gps-rewrite", wait=False, ttl_seconds=120):
                due = await asyncio.to_thread(gps_rewrite.due_now, create_service_client(), now)
                for deployment_id in due:
                    job_id = await create_job(kind=JOB_KIND, label=f"GPS rewrite, deployment {deployment_id[:8]}", deployment_ids=[deployment_id])
                    queued.append((job_id, deployment_id))
        except LockBusy:
            return []
        for job_id, deployment_id in queued:
            await enqueue_job("rewrite_gps_job", job_id, deployment_id)
            logger.info("gps_rewrite_queued", job_id=job_id, deployment_id=deployment_id)
        return [deployment_id for _job_id, deployment_id in queued]
    except Exception as exc:
        logger.warning("gps_rewrite_queue_failed", error=str(exc))
        return []


async def rewrite_gps_job(job_id: str, deployment_id: str, cursor: Optional[str] = None, totals: Optional[dict[str, Any]] = None) -> None:
    """One batch of the rewrite of ``deployment_id``'s originals."""
    job = await get_job(job_id)
    if job is None or job.status in _FINISHED:
        logger.warning("gps_rewrite_not_continued", job_id=job_id, status=job.status.value if job else None)
        return
    totals = totals or {"counts": {}, "problems": []}
    await update_job(job_id, status=JobStatus.PROCESSING, message=f"{gps_rewrite.summary(totals['counts'])} so far")

    try:
        batch = await gps_rewrite.run(deployment_id, cursor=cursor, budget_seconds=BATCH_SECONDS)
    except Exception as exc:
        logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=str(exc), result=totals)
        return

    totals = gps_rewrite.merge(totals, batch)
    counts = totals["counts"]
    if batch.skipped:
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=batch.skipped, result=totals)
        logger.info("gps_rewrite_skipped", job_id=job_id, deployment_id=deployment_id, reason=batch.skipped)
        return
    message = gps_rewrite.summary(counts)
    logger.info("gps_rewrite_batch", job_id=job_id, deployment_id=deployment_id, cursor=batch.cursor, **counts)
    if batch.cursor:
        await update_job(job_id, message=f"{message} so far", result=totals, next_call_queued=True)
        from app.jobs.dispatch import enqueue_job

        try:
            await enqueue_job("rewrite_gps_job", job_id, deployment_id, cursor=batch.cursor, totals=totals)
        except Exception as exc:
            logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
            await update_job(job_id, status=JobStatus.FAILED, error=f"The next batch could not be queued: {exc}", result=totals)
        return
    problems = counts.get("missing", 0) + counts.get("failed", 0)
    await update_job(
        job_id, status=JobStatus.COMPLETED_WITH_ERRORS if problems else JobStatus.COMPLETED, progress=1.0, message=message, result=totals
    )
    logger.info("gps_rewrite_done", job_id=job_id, deployment_id=deployment_id, message=message, **counts)
