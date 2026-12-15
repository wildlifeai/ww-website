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
``.attempt`` marker holds its latest try: queued (by the tick, or by the ingest that let its
deployment go), started by the ingest, parked while its deployment is held, or stopped by an error.
:func:`released_lease_decision`, which the reaper asks about every job whose lease the cluster
released, queues a part again only once its try is over for certain (:func:`_try_of`), and
fails the job after ``BATCH_MAX_ATTEMPTS`` tries; a part whose event waits for a free ``cpu``
instance is left alone. A per-part lock keeps a second ingest of the same part from running
beside the first.

An ingest never waits for its deployment's run lock (``run_pipeline``), because a wait inside the
invocation counts against the ``cpu`` function's Timeout: parts of one deployment ingest one at a
time, so a part behind five others was cut off (#531). One that finds the deployment held parks
the part, its try handed back, and returns. The ingest that lets the deployment go sends the first
part parked on it, through the same invoke the tick uses (:func:`_run_or_park`). The tick sends a
parked part whose signal is lost once no run holds the deployment and none sent for it waits
(:func:`_send_lost_signals`).

Each ingest runs under the invocation's deadline (``services/deadline.py``), and the Gemini
presence step stops sending calls ``GEMINI_PRESENCE_RESERVE_SECONDS`` before it, so a part
whose Gemini calls are slow is still ingested. A part that left photos unasked records the
part's photos of each such deployment in a ``.unasked`` marker, and the job's finalise queues one
``gemini_followup_job`` a deployment to ask them (``jobs/gemini_followup.py``, #721).

Nor does anything wait for the job's finalise lock (:func:`finalize_if_complete`, #684): its
lease lasts as long as the Timeout, so on 5 Dec 2026 one left behind held five ingests, each with
its part written, until they were cut off. A call that finds it held records ``_finalize_wanted``,
looks once more and returns; the holder reads the record once it lets go and checks again.

Once every part is in, the tick finalises an annotate job the ingests and ``finalize_batch_job``
left unfinalised (one stopped, never ran, or found the lock held by a call that is gone):
idempotent under the finalise lock and the ``_finalized`` marker, and seconds long. An embed
job's finalise runs its clustering, which the tick does not, so it keeps the reaper's 60-minute rule.

A stopped try can leave rows behind (Gemini verdicts are written as they answer), which the
pipeline's skip of annotated photos would read as done. So every try after the first runs the
part's photos with ``run_pipeline(resume=True)``: only a person's verdict keeps a photo out,
and each step skips or replaces its own rows on a photo, so the photos the stopped try began
are finished and no row is written twice.

The cluster's GPU time for a part (its header's ``gpu_seconds``) goes on ``annotation_runs``,
each deployment's share by its photos in the part (#585, ``domain/gpu_usage.py``): an annotate
part's on the row ``run_pipeline`` records, under an id derived from the part, so a later try
records it once; an embed job's on a row per deployment once the job is finalised.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import structlog

from app.domain import gpu_usage
from app.domain.batch_lease import (
    attempt_key,
    done_key,
    finalize_wanted_key,
    finalized_key,
    ingested_key,
    part_key,
    queues_grouping,
    results_prefix,
)
from app.jobs.store import create_job, job_heartbeat, refresh_job, update_job
from app.schemas.job import JobStatus
from app.services import inference_cache, object_store
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

# The per-part lock is renewed every third of this and freed this long after its holder dies.
_PART_LOCK_SECONDS = 300
INGEST_FAILED_MESSAGE = "❌ Failed: the GPU results could not be written."
# A part's .attempt or .ingested marker, as listed under the job's folder.
_PART_MARKER = re.compile(r"/part-(\d+)\.(attempt|ingested)$")
_UNASKED_SUFFIX = ".unasked"


def unasked_key(lease_id: str, job_id: str, part: int) -> str:
    """The part's photos of each deployment whose Gemini presence step left some unasked (#721)."""
    return f"{results_prefix(lease_id, job_id)}part-{int(part):04d}{_UNASKED_SUFFIX}"


class IngestError(Exception):
    """A part is missing or does not belong to its lease and job."""


class Parked(Exception):
    """Another run holds a deployment of the part: the part is parked until it is sent again."""

    def __init__(self, deployment_id: str):
        super().__init__(f"deployment {deployment_id} is held by another run")
        self.deployment_id = deployment_id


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
    """Write one part's rows. Returns ``ingested``, ``skipped`` when it was done already, ``busy``
    while another ingest of the same part runs, or ``parked`` while another run holds one of its
    deployments (:func:`_run_or_park`)."""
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
    except Parked as parked:
        logger.info("batch_part_ingest_parked", lease_id=lease_id, job_id=job_id, part=part, deployment_id=parked.deployment_id)
        return "parked"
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
    unasked: dict[str, list[str]] = {}
    if results.header.get("kind") == "annotate":
        unasked = await _ingest_annotate(lease_id, job_id, part, attempt, dispatch, results)
    if unasked:
        body = json.dumps({"deployments": unasked}).encode("utf-8")
        await object_store.put_object(unasked_key(lease_id, job_id, part), body, "application/json")
    elif attempt > 1:  # an earlier try may have left one
        await object_store.delete_object(unasked_key(lease_id, job_id, part))
    marker = {"at": datetime.now(timezone.utc).isoformat(), "photos": len(results.media_ids), "misses": results.misses}
    await object_store.put_object(ingested_key(lease_id, job_id, part), json.dumps(marker).encode("utf-8"), "application/json")
    if any(results.misses.values()):
        logger.warning("batch_precomputed_misses", lease_id=lease_id, job_id=job_id, part=part, **results.misses)
    logger.info("batch_part_ingested", lease_id=lease_id, job_id=job_id, part=part, photos=len(results.media_ids), attempt=attempt)


async def _ingest_annotate(
    lease_id: str, job_id: str, part: int, attempt: int, dispatch: dict, results: inference_cache.ResultsPart
) -> dict[str, list[str]]:
    """``run_pipeline`` on the part's photos, per deployment (:func:`_run_or_park`); a try after the
    first finishes the photos a stopped one began (``resume``).

    Returns the part's photos of each deployment whose Gemini presence step left some unasked.
    """
    from app.domain.edge_reflection import reflect_edge_deployment
    from app.jobs.pipeline_run import AnnotateRun

    _deployments, user_id, force = _annotate_args(dispatch)
    # The steps and settings the lease ran the models for (batch_lease._annotate_work).
    run = AnnotateRun.of_dispatch(dispatch)
    unasked: dict[str, list[str]] = {}
    if not run.steps:
        return unasked
    # Only an earlier try can have written some of the part's rows.
    resume = attempt > 1
    groups = results.by_deployment()
    gpu = gpu_usage.split_by_photos(gpu_usage.gpu_seconds_of(results.header), {d: len(ids) for d, ids in groups.items()})
    with inference_cache.use(results):
        async with job_heartbeat(job_id):
            for n, (deployment_id, media_ids) in enumerate(groups.items()):
                # As auto_annotate_deployments: the camera's own scores first, best-effort.
                await reflect_edge_deployment(deployment_id)
                pipeline = {
                    "deployment_id": deployment_id,
                    "user_id": user_id,
                    "force": force,
                    "media_ids": media_ids,
                    "resume": resume,
                    "gpu_seconds": gpu[deployment_id],
                    "annotation_run_id": gpu_usage.run_id(lease_id, job_id, str(part), deployment_id),
                }
                result = await _run_or_park(lease_id, job_id, part, attempt, {**pipeline, **run.run_kwargs()})
                if _gemini_unasked(result):
                    unasked[deployment_id] = list(media_ids)
                await update_job(job_id, message=f"Writing results, deployment {n + 1} of {len(groups)}")
    return unasked


def _gemini_unasked(result: Any) -> int:
    """Photos the run's Gemini presence step left unasked at the deadline; 0 without that step."""
    from app.schemas.pipeline import PipelineStepType

    for step in getattr(result, "steps", None) or []:
        if step.step == PipelineStepType.GEMINI_PRESENCE:
            return int(step.counts.get("photos_unasked", 0))
    return 0


async def _run_or_park(lease_id: str, job_id: str, part: int, attempt: int, pipeline: dict[str, Any]) -> Any:
    """``run_pipeline(**pipeline)`` on one deployment of the part, never waiting for its lock; its result.

    While another run holds the deployment, the part is parked (:func:`_park`) and :class:`Parked`
    raised. The part is recorded as parked before its second look at the lock, so a holder that
    lets go after that look finds the record and sends the part, and one that let go before it
    left the lock free for this look. Once this run has held the lock and let it go, with its rows
    written or on an error, the first part parked on the deployment is sent (:func:`_send_next`).
    """
    from app.domain.pipeline import PipelineBusyError, run_pipeline

    deployment_id = str(pipeline["deployment_id"])
    held = parked = False

    async def on_start() -> None:
        nonlocal held
        held = True
        if parked:  # the holder let go between the two looks: this try runs after all
            await _start_try(lease_id, job_id, part)

    try:
        try:
            result = await run_pipeline(**pipeline, wait=False, on_start=on_start)
        except PipelineBusyError:
            await _park(lease_id, job_id, part, attempt, deployment_id)
            parked = True
            result = await run_pipeline(**pipeline, wait=False, on_start=on_start)
    except PipelineBusyError:
        raise Parked(deployment_id) from None
    except Exception:
        if held:
            await _send_next(lease_id, job_id, deployment_id)
        raise
    if held:
        await _send_next(lease_id, job_id, deployment_id)
    return result


async def _park(lease_id: str, job_id: str, part: int, attempt: int, deployment_id: str) -> None:
    """Record the part as waiting for ``deployment_id``, with this try handed back: waiting spends no try."""
    body = {"attempt": attempt - 1, "parked_at": _now().isoformat(), "deployment": deployment_id}
    await _write_json(attempt_key(lease_id, job_id, part), body)


async def _open_markers(lease_id: str, job_id: str) -> dict[int, dict]:
    """The ``.attempt`` marker of each part of the job that has one and no ``.ingested``, by part."""
    tried: set[int] = set()
    ingested: set[int] = set()
    for key in await object_store.list_keys(results_prefix(lease_id, job_id)):
        found = _PART_MARKER.search(key)
        if found:
            (tried if found.group(2) == "attempt" else ingested).add(int(found.group(1)))
    parts = sorted(tried - ingested)
    markers = await asyncio.gather(*(_read_json(attempt_key(lease_id, job_id, p)) for p in parts))
    return {p: m for p, m in zip(parts, markers) if m}


def _next_parked(markers: dict[int, dict], deployment_id: str, now: datetime) -> Optional[tuple[int, int]]:
    """``(part, tries so far)`` of the first part parked on ``deployment_id`` with a try left.

    None while a part sent for the deployment waits for an instance: it runs once it starts, or
    parks behind the run that holds the deployment then, which sends the next part when it ends.
    """
    from app.config import settings

    parked: list[tuple[int, int]] = []
    for part in sorted(markers):
        if markers[part].get("deployment") != deployment_id:
            continue
        attempt, state, over_at = _try_of(markers[part], None)
        if state == "waiting" and over_at is not None and now < over_at:
            return None
        if state == "parked" and attempt < settings.BATCH_MAX_ATTEMPTS:
            parked.append((part, attempt))
    return parked[0] if parked else None


async def _send_next(lease_id: str, job_id: str, deployment_id: str) -> None:
    """This ingest let ``deployment_id`` go: send the first part of the job parked on it.

    Best-effort: the tick sends a parked part whose signal is lost (:func:`_send_lost_signals`).
    """
    try:
        markers = await _open_markers(lease_id, job_id)
        now = _now()
        found = _next_parked(markers, deployment_id, now)
        if found is not None:
            part, attempt = found
            await _queue_again(lease_id, job_id, part, attempt, markers[part], now, deployment_id=deployment_id, signal=True)
    except Exception as exc:  # noqa: BLE001 - the tick sends a part whose signal is lost
        logger.warning("batch_part_signal_failed", lease_id=lease_id, job_id=job_id, deployment_id=deployment_id, error=str(exc))


def _try_of(marker: Optional[dict], sent_by: Optional[datetime]) -> tuple[int, str, Optional[datetime]]:
    """``(tries so far, state, over at)`` of a part not yet ingested.

    ``state``: ``started`` (an ingest runs or ran), ``waiting`` (an event waits for a free
    ``cpu`` instance), ``parked`` (its deployment was held by another run, and it waits to be
    sent: :func:`_next_parked`) or ``stopped`` (the try recorded an error). ``over at`` is when
    the try is over for certain, None when it is over now: a started one :func:`ingest_over_after`
    its start, a waiting one :func:`event_over_after` its event was sent. A parked part has no
    try under way, so it is None. With no marker no try has started, and the cluster's event was
    sent by ``sent_by``.
    """
    if not marker:
        return 0, "waiting", None if sent_by is None else sent_by + event_over_after()
    attempt = int(marker.get("attempt") or 0)
    if marker.get("stopped_at"):
        return attempt, "stopped", None
    if marker.get("parked_at"):
        return attempt, "parked", None
    if marker.get("queued"):
        queued_at = _when(marker.get("queued_at"))
        return attempt, "waiting", None if queued_at is None else queued_at + event_over_after()
    started_at = _when(marker.get("started_at"))
    return attempt, "started", None if started_at is None else started_at + ingest_over_after()


async def _queue_again(
    lease_id: str,
    job_id: str,
    part: int,
    attempt: int,
    marker: Optional[dict],
    now: datetime,
    deployment_id: Optional[str] = None,
    signal: bool = False,
) -> None:
    """Send the part's next try, counted in its marker first; the marker is put back if the send fails.

    ``deployment_id``, for a parked part, stays in the marker: a part is on its way to that
    deployment (:func:`_next_parked`). ``signal``: sent by the ingest that let it go, not the tick.
    """
    from app.jobs.dispatch import enqueue_job

    key = attempt_key(lease_id, job_id, part)
    body: dict[str, Any] = {"attempt": attempt + 1, "queued": True, "queued_at": now.isoformat()}
    if deployment_id:
        body["deployment"] = deployment_id
    await _write_json(key, body)
    try:
        await enqueue_job("ingest_results_part_job", lease_id, job_id, part)
    except Exception as exc:  # noqa: BLE001 - the next tick tries again; a queued marker with no event would wait for its age
        await (_write_json(key, marker) if marker else object_store.delete_object(key))
        logger.warning("batch_part_ingest_requeue_failed", lease_id=lease_id, job_id=job_id, part=part, error=str(exc))
        return
    if signal:
        logger.info("batch_part_ingest_signalled", lease_id=lease_id, job_id=job_id, part=part, attempt=attempt + 1, deployment_id=deployment_id)
    else:
        logger.warning("batch_part_ingest_requeued", lease_id=lease_id, job_id=job_id, part=part, attempt=attempt + 1, deployment_id=deployment_id)


async def released_lease_decision(
    lease_id: str, job_id: str, last_update: Optional[str] = None, now: Optional[datetime] = None
) -> tuple[Optional[str], str]:
    """What the reaper does with a batch job whose lease the cluster released, once its stopped parts are queued again.

    The cluster's ``finish`` releases the lease before its last parts are ingested, so the
    job's state is in the markers (:func:`_try_of`). Each part without ``.ingested`` whose try
    is over is queued again while it has had fewer than ``BATCH_MAX_ATTEMPTS`` tries, the new
    try counted in its ``.attempt`` marker; a part whose ingest runs or whose event waits is
    left alone. A parked part waits, whatever its age, and is sent here only when its signal is
    lost (:func:`_send_lost_signals`). Returns ``keep`` while any part runs or waits; ``fail``
    once a part is out of tries and none runs or waits (an ingest writes the job's row and would
    undo the failure).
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
    markers: dict[int, dict] = {}
    for part in range(1, int(done.get("parts_total") or 0) + 1):
        if await object_store.object_exists(ingested_key(lease_id, job_id, part)):
            continue
        marker = await _read_json(attempt_key(lease_id, job_id, part))
        attempt, state, over_at = _try_of(marker, sent_by)
        if marker:
            markers[part] = marker
        if state == "parked":
            (waiting if attempt < settings.BATCH_MAX_ATTEMPTS else out_of_tries).append(part)
        elif over_at is not None and now < over_at:
            (running if state == "started" else waiting).append(part)
        elif attempt >= settings.BATCH_MAX_ATTEMPTS:
            out_of_tries.append(part)
        else:
            await _queue_again(lease_id, job_id, part, attempt, marker, now, deployment_id=(marker or {}).get("deployment"))
            waiting.append(part)
    await _send_lost_signals(lease_id, job_id, markers, now)
    if running or waiting:
        logger.info("batch_ingest_pending", lease_id=lease_id, job_id=job_id, running=len(running), waiting=len(waiting))
        return "keep", ""
    if out_of_tries:
        listed = ", ".join(str(p) for p in out_of_tries)
        return "fail", f"Results part {listed} of the GPU batch could not be written in {settings.BATCH_MAX_ATTEMPTS} tries."
    return await _finalize_stopped(lease_id, job_id)


async def _send_lost_signals(lease_id: str, job_id: str, markers: dict[int, dict], now: datetime) -> None:
    """Send the first part parked on each deployment whose signal is lost, as its holder would have.

    Lost once no run holds the deployment's lock and no part sent for it waits for an instance:
    the holder was stopped by the ``cpu`` function's Timeout, could not send, or was not an ingest
    of this job (a person's run, another job's ingest). One part only: it sends the next when it ends.
    """
    deployments = {str(m["deployment"]) for m in markers.values() if m.get("parked_at") and m.get("deployment")}
    for deployment_id in sorted(deployments):
        found = _next_parked(markers, deployment_id, now)
        if found is None or await _deployment_held(deployment_id):
            continue
        part, attempt = found
        await _queue_again(lease_id, job_id, part, attempt, markers[part], now, deployment_id=deployment_id)


async def _deployment_held(deployment_id: str) -> bool:
    """A run holds the deployment's lock now; True also when the lock cannot be read, for the next tick to look again."""
    from app.domain.pipeline import deployment_lock_name
    from app.services.locks import is_held

    try:
        return await is_held(deployment_lock_name(deployment_id))
    except Exception as exc:  # noqa: BLE001 - one unreadable lock must not stop the reaper
        logger.warning("batch_deployment_lock_unreadable", deployment_id=deployment_id, error=str(exc))
        return True


async def _finalize_stopped(lease_id: str, job_id: str) -> tuple[Optional[str], str]:
    """Every part is in and the job is not finalised: finalise an annotate job here.

    Safe whether or not another finalise is still to come: :func:`finalize_if_complete` takes
    the finalise lock and checks ``_finalized`` under it, so a later one does nothing. While the
    lock is held (``keep``) the holder checks again once it lets go, and a lease a gone holder left
    behind is free here once its TTL runs out. ``keep`` too once finalised, so the reaper leaves the
    completed row alone. An embed job's finalise runs its clustering, too long for the tick,
    and an error here leaves the job to the 60-minute rule: None for both.
    """
    if (await _dispatch_of(job_id)).get("kind") == "embed":
        return None, ""
    try:
        if await finalize_if_complete(lease_id, job_id):
            logger.warning("batch_job_finalized_by_tick", lease_id=lease_id, job_id=job_id)
    except Exception as exc:  # noqa: BLE001 - one job's finalise must not stop the reaper
        logger.warning("batch_finalize_retry_failed", lease_id=lease_id, job_id=job_id, error=str(exc))
        return None, ""
    return "keep", ""


async def finalize_if_complete(lease_id: str, job_id: str) -> bool:
    """Close the job if the cluster reported its parts and all are ingested. True when this call closed it.

    Never waits for the job's finalise lock (#684): its lease lasts as long as the ``cpu``
    function's Timeout, so a wait for one a gone holder left behind ran until the Timeout. While
    another call holds the lock, this one records ``_finalize_wanted`` and looks once more: a holder
    that lets go after the record reads it and checks again, and one that let go before it left the
    lock free for this look. A call that takes the record and then finds the lock held records it
    again, so a check is never owed with no record. A holder that is gone never reads it: the tick
    finalises the job once the lease is free (:func:`_finalize_stopped`).
    """
    from app.services.locks import LockBusy

    recorded = False
    while True:
        try:
            closed = await _finalize_under_lock(lease_id, job_id)
        except LockBusy:
            if recorded:
                logger.info("batch_finalize_left_to_holder", lease_id=lease_id, job_id=job_id)
                return False
            await object_store.put_object(finalize_wanted_key(lease_id, job_id), b"{}", "application/json")
            recorded = True
            continue
        if closed or not await _take_finalize_wanted(lease_id, job_id):
            return closed
        recorded = False  # a call found the lock held while this one checked: check again for it


async def _take_finalize_wanted(lease_id: str, job_id: str) -> bool:
    """Remove the ``_finalize_wanted`` record; True when there was one."""
    key = finalize_wanted_key(lease_id, job_id)
    if not await object_store.object_exists(key):
        return False
    await object_store.delete_object(key)
    return True


async def _finalize_under_lock(lease_id: str, job_id: str) -> bool:
    """One check under the finalise lock, closing the job if it is complete; ``LockBusy`` while it is held."""
    from app.services.locks import exclusive

    async with exclusive(f"batch-finalize:{job_id}", wait=False, ttl_seconds=900):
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
            await _finalize_annotate(job_id, dispatch, list(done.get("failed_media") or []), lease_id=lease_id)
        await object_store.put_object(finalized_key(lease_id, job_id), b"{}", "application/json")
        logger.info("batch_job_finalized", lease_id=lease_id, job_id=job_id, parts=total)
        return True


async def _finalize_annotate(job_id: str, dispatch: dict, failed_media: list[str], lease_id: Optional[str] = None) -> None:
    """Notifications per deployment, the clustering for the new crops as its own batch job, and a
    Gemini follow-up for each deployment whose photos a part left unasked (:func:`_queue_gemini_followups`)."""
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
    if lease_id is not None:
        follow += await _queue_gemini_followups(lease_id, job_id, dispatch, user_id)
    unread = f", {len(failed_media)} photo(s) could not be read" if failed_media else ""
    await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"AI analysis complete{unread}{follow}")


async def _queue_gemini_followups(lease_id: str, job_id: str, dispatch: dict, user_id: Optional[str]) -> str:
    """One ``gemini_followup_job`` a deployment whose photos a part left unasked (#721), with each such
    part's photos of it; the words the job's message adds. Never fails the finalise: the photos keep
    their place in the parts' ``.unasked`` markers and the log says why."""
    from app.domain.gemini_followup import JOB_KIND, write_plan
    from app.jobs.dispatch import enqueue_job

    by_deployment: dict[str, list[list[str]]] = {}
    try:
        keys = sorted(k for k in await object_store.list_keys(results_prefix(lease_id, job_id)) if k.endswith(_UNASKED_SUFFIX))
        for key in keys:
            for deployment_id, media_ids in ((await _read_json(key) or {}).get("deployments") or {}).items():
                by_deployment.setdefault(str(deployment_id), []).append([str(m) for m in media_ids])
        pipeline = (dispatch.get("kwargs") or {}).get("pipeline")
        for deployment_id, parts in by_deployment.items():
            label = f"Gemini follow-up, deployment {deployment_id[:8]}"
            follow_id = await create_job(user_id=user_id, kind=JOB_KIND, label=label, deployment_ids=[deployment_id])
            await write_plan(follow_id, deployment_id, parts, pipeline)
            await enqueue_job("gemini_followup_job", follow_id)
            logger.info("gemini_followup_queued", job_id=job_id, follow_up=follow_id, deployment_id=deployment_id, parts=len(parts))
    except Exception as exc:  # noqa: BLE001 - the analysis is written; only the follow-up is lost
        logger.warning("gemini_followup_queue_failed", lease_id=lease_id, job_id=job_id, error=str(exc))
        return ""
    if not by_deployment:
        return ""
    return f"; Gemini asks again about photos of {len(by_deployment)} deployment(s) it left unasked"


async def _finalize_embed(lease_id: str, job_id: str, dispatch: dict, total: int) -> None:
    """Run the embed job's own definition with every vector the cluster computed for it."""
    from app.jobs import definitions

    merged: Optional[inference_cache.ResultsPart] = None
    gpu_seconds: Optional[float] = None
    for part in range(1, total + 1):
        loaded = await _load_part(lease_id, job_id, part)
        merged = loaded if merged is None else merged.merged_with(loaded)
        measured = gpu_usage.gpu_seconds_of(loaded.header)
        if measured is not None:
            gpu_seconds = (gpu_seconds or 0.0) + measured
    if merged is None:
        merged = inference_cache.ResultsPart(header={"lease_id": lease_id, "job_id": job_id, "kind": "embed"}, records=[])
    func = getattr(definitions, str(dispatch.get("name")))
    with inference_cache.use(merged):
        await func(job_id, *(dispatch.get("args") or []), **(dispatch.get("kwargs") or {}))
    if gpu_seconds is not None:
        await _record_embed_gpu(lease_id, job_id, merged, gpu_seconds)


async def _record_embed_gpu(lease_id: str, job_id: str, merged: inference_cache.ResultsPart, gpu_seconds: float) -> None:
    """An embed job's GPU time on ``annotation_runs``, one row per deployment by its photos (#585).

    The embed job writes no ``annotation_runs`` row of its own, so these cite DINOv3. Each row's
    id is derived from the job and deployment, so a finalise run again records nothing more.
    Best-effort, as ``run_pipeline``'s row: the vectors and clusters are written already.
    """
    groups = merged.by_deployment()
    shares = gpu_usage.split_by_photos(gpu_seconds, {d: len(ids) for d, ids in groups.items()})
    now = _now().isoformat()

    def _write() -> int:
        svc = create_service_client()
        # api_jobs has no owner column: create_job stamps the owner into job_data.
        rows = rows_of(svc.table("api_jobs").select("job_data").eq("id", job_id).execute())
        user_id = (rows[0].get("job_data") or {}).get("user_id") if rows else None
        written = 0
        for deployment_id, share in shares.items():
            row = {
                "id": gpu_usage.run_id(lease_id, job_id, deployment_id),
                "deployment_id": deployment_id,
                "run_type": "ai_inference",
                "model_id": gpu_usage.DINOV3_MODEL_ID,
                "config": {"steps": ["embedding"], "embedding_model": merged.header.get("embedding_model"), "job_id": job_id},
                "observation_count": 0,
                "started_at": now,
                "completed_at": now,
                "created_by": user_id,
                "gpu_seconds": share,
            }
            # A database without the column gets no row: it would only hold the GPU time.
            if gpu_usage.insert_run(svc, row, without_gpu=False) == "inserted":
                written += 1
        return written

    try:
        written = await asyncio.to_thread(_write)
        logger.info(
            "batch_embed_gpu_recorded", lease_id=lease_id, job_id=job_id, deployments=len(shares), rows=written, gpu_seconds=round(gpu_seconds, 3)
        )
    except Exception as exc:  # noqa: BLE001 - the vectors are written; only the usage figure is lost
        logger.warning("batch_embed_gpu_record_failed", lease_id=lease_id, job_id=job_id, error=str(exc))
