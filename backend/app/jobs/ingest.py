# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ingest: turn the REANNZ cluster's results parts into rows, then finish the job.

One call per uploaded part (``ingest_results_part_job``, started by
``POST /api/worker/lease/{id}/part/complete``): the part is read from the object store,
checked against its lease, job and contract version, and for an annotate job
``run_pipeline`` runs on the part's photos with the precomputed providers of
``services/inference_cache.py`` active, so media prep, Gemini, SpeciesNet rows, crops,
BioCLIP rows and evidence fusion are written by the same code as the in-process path.

Idempotent per ``(lease, part)``: a ``.ingested`` marker is written after the part's rows.
:func:`finalize_if_complete` closes the job once the cluster's ``_done.json`` and every
part's marker exist: notifications and the follow-up clustering batch for an annotate job,
or, for an embed job, the job's own definition run on all its vectors at once (clustering
needs the whole deployment). A ``_finalized`` marker makes that once only.

An ingest that stops (the ``cpu`` function's timeout, or an error) is started again by the
scheduled tick (#531), on a signal, never on a guess at how long a part waits. The part's
``.attempt`` marker holds its latest try: queued by the tick, started by the ingest, stopped
by an error. :func:`released_lease_decision`, which the reaper asks about every job whose
lease the cluster released, queues a part again only once its try is over for certain
(:func:`_try_of`), and fails the job after ``BATCH_MAX_ATTEMPTS`` tries; a part whose event
waits for a free ``cpu`` instance is left alone. A per-part lock keeps a second ingest of the
same part from running beside the first.

Each ingest runs under the invocation's deadline (``services/deadline.py``), and the Gemini
presence step stops sending calls ``GEMINI_PRESENCE_RESERVE_SECONDS`` before it, so a part
whose Gemini calls are slow is still ingested, with the photos left unasked logged.

Once every part is in, the tick finalises an annotate job the ingests and ``finalize_batch_job``
left unfinalised (one stopped, or never ran): idempotent under the finalise lock and the
``_finalized`` marker, and seconds long. An embed job's finalise runs its clustering, which
the tick does not, so it keeps the reaper's 60-minute rule.

A stopped try can leave rows behind (Gemini verdicts are written as they answer), which the
pipeline's skip of annotated photos would read as done. So every try after the first runs the
part's photos with ``run_pipeline(resume=True)``: only a person's verdict keeps a photo out,
and each step skips or replaces its own rows on a photo, so the photos the stopped try began
are finished and no row is written twice.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import structlog

from app.domain.batch_lease import attempt_key, done_key, finalized_key, ingested_key, part_key, queues_grouping
from app.jobs.store import create_job, job_heartbeat, refresh_job, update_job
from app.schemas.job import JobStatus
from app.services import inference_cache, object_store
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

# The per-part lock is renewed every third of this and freed this long after its holder dies.
_PART_LOCK_SECONDS = 300
INGEST_FAILED_MESSAGE = "❌ Failed: the GPU results could not be written."


class IngestError(Exception):
    """A part is missing or does not belong to its lease and job."""


def ingest_over_after() -> timedelta:
    """An ingest that started this long ago has ended and its part lock is free: the ``cpu``
    function's Timeout stops the invocation, and the lock outlives a dead holder by its TTL."""
    from app.config import settings

    return timedelta(seconds=settings.CPU_FUNCTION_TIMEOUT_SECONDS + _PART_LOCK_SECONDS)


def event_over_after() -> timedelta:
    """An event sent to the ``cpu`` function this long ago has run or been dropped: the async
    queue keeps it ``CPU_EVENT_MAX_AGE_SECONDS``, and one it delivered by then has ended."""
    from app.config import settings

    return timedelta(seconds=settings.CPU_EVENT_MAX_AGE_SECONDS) + ingest_over_after()


async def _dispatch_of(job_id: str) -> dict:
    """The job's dispatch record as Supabase holds it now."""
    import asyncio

    def _read() -> dict:
        rows = rows_of(create_service_client().table("api_jobs").select("job_data").eq("id", job_id).execute())
        return ((rows[0].get("job_data") or {}).get("dispatch") or {}) if rows else {}

    return await asyncio.to_thread(_read)


async def _load_part(lease_id: str, job_id: str, part: int) -> inference_cache.ResultsPart:
    found = await object_store.get_object(part_key(lease_id, job_id, part))
    if not found:
        raise IngestError(f"results part {part} of job {job_id} is not in the object store")
    return inference_cache.decode_part(found[0], lease_id=lease_id, job_id=job_id)


def _annotate_args(dispatch: dict) -> tuple[list[str], Optional[str], bool]:
    """``(deployment_ids, user_id, force)`` of an ``annotate_deployments_job`` record."""
    args, kwargs = dispatch.get("args") or [], dispatch.get("kwargs") or {}
    deployments = list(args[0] if args else kwargs.get("deployment_ids") or [])
    user_id = args[1] if len(args) > 1 else kwargs.get("user_id")
    force = bool(args[2] if len(args) > 2 else kwargs.get("force", False))
    return deployments, user_id, force


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _when(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def _read_json(key: str) -> Optional[dict]:
    found = await object_store.get_object(key)
    if not found:
        return None
    try:
        body = json.loads(found[0])
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


async def _write_json(key: str, body: dict) -> None:
    await object_store.put_object(key, json.dumps(body).encode("utf-8"), "application/json")


async def _start_try(lease_id: str, job_id: str, part: int) -> int:
    """Record that an ingest of the part starts now; returns its try number.

    A try the tick queued was counted when it was queued; any other start (the cluster's
    ``part/complete``, a dead-letter redrive) counts one more.
    """
    marker = await _read_json(attempt_key(lease_id, job_id, part)) or {}
    attempt = max(int(marker.get("attempt") or 0) + (0 if marker.get("queued") else 1), 1)
    await _write_json(attempt_key(lease_id, job_id, part), {"attempt": attempt, "started_at": _now().isoformat()})
    return attempt


async def ingest_stopped(lease_id: str, job_id: str, part: int, error: str) -> bool:
    """Mark the part's latest try stopped by ``error``, so the next tick queues it again. True when no try is left."""
    from app.config import settings

    marker = await _read_json(attempt_key(lease_id, job_id, part)) or {}
    attempt = max(int(marker.get("attempt") or 0), 1)
    body = {"attempt": attempt, "started_at": marker.get("started_at"), "stopped_at": _now().isoformat(), "error": error[:500]}
    await _write_json(attempt_key(lease_id, job_id, part), body)
    return attempt >= settings.BATCH_MAX_ATTEMPTS


async def ingest_results_part(lease_id: str, job_id: str, part: int) -> str:
    """Write one part's rows. Returns ``ingested``, ``skipped`` when it was done already, or
    ``busy`` while another ingest of the same part runs."""
    from app.services.locks import LockBusy, exclusive

    if await object_store.object_exists(ingested_key(lease_id, job_id, part)):
        return "skipped"
    try:
        async with exclusive(f"batch-ingest:{lease_id}:{job_id}:{part}", wait=False, ttl_seconds=_PART_LOCK_SECONDS):
            if await object_store.object_exists(ingested_key(lease_id, job_id, part)):
                return "skipped"
            attempt = await _start_try(lease_id, job_id, part)
            await _write_part(lease_id, job_id, part, attempt)
    except LockBusy:
        await _delivered_while_busy(lease_id, job_id, part)
        logger.info("batch_part_ingest_busy", lease_id=lease_id, job_id=job_id, part=part)
        return "busy"
    await finalize_if_complete(lease_id, job_id)
    return "ingested"


async def _delivered_while_busy(lease_id: str, job_id: str, part: int) -> None:
    """A try the tick queued reached the part while another ingest held it: mark the try started
    now, so the tick waits for the holder's end instead of for the queued event to be dropped."""
    marker = await _read_json(attempt_key(lease_id, job_id, part))
    if marker and marker.get("queued"):
        await _write_json(attempt_key(lease_id, job_id, part), {"attempt": int(marker.get("attempt") or 1), "started_at": _now().isoformat()})


async def _write_part(lease_id: str, job_id: str, part: int, attempt: int) -> None:
    """The part's rows, then its ``.ingested`` marker."""
    results = await _load_part(lease_id, job_id, part)
    await refresh_job(job_id)
    dispatch = await _dispatch_of(job_id)
    if results.header.get("kind") == "annotate":
        # Only an earlier try can have written some of the part's rows.
        await _ingest_annotate(job_id, dispatch, results, resume=attempt > 1)
    marker = {"at": datetime.now(timezone.utc).isoformat(), "photos": len(results.media_ids), "misses": results.misses}
    await object_store.put_object(ingested_key(lease_id, job_id, part), json.dumps(marker).encode("utf-8"), "application/json")
    if any(results.misses.values()):
        logger.warning("batch_precomputed_misses", lease_id=lease_id, job_id=job_id, part=part, **results.misses)
    logger.info("batch_part_ingested", lease_id=lease_id, job_id=job_id, part=part, photos=len(results.media_ids), attempt=attempt)


async def _ingest_annotate(job_id: str, dispatch: dict, results: inference_cache.ResultsPart, resume: bool = False) -> None:
    """``run_pipeline`` on the part's photos, per deployment; ``resume`` finishes the photos a stopped try began."""
    from app.domain.edge_reflection import reflect_edge_deployment
    from app.domain.pipeline import run_pipeline
    from app.jobs.pipeline_run import AnnotateRun

    _deployments, user_id, force = _annotate_args(dispatch)
    # The steps and settings the lease ran the models for (batch_lease._annotate_work).
    run = AnnotateRun.of_dispatch(dispatch)
    if not run.steps:
        return
    groups = results.by_deployment()
    with inference_cache.use(results):
        async with job_heartbeat(job_id):
            for n, (deployment_id, media_ids) in enumerate(groups.items()):
                # As auto_annotate_deployments: the camera's own scores first, best-effort.
                await reflect_edge_deployment(deployment_id)
                await run_pipeline(deployment_id=deployment_id, user_id=user_id, force=force, media_ids=media_ids, resume=resume, **run.run_kwargs())
                await update_job(job_id, message=f"Writing results, deployment {n + 1} of {len(groups)}")


def _try_of(marker: Optional[dict], sent_by: Optional[datetime]) -> tuple[int, str, Optional[datetime]]:
    """``(tries so far, state, over at)`` of a part not yet ingested.

    ``state``: ``started`` (an ingest runs or ran), ``waiting`` (an event waits for a free
    ``cpu`` instance) or ``stopped`` (the try recorded an error). ``over at`` is when the try is
    over for certain, None when it is over now: a started one :func:`ingest_over_after` its
    start, a waiting one :func:`event_over_after` its event was sent. With no marker no try has
    started, and the cluster's event was sent by ``sent_by``.
    """
    if not marker:
        return 0, "waiting", None if sent_by is None else sent_by + event_over_after()
    attempt = int(marker.get("attempt") or 0)
    if marker.get("stopped_at"):
        return attempt, "stopped", None
    if marker.get("queued"):
        queued_at = _when(marker.get("queued_at"))
        return attempt, "waiting", None if queued_at is None else queued_at + event_over_after()
    started_at = _when(marker.get("started_at"))
    return attempt, "started", None if started_at is None else started_at + ingest_over_after()


async def _queue_again(lease_id: str, job_id: str, part: int, attempt: int, marker: Optional[dict], now: datetime) -> None:
    """Send the part's next try, counted in its marker first; the marker is put back if the send fails."""
    from app.jobs.dispatch import enqueue_job

    key = attempt_key(lease_id, job_id, part)
    await _write_json(key, {"attempt": attempt + 1, "queued": True, "queued_at": now.isoformat()})
    try:
        await enqueue_job("ingest_results_part_job", lease_id, job_id, part)
    except Exception as exc:  # noqa: BLE001 - the next tick tries again; a queued marker with no event would wait for its age
        await (_write_json(key, marker) if marker else object_store.delete_object(key))
        logger.warning("batch_part_ingest_requeue_failed", lease_id=lease_id, job_id=job_id, part=part, error=str(exc))
        return
    logger.warning("batch_part_ingest_requeued", lease_id=lease_id, job_id=job_id, part=part, attempt=attempt + 1)


async def released_lease_decision(
    lease_id: str, job_id: str, last_update: Optional[str] = None, now: Optional[datetime] = None
) -> tuple[Optional[str], str]:
    """What the reaper does with a batch job whose lease the cluster released, once its stopped parts are queued again.

    The cluster's ``finish`` releases the lease before its last parts are ingested, so the
    job's state is in the markers (:func:`_try_of`). Each part without ``.ingested`` whose try
    is over is queued again while it has had fewer than ``BATCH_MAX_ATTEMPTS`` tries, the new
    try counted in its ``.attempt`` marker; a part whose ingest runs or whose event waits is
    left alone. Returns ``keep`` while any part runs or waits; ``fail`` once a part is out of
    tries and none runs or waits (an ingest writes the job's row and would undo the failure).
    With every part in, an annotate job left unfinalised is finalised here
    (:func:`_finalize_stopped`). None, the 60-minute rule, when the cluster wrote no
    ``_done.json`` or the job is finalised. ``last_update``, the job's ``updated_at``, stands in
    for the cluster's finish time in a ``_done.json`` written before that was recorded.
    """
    from app.config import settings

    now = now or _now()
    if await object_store.object_exists(finalized_key(lease_id, job_id)):
        return None, ""
    done = await _read_json(done_key(lease_id, job_id))
    if done is None:
        return None, ""
    # The cluster sends each part's event before its done, so no event is younger than done.
    sent_by = _when(done.get("finished_at")) or _when(last_update)
    running: list[int] = []
    waiting: list[int] = []
    out_of_tries: list[int] = []
    for part in range(1, int(done.get("parts_total") or 0) + 1):
        if await object_store.object_exists(ingested_key(lease_id, job_id, part)):
            continue
        marker = await _read_json(attempt_key(lease_id, job_id, part))
        attempt, state, over_at = _try_of(marker, sent_by)
        if over_at is not None and now < over_at:
            (running if state == "started" else waiting).append(part)
        elif attempt >= settings.BATCH_MAX_ATTEMPTS:
            out_of_tries.append(part)
        else:
            await _queue_again(lease_id, job_id, part, attempt, marker, now)
            waiting.append(part)
    if running or waiting:
        logger.info("batch_ingest_pending", lease_id=lease_id, job_id=job_id, running=len(running), waiting=len(waiting))
        return "keep", ""
    if out_of_tries:
        listed = ", ".join(str(p) for p in out_of_tries)
        return "fail", f"Results part {listed} of the GPU batch could not be written in {settings.BATCH_MAX_ATTEMPTS} tries."
    return await _finalize_stopped(lease_id, job_id)


async def _finalize_stopped(lease_id: str, job_id: str) -> tuple[Optional[str], str]:
    """Every part is in and the job is not finalised: finalise an annotate job here.

    Safe whether or not another finalise is still to come: :func:`finalize_if_complete` takes
    the finalise lock and checks ``_finalized`` under it, so a later one does nothing, and one
    running now holds the lock (``keep``). ``keep`` too once finalised, so the reaper leaves the
    completed row alone. An embed job's finalise runs its clustering, too long for the tick,
    and an error here leaves the job to the 60-minute rule: None for both.
    """
    from app.services.locks import LockBusy

    if (await _dispatch_of(job_id)).get("kind") == "embed":
        return None, ""
    try:
        if await finalize_if_complete(lease_id, job_id, wait=False):
            logger.warning("batch_job_finalized_by_tick", lease_id=lease_id, job_id=job_id)
    except LockBusy:
        pass
    except Exception as exc:  # noqa: BLE001 - one job's finalise must not stop the reaper
        logger.warning("batch_finalize_retry_failed", lease_id=lease_id, job_id=job_id, error=str(exc))
        return None, ""
    return "keep", ""


async def finalize_if_complete(lease_id: str, job_id: str, wait: bool = True) -> bool:
    """Close the job if the cluster reported its parts and all are ingested. True when this call closed it.

    ``wait=False`` raises ``LockBusy`` while another call holds the job's finalise lock.
    """
    from app.services.locks import exclusive

    async with exclusive(f"batch-finalize:{job_id}", wait=wait, ttl_seconds=900):
        if await object_store.object_exists(finalized_key(lease_id, job_id)):
            return False
        found = await object_store.get_object(done_key(lease_id, job_id))
        if not found:
            return False
        done = json.loads(found[0])
        total = int(done.get("parts_total") or 0)
        for part in range(1, total + 1):
            if not await object_store.object_exists(ingested_key(lease_id, job_id, part)):
                return False
        await refresh_job(job_id)
        dispatch = await _dispatch_of(job_id)
        if dispatch.get("kind") == "embed":
            await _finalize_embed(lease_id, job_id, dispatch, total)
        else:
            await _finalize_annotate(job_id, dispatch, list(done.get("failed_media") or []))
        await object_store.put_object(finalized_key(lease_id, job_id), b"{}", "application/json")
        logger.info("batch_job_finalized", lease_id=lease_id, job_id=job_id, parts=total)
        return True


async def _finalize_annotate(job_id: str, dispatch: dict, failed_media: list[str]) -> None:
    """Notifications per deployment, then the clustering for the new crops as its own batch job."""
    from app.jobs.dispatch import enqueue_job
    from app.services.notifications_service import emit_detection_notifications

    deployments, user_id, _force = _annotate_args(dispatch)
    for deployment_id in deployments:
        try:
            await emit_detection_notifications(deployment_id)
        except Exception as exc:  # noqa: BLE001 - as auto_annotate: never fails the analysis
            logger.warning("batch_notifications_failed", deployment_id=deployment_id, error=str(exc))
    follow = ""
    if queues_grouping(dispatch) and deployments:
        # DINOv3 embeds the hero crops ingest just stored, which the annotate lease could not know.
        # Queued before the job is marked complete: the cluster asks for work until this job has
        # left `processing` (batch_lease.lease_answer, #572).
        embed_job = await create_job(
            user_id=user_id, kind="embedding", label=f"Clustering, {len(deployments)} deployment(s)", deployment_ids=deployments
        )
        await enqueue_job("embed_deployments_job", embed_job, deployments)
        follow = f"; clustering follows in job {embed_job[:8]}"
    unread = f", {len(failed_media)} photo(s) could not be read" if failed_media else ""
    await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"AI analysis complete{unread}{follow}")


async def _finalize_embed(lease_id: str, job_id: str, dispatch: dict, total: int) -> None:
    """Run the embed job's own definition with every vector the cluster computed for it."""
    from app.jobs import definitions

    merged: Optional[inference_cache.ResultsPart] = None
    for part in range(1, total + 1):
        loaded = await _load_part(lease_id, job_id, part)
        merged = loaded if merged is None else merged.merged_with(loaded)
    if merged is None:
        merged = inference_cache.ResultsPart(header={"lease_id": lease_id, "job_id": job_id, "kind": "embed"}, records=[])
    func = getattr(definitions, str(dispatch.get("name")))
    with inference_cache.use(merged):
        await func(job_id, *(dispatch.get("args") or []), **(dispatch.get("kwargs") or {}))
