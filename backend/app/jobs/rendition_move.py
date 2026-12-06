# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""``move_renditions_job``: the renditions moved from Supabase Storage to S3 (#688), batch by batch.

Started by hand: on AWS as a ``cpu`` function event,
``{"ww-job": "move_renditions_job", "kwargs": {"dry_run": true}}``, optionally with a
``project_id``, which makes the job's ``api_jobs`` row; how to run it and check it: the migration
report's "Running the rendition move". Each call works for at most :data:`BATCH_SECONDS`
(``domain/rendition_move.run``) and then queues itself again through ``enqueue_job`` with where
it stopped and its counts so far, so every call ends well inside Lambda's 15 minutes. The write
before the queue records it, so the reaper keeps the job while the next call waits for an instance
(``store.next_call_reap_decision``, #730). A call that finds its job already finished (failed by
the reaper, say) does nothing, so a late event cannot bring the job back.

``dry_run`` is true unless the event says ``false``: a dry run reads S3 and the sizes in Supabase,
and writes nothing but its log lines and its job. ``reverse`` points the URLs back at Supabase.
"""

from __future__ import annotations

from typing import Any, Optional

import structlog

from app.domain import rendition_move
from app.jobs.store import create_job, get_job, update_job
from app.schemas.job import JobStatus

logger = structlog.get_logger()

JOB_KIND = "rendition_move"
# A call stops taking rows after this long, leaving the rest of the function's 15 minutes
# for the row in hand and the job writes.
BATCH_SECONDS = 600.0
_FINISHED = (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_ERRORS, JobStatus.FAILED)


def _label(project_id: str, dry_run: bool, reverse: bool) -> str:
    what = "Renditions pointed back at Supabase" if reverse else "Renditions moved to S3"
    where = f", project {project_id[:8]}" if project_id else ""
    return f"{what}{where}{' (dry run)' if dry_run else ''}"


async def move_renditions_job(
    job_id: Optional[str] = None,
    project_id: str = "",
    dry_run: bool = True,
    reverse: bool = False,
    cursor: Optional[dict[str, str]] = None,
    totals: Optional[dict[str, Any]] = None,
) -> None:
    """One batch of the move (or the reverse) over every project, or ``project_id``; without ``job_id``, the first, which makes the job."""
    if not isinstance(project_id, str) or not isinstance(dry_run, bool) or not isinstance(reverse, bool):
        logger.error(
            "rendition_move_refused",
            project_id=project_id,
            dry_run=dry_run,
            reverse=reverse,
            reason="project_id a string; dry_run and reverse true or false",
        )
        return
    if job_id is None:
        job_id = await create_job(kind=JOB_KIND, label=_label(project_id, dry_run, reverse))
        logger.info("rendition_move_started", job_id=job_id, project_id=project_id, dry_run=dry_run, reverse=reverse)
    else:
        job = await get_job(job_id)
        if job is None or job.status in _FINISHED:
            logger.warning("rendition_move_not_continued", job_id=job_id, status=job.status.value if job else None)
            return
    totals = totals or {"counts": {}, "problems": []}

    refused = rendition_move.check_settings()
    if refused:
        logger.error("rendition_move_refused", job_id=job_id, reason=refused)
        await update_job(job_id, status=JobStatus.FAILED, error=refused, result=totals)
        return
    await update_job(job_id, status=JobStatus.PROCESSING, message=f"{rendition_move.summary(totals['counts'], dry_run=dry_run)} so far")

    try:
        from app.services.storage import SupabaseRenditions

        async with SupabaseRenditions() as source:
            batch = await rendition_move.run(
                source, project_id=project_id, reverse=reverse, dry_run=dry_run, cursor=cursor, budget_seconds=BATCH_SECONDS
            )
    except Exception as exc:
        logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=f"{exc}. Run it again to carry on.", result=totals)
        return

    totals = rendition_move.merge(totals, batch)
    counts = totals["counts"]
    message = rendition_move.summary(counts, dry_run=dry_run)
    logger.info("rendition_move_batch", job_id=job_id, project_id=project_id, cursor=batch.cursor, halted=batch.halted, **counts)
    if batch.halted:
        await update_job(job_id, status=JobStatus.FAILED, error=f"{batch.halted}. Run it again to carry on.", message=message, result=totals)
        return
    if batch.cursor:
        await update_job(job_id, message=f"{message} so far", result=totals, next_call_queued=True)
        from app.jobs.dispatch import enqueue_job

        try:
            await enqueue_job(
                "move_renditions_job", job_id, project_id=project_id, dry_run=dry_run, reverse=reverse, cursor=batch.cursor, totals=totals
            )
        except Exception as exc:
            logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
            await update_job(job_id, status=JobStatus.FAILED, error=f"The next batch could not be queued: {exc}. Run it again to carry on.")
        return
    problems = any(counts.get(kind) for kind in rendition_move.PROBLEMS)
    await update_job(
        job_id, status=JobStatus.COMPLETED_WITH_ERRORS if problems else JobStatus.COMPLETED, progress=1.0, message=message, result=totals
    )
    logger.info("rendition_move_done", job_id=job_id, project_id=project_id, dry_run=dry_run, reverse=reverse, message=message)
