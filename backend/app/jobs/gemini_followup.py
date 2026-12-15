# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""``gemini_followup_job``: Gemini is asked again about the photos an ingest left unasked (#721).

An annotate job's finalise (``jobs/ingest.py``) writes a plan and queues one for each deployment
whose results parts left photos unasked at the invocation's deadline. It runs on the ``cpu``
function, one part a call (``domain/gemini_followup.ask_again_or_park``, under the same deadline
rule as the ingest), and queues its next call itself, as ``rewrite_gps_job`` does. A part whose
call left photos unasked again is taken once more while calls answer some.

A call never waits for the deployment: one that finds another run holding it is parked on it,
and the run that holds it sends the call when it lets go (``domain/gemini_followup``, Parking).
:func:`reap_decision` is the tick's part: it keeps a parked job, and sends it once no run holds
the deployment, so a call whose holder stopped without letting go is never stranded. It keeps a
queued call's job while the event may still wait for an instance, as for an ingest's part.

Each part's progress is recorded as it ends, and a call works under the job's own lock, so a
call sent twice (by a holder and by the tick, say) does each part once: the second finds the
lock held and returns, or takes the next part. A call that finds its job already finished (failed
by the reaper, say) does nothing.

The finished job's message counts the photos still without a verdict, and its result names them.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog

from app.domain import gemini_followup
from app.jobs.store import get_job, update_job
from app.schemas.job import JobStatus

logger = structlog.get_logger()

JOB_KIND = gemini_followup.JOB_KIND
_FINISHED = (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_ERRORS, JobStatus.FAILED)


async def gemini_followup_job(job_id: str) -> None:
    """One part of the plan, then the next call; the job finished once every part is done."""
    from app.services.locks import LockBusy, exclusive

    job = await get_job(job_id)
    if job is None or job.status in _FINISHED:
        logger.warning("gemini_followup_not_continued", job_id=job_id, status=job.status.value if job else None)
        return
    plan = await gemini_followup.read_plan(job_id)
    if plan is None:
        await update_job(job_id, status=JobStatus.FAILED, error="The follow-up's plan is missing.")
        return
    try:
        async with exclusive(f"gemini-followup:{job_id}", wait=False):
            again = await _one_part(job_id, plan)
    except LockBusy:  # a call of this job runs, and it queues the next
        logger.info("gemini_followup_call_running", job_id=job_id)
        return
    if again:
        await _queue(job_id)


async def _one_part(job_id: str, plan: dict) -> bool:
    """The first part not done; True when a next call is due."""
    from app.jobs.pipeline_run import AnnotateRun

    deployment_id, parts = str(plan["deployment_id"]), list(plan["parts"])
    run = AnnotateRun.of(plan.get("pipeline"))
    progress = await gemini_followup.read_progress(job_id, len(parts))
    pending = [i for i, p in enumerate(progress) if not (p and p.get("done"))]
    if not pending:
        await _finish(job_id, plan, progress)
        return False
    index = pending[0]
    where = f"part {index + 1} of {len(parts)}"
    await update_job(job_id, status=JobStatus.PROCESSING, message=f"Asking Gemini again, {where}")
    try:
        asked = await gemini_followup.ask_again_or_park(job_id, deployment_id, parts[index], run.steps, run.confidence_threshold, run.config)
    except Exception as exc:
        logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=str(exc))
        return False
    if asked is None:
        await update_job(job_id, message=f"Waiting for another run on the deployment, {where}")
        return False
    # The deadline left some unasked again: the same part once more, while calls answer some.
    done = not (asked.unasked and asked.answered)
    answered = int((progress[index] or {}).get("answered", 0)) + asked.answered
    await gemini_followup.write_progress(job_id, index, answered, done)
    progress[index] = {"answered": answered, "done": done}
    logger.info("gemini_followup_part", job_id=job_id, deployment_id=deployment_id, part=index, answered=asked.answered, unasked=asked.unasked)
    if all(p and p.get("done") for p in progress):
        await _finish(job_id, plan, progress)
        return False
    return True


async def _finish(job_id: str, plan: dict, progress: list[Optional[dict]]) -> None:
    """The job's message counts the photos still without a verdict; its result names them."""
    from app.config import settings
    from app.jobs.pipeline_run import AnnotateRun

    run = AnnotateRun.of(plan.get("pipeline"))
    model = run.config.get("gemini_model") or settings.GEMINI_PRESENCE_MODEL
    media_ids = [m for part in plan["parts"] for m in part]
    missing = await asyncio.to_thread(gemini_followup.missing, str(plan["deployment_id"]), media_ids, model)
    answered = sum(int((p or {}).get("answered", 0)) for p in progress)
    still = f"; {len(missing)} still without a verdict" if missing else ", and every photo has its verdict"
    await update_job(
        job_id,
        status=JobStatus.COMPLETED_WITH_ERRORS if missing else JobStatus.COMPLETED,
        progress=1.0,
        message=f"Gemini answered {answered} photo(s){still}",
        result={"answered": answered, "missing": missing},
    )
    logger.info("gemini_followup_done", job_id=job_id, deployment_id=plan["deployment_id"], answered=answered, missing=len(missing))


async def _queue(job_id: str) -> None:
    """The next call; a job that cannot queue it fails."""
    from app.jobs.dispatch import enqueue_job

    try:
        await enqueue_job("gemini_followup_job", job_id)
    except Exception as exc:
        logger.error("job_failed", job_type=JOB_KIND, job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=f"The next call could not be queued: {exc}")


async def reap_decision(job_id: str, jd: dict, last: str = "") -> Optional[str]:
    """The tick's look at a follow-up job: ``keep`` while its call is parked, sending it once no run
    holds the deployment (a holder stopped at the Timeout lets go without sending). A call queued
    or running is kept until its event has run or been dropped for certain, ``last`` (the job's
    last update) older than ``jobs/ingest.event_over_after``, as a queued results part is: an
    event can wait in the ``cpu`` queue for over an hour. None, the reaper's 60-minute rule,
    after that."""
    from app.jobs.ingest import event_over_after

    deployments = jd.get("deployment_ids") or []
    if not deployments:
        return None
    deployment_id = str(deployments[0])
    if not await gemini_followup.is_parked(job_id, deployment_id):
        over = (datetime.now(timezone.utc) - event_over_after()).isoformat()
        return "keep" if last and last >= over else None
    if not await gemini_followup.deployment_held(deployment_id):
        try:
            await gemini_followup.send(job_id, deployment_id)
        except Exception as exc:  # noqa: BLE001 - the record is back, for the next tick
            logger.warning("gemini_followup_send_failed", job_id=job_id, deployment_id=deployment_id, error=str(exc))
    return "keep"
