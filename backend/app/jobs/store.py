# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job status store: per-process memory, mirrored to Supabase ``api_jobs``.

Every job has a key ``job:{id}`` in memory containing its current status,
progress, summary, and configuration.

Events are stored in a **separate** list ``job:{id}:events`` to avoid
bloating the main job key (important for large batches with many events).
Each event carries a monotonic ``seq`` number so the frontend can safely
consume events even when the list is trimmed.
"""

import asyncio
import contextlib
import json
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, TypeVar

import structlog
from postgrest import CountMethod, ReturnMethod
from pydantic import ValidationError

from app.schemas.job import (
    EventType,
    JobInfo,
    JobStatus,
    ProgressEvent,
    ProgressPhase,
)
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

logger = structlog.get_logger()

# In-memory stores (Primary fast path)
_memory_store: Dict[str, str] = {}
_memory_events: Dict[str, List[str]] = {}

# Per-job locks to serialise summary updates
_summary_locks: Dict[str, asyncio.Lock] = {}

# Strong references to in-flight detached Supabase syncs, keyed by job_id. asyncio
# holds only a WEAK reference to a bare create_task(), so a fire-and-forget sync
# could be garbage-collected before it ran, which once left completed jobs stuck at
# 'processing' (and the GPU awake). Keep a reference
# until the task finishes. Keying by job_id lets a terminal write drain only ITS
# own syncs (flush_pending_syncs(job_id)) so a slow sync on another job can't block
# it; the Lambda middleware and the cpu-function dispatch drain all (flush_pending_syncs()).
_pending_sync_tasks: dict[str, set[asyncio.Task]] = {}

# The write throttle (SYNC_MIN_INTERVAL_SECONDS): when each job was last written (monotonic
# seconds), the jobs whose scheduled write has not yet read the job, and the event that ends its wait.
_last_sync_at: dict[str, float] = {}
_sync_waiting: set[str] = set()
_sync_wake: dict[str, asyncio.Event] = {}

# Statuses after which no further work happens: their sync must be durable, and their rows are
# deleted FINISHED_JOB_RETENTION_DAYS after their last update.
_TERMINAL_STATUSES = (JobStatus.COMPLETED.value, JobStatus.COMPLETED_WITH_ERRORS.value, JobStatus.FAILED.value)

# The reaper deletes a finished job's api_jobs row once its updated_at is this many days old
# (#486), so the database needs no pg_cron job for it (ww-backend#364). The contract is
# ww-backend's documentation/resources/DATABASE_REFERENCE.md (Other tables, api_jobs).
FINISHED_JOB_RETENTION_DAYS = 90
# A finished upload job is kept this long instead. An upload makes one job for every batch of
# photos, each with its event history, so they are most of the table after a large upload, and
# nothing reads one once its upload is over: the photos are in media.
FINISHED_UPLOAD_RETENTION_DAYS = 7
# The UTC hour in which the reaper deletes finished jobs, once a day: 1 or 2 am in New Zealand,
# before the nightly jobs (13 and 14) and ww-backend's backup (14:30). Every tick used to send the
# delete, which timed out 354 times in a day when production's disk IO budget ran out (Dec 2026).
FINISHED_JOB_CLEANUP_HOUR_UTC = 12
# The UTC day this process last ran the delete on. A new Lambda environment starts without it,
# so the delete can run a few times in its hour, never all day.
_cleanup_day: Optional[str] = None

# How often job_heartbeat() refreshes api_jobs.updated_at during a long pipeline step.
# Must stay well under the stale-job reaper's 60-min window.
_HEARTBEAT_INTERVAL_SECONDS = 60

MAX_EVENTS_RETURNED = 50

# A running job's api_jobs row is written at most this often. Each write is the whole row with
# its event log, and a job emits many events, so one write per event used up the production
# database's disk IO budget during a large upload (Dec 2026). A write waiting out the
# interval carries every change made meanwhile, since it reads the job at write time. A terminal
# status and flush_pending_syncs() write at once.
SYNC_MIN_INTERVAL_SECONDS = 5.0

# Events kept in api_jobs.job_data: the newest, as many as get_job returns and some to spare.
# Each event carries its seq, so a reader that follows by seq loses nothing it was shown.
EVENTS_KEPT_IN_DB = 2 * MAX_EVENTS_RETURNED

T = TypeVar("T")


def _once_more_if_dropped(call: Callable[[], T], job_id: str, what: str) -> T:
    """``call()``, and once more on a fresh service client when the connection had dropped.

    The server closes the shared client's connection while a Lambda environment sits frozen
    between invocations, so the first request after a pause fails (#459). ``call`` builds its
    request afresh, so a retried write carries the job as it is then.
    """
    try:
        return call()
    except Exception as exc:
        if not is_dropped_connection(exc):
            raise
        logger.info("supabase_sync_retry", what=what, job_id=job_id, error=str(exc))
        reset_service_client()
    return call()


def _read_job_data(job_id: str, what: str) -> Optional[dict]:
    """The job's ``job_data`` as Supabase holds it, or None when it has no row."""

    def _read() -> list:
        return rows_of(create_service_client().table("api_jobs").select("job_data").eq("id", job_id).execute())

    rows = _once_more_if_dropped(_read, job_id, what)
    return (rows[0]["job_data"] or {}) if rows else None


def _hydrate_from_supabase(job_id: str) -> Optional[str]:
    """Load a job from Supabase into this process's memory store; returns the raw JSON.

    The memory store is **per-process**: jobs are created on the API process, but a job can
    run in another one (the ``cpu`` function). Without hydration, that process's
    ``update_job``/``emit_event`` calls found nothing in memory and silently
    no-opped, so jobs stayed 'queued' in ``api_jobs`` forever and the frontend's
    "Processing" banner never cleared. Mirrors the lazy load in :func:`get_job`.
    """
    try:
        db_data = _read_job_data(job_id, "hydrate")
        if db_data is not None:
            events = db_data.pop("events", [])
            _memory_events[f"job:{job_id}:events"] = [json.dumps(e) for e in events]
            raw = json.dumps(db_data)
            _memory_store[f"job:{job_id}"] = raw
            return raw
    except Exception as e:
        # The job now looks missing: update_job skips the update and get_job answers None.
        logger.warning("job_hydrate_failed", job_id=job_id, error=str(e))
    return None


async def _get_raw(job_id: str) -> Optional[str]:
    """Raw job JSON from memory, hydrating from Supabase on a cross-process miss."""
    raw = _memory_store.get(f"job:{job_id}")
    if raw:
        return raw
    return await asyncio.to_thread(_hydrate_from_supabase, job_id)


def _refresh_if_newer(job_id: str, local_updated_at: Optional[str]) -> Optional[str]:
    """Re-hydrate a job from Supabase only if the DB copy is newer than memory.

    The complement of :func:`_hydrate_from_supabase` for polling: a job created on the API
    but *executed on the worker* leaves the API's memory copy frozen at 'queued' — polls
    (``get_job``) must pick up the worker's Supabase writes or the upload dock never sees the
    AI job finish. Jobs running in *this* process always have memory >= DB (memory is written
    first, then synced), so the strict ISO-timestamp comparison never clobbers in-flight state.
    """
    try:
        db_data = _read_job_data(job_id, "refresh")
        if db_data is None:
            return None
        db_updated = db_data.get("updated_at") or ""
        if local_updated_at and db_updated <= local_updated_at:
            return None  # memory is current (or newer — this process owns the job)
        events = db_data.pop("events", [])
        _memory_events[f"job:{job_id}:events"] = [json.dumps(e) for e in events]
        raw = json.dumps(db_data)
        _memory_store[f"job:{job_id}"] = raw
        return raw
    except Exception as e:
        # The caller keeps serving its memory copy, so the job does not look missing.
        logger.debug("job_refresh_failed", job_id=job_id, error=str(e))
        return None


async def _sync_to_supabase(job_id: str, *, flush: bool = False) -> None:
    """Synchronize local memory state to Supabase.

    ``flush=True`` **awaits** the write so it's durable before returning — used for
    terminal status writes: a detached task can be dropped when the coroutine
    returns and the event loop settles (what once stranded jobs at
    'processing'). Otherwise the write is detached for speed, but tracked in
    ``_pending_sync_tasks`` so it isn't garbage-collected mid-flight.

    A write that meets a dropped connection is retried once on a fresh service client, as the
    reads in :func:`_hydrate_from_supabase` and :func:`_refresh_if_newer` are.
    """
    key = f"job:{job_id}"
    if key not in _memory_store:
        return

    def _write() -> None:
        # Snapshot the LATEST memory state at *write* time, not when this sync was
        # scheduled. A detached sync queued mid-run (status 'processing') would
        # otherwise carry that stale snapshot and, if it lands after the awaited
        # terminal write, clobber 'completed' back to 'processing', what once
        # stranded jobs and kept the GPU billing. Reading here means every sync
        # (however late) writes the current state.
        raw = _memory_store.get(key)
        if not raw:
            return
        data_json = json.loads(raw)
        # Snapshot the events list before iterating: emit_event may append to the
        # live list from the event-loop thread while this runs in the thread pool.
        # ``list(...)`` is a single GIL-held copy (atomic); the Python-level
        # comprehension then iterates our private copy.
        events_raw = list(_memory_events.get(f"{key}:events", []))
        data_json["events"] = [json.loads(e) for e in events_raw[-EVENTS_KEPT_IN_DB:]]
        client = create_service_client()
        status_val = data_json.get("status", "queued")
        client.table("api_jobs").upsert({"id": job_id, "status": status_val, "job_data": data_json}).execute()

    def _run_sync():
        try:
            _once_more_if_dropped(_write, job_id, "write")
        except Exception as e:
            # An awaited write is a final status or a dispatch record. Lost, it leaves a finished
            # job looking unfinished until the reaper fails it an hour later, so it is a warning.
            log = logger.warning if flush else logger.debug
            log("supabase_sync_skipped", job_id=job_id, error=str(e))

    if flush:
        _last_sync_at[job_id] = asyncio.get_running_loop().time()
        await asyncio.to_thread(_run_sync)
        return

    if job_id in _sync_waiting:
        # A write is already waiting and has not read the job yet: it will carry this change.
        return

    async def _throttled() -> None:
        loop = asyncio.get_running_loop()
        wait = _last_sync_at.get(job_id, -math.inf) + SYNC_MIN_INTERVAL_SECONDS - loop.time()
        if wait > 0 and not wake.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wake.wait(), wait)
        # From here a new change needs a write of its own: this one may already have read the job.
        _sync_waiting.discard(job_id)
        if _sync_wake.get(job_id) is wake:
            del _sync_wake[job_id]
        _last_sync_at[job_id] = loop.time()
        await asyncio.to_thread(_run_sync)

    _sync_waiting.add(job_id)
    wake = _sync_wake[job_id] = asyncio.Event()
    task = asyncio.create_task(_throttled())
    _pending_sync_tasks.setdefault(job_id, set()).add(task)

    def _discard(t: asyncio.Task) -> None:
        tasks = _pending_sync_tasks.get(job_id)
        if tasks is not None:
            tasks.discard(t)
            if not tasks:
                _pending_sync_tasks.pop(job_id, None)

    task.add_done_callback(_discard)


async def flush_pending_syncs(job_id: Optional[str] = None) -> None:
    """Await in-flight detached Supabase syncs.

    With ``job_id``, drains only that job's syncs — used before a terminal write so
    a slow/hung sync on a DIFFERENT job can't block it. Without it, drains every
    job's syncs: the Lambda middleware's net, so a job's last writes reach ``api_jobs`` before
    the environment freezes, and the dispatch to the ``cpu`` function's, so the job's row is
    there when the function starts.
    """
    # A write waiting out SYNC_MIN_INTERVAL_SECONDS goes now.
    for waiting, wake in list(_sync_wake.items()):
        if job_id is None or waiting == job_id:
            wake.set()
    if job_id is not None:
        pending = [t for t in _pending_sync_tasks.get(job_id, set()) if not t.done()]
    else:
        pending = [t for tasks in _pending_sync_tasks.values() for t in tasks if not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def reap_stale_jobs(max_age_minutes: int = 60) -> int:
    """Fail queued/processing jobs whose last update is older than ``max_age_minutes``.

    Replaces the old ``recover_stuck_jobs`` (which failed EVERY 'processing' job at API
    startup — wrong now that AI jobs legitimately run on the separate worker process across
    API restarts). A job orphaned by a lost enqueue, a worker crash, or a pre-hydration-fix
    silent no-op otherwise sits 'queued'/'processing' in ``api_jobs`` forever — keeping the
    Annotations "Processing" banner up for days. Runs periodically from the API lifespan.

    The threshold is deliberately generous: active jobs refresh ``updated_at`` on every
    progress/status write (at minimum once per deployment for AI jobs), so anything silent
    for an hour is genuinely dead. Returns the number of jobs reaped.

    Then, once a day (:func:`cleanup_due`), it deletes the finished jobs past their retention
    (:func:`delete_finished_jobs`), whether or not the first step worked.

    A batch job whose lease the cluster released is asked about first by
    ``jobs/ingest.released_lease_decision``, which queues again each results part whose ingest
    stopped (#531): the job is kept while a part's ingest runs, waits or has tries left, and
    failed with its own message once a part is out of them. With every part in, it finalises an
    annotate job no finalise closed.

    A job that queued its own next call, and recorded it (``update_job(next_call_queued=True)``),
    is kept while that event may still wait for a ``cpu`` instance: :func:`next_call_reap_decision`
    (#730).
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
    stalled_message = "❌ Failed: the job stalled and was cleaned up automatically."

    def _rows() -> list[dict]:
        resp = (
            create_service_client()
            .table("api_jobs")
            .select("id, status, job_data, updated_at")
            .in_("status", [JobStatus.QUEUED.value, JobStatus.PROCESSING.value])
            .execute()
        )
        return rows_of(resp)

    def _write(job_id: str, jd: dict) -> None:
        create_service_client().table("api_jobs").update({"status": jd["status"], "job_data": jd}).eq("id", job_id).execute()

    async def _decide(row: dict, jd: dict, last: str) -> tuple[Optional[str], str, str]:
        """``(action, reason, message)``; a job waiting for, or leased to, the REANNZ batch has its own clock."""
        action, reason = await asyncio.to_thread(batch_reap_decision, row.get("status") or jd.get("status") or "", jd)
        if action is None:
            action = next_call_reap_decision(jd, last)
        if action is None and jd.get("kind") == "gemini_followup":
            # A call parked on its deployment is kept, and sent once no run holds it; a queued one is
            # kept while its event may still wait for an instance (#721).
            from app.jobs.gemini_followup import reap_decision  # noqa: PLC0415 - the job imports this module

            try:
                return await reap_decision(row["id"], jd, last), "", stalled_message
            except Exception as exc:  # noqa: BLE001 - the 60-minute rule applies
                logger.warning("gemini_followup_check_failed", job_id=row["id"], error=str(exc))
                return None, "", stalled_message
        if action != "ingest":
            return action, reason, stalled_message
        from app.jobs.ingest import INGEST_FAILED_MESSAGE, released_lease_decision  # noqa: PLC0415 - ingest imports this module

        try:
            action, reason = await released_lease_decision(str(jd["lease"]["id"]), row["id"], last_update=last or None)
        except Exception as exc:  # noqa: BLE001 - one unreadable lease must not stop the reaper; the 60-minute rule applies
            logger.warning("batch_ingest_check_failed", job_id=row["id"], error=str(exc))
            action, reason = None, ""
        return action, reason, INGEST_FAILED_MESSAGE

    async def _run() -> int:
        reaped = 0
        for row in await asyncio.to_thread(_rows):
            jd = row.get("job_data") or {}
            last = jd.get("updated_at") or row.get("updated_at") or ""
            action, reason, message = await _decide(row, jd, last)
            if action == "keep":
                continue
            if action == "requeue":
                jd = requeued_job_data(jd, reason)
                await asyncio.to_thread(_write, row["id"], jd)
                _remember(row["id"], jd)
                logger.warning("batch_job_requeued", job_id=row["id"], attempts=jd["dispatch"].get("attempts"))
                continue
            if action != "fail" and (not last or last >= cutoff):
                continue
            jd["status"] = JobStatus.FAILED.value
            jd["error"] = reason if action == "fail" else f"Stalled: no progress for over {max_age_minutes} minutes."
            jd["message"] = message if action == "fail" else stalled_message
            jd["updated_at"] = datetime.now(timezone.utc).isoformat()
            await asyncio.to_thread(_write, row["id"], jd)
            # Keep this process's memory copy consistent so polls don't resurrect it.
            _memory_store[f"job:{row['id']}"] = json.dumps(jd)
            reaped += 1
            logger.warning("stale_job_reaped", job_id=row["id"], last_update=last, kind=jd.get("kind"))
        return reaped

    try:
        reaped = await _run()
    except Exception as e:
        logger.warning("reap_stale_jobs_failed", error=str(e))
        reaped = 0
    global _cleanup_day
    now = datetime.now(timezone.utc)
    if cleanup_due(now, _cleanup_day):
        _cleanup_day = now.date().isoformat()
        await delete_finished_jobs()
    return reaped


def cleanup_due(now: datetime, last_day: Optional[str]) -> bool:
    """Whether the reaper deletes finished jobs on this run: in the cleanup's hour, and not yet
    on this UTC day in this process."""
    return now.hour == FINISHED_JOB_CLEANUP_HOUR_UTC and last_day != now.date().isoformat()


async def delete_finished_jobs(
    older_than_days: int = FINISHED_JOB_RETENTION_DAYS, uploads_older_than_days: int = FINISHED_UPLOAD_RETENTION_DAYS
) -> int:
    """Delete the finished jobs whose ``updated_at`` is over ``older_than_days`` old, and the
    finished upload jobs over ``uploads_older_than_days`` old; returns how many.

    The filters name the finished statuses only (``_TERMINAL_STATUSES``), so a queued or
    processing job, one waiting for or leased to the REANNZ batch, and a lock row
    (``status = 'lock'``, ``services/locks.py``) are kept whatever their age. ``updated_at`` is
    the column, set to now() on insert and by ww-backend's trigger ``trg_api_jobs_updated_at``
    on every update.

    Two DELETEs, with no rows sent back, each read from ww-backend's index on the finished jobs'
    ``updated_at``. The first run deletes every finished job already past its retention, at
    most the whole table; each later run only those that crossed it since. It runs from every
    API replica and from the Lambda tick, in the cleanup's hour (:func:`cleanup_due`): a second
    run finds nothing, and a failed one is retried by the next, or the next day.
    """
    now = datetime.now(timezone.utc)

    def _run(days: int, kind: Optional[str]) -> int:
        query = (
            create_service_client()
            .table("api_jobs")
            .delete(count=CountMethod.exact, returning=ReturnMethod.minimal)
            .in_("status", list(_TERMINAL_STATUSES))
            .lt("updated_at", (now - timedelta(days=days)).isoformat())
        )
        if kind:
            query = query.eq("job_data->>kind", kind)
        return query.execute().count or 0

    deleted = 0
    try:
        deleted += await asyncio.to_thread(_run, uploads_older_than_days, "upload")
        deleted += await asyncio.to_thread(_run, older_than_days, None)
    except Exception as e:
        logger.warning("delete_finished_jobs_failed", error=str(e))
    if deleted:
        logger.info("finished_jobs_deleted", count=deleted, older_than_days=older_than_days, uploads_older_than_days=uploads_older_than_days)
    return deleted


def next_call_reap_decision(jd: dict, last: str, now: Optional[datetime] = None) -> Optional[str]:
    """``keep`` while a job's own next call may still wait for a ``cpu`` instance, else None (the
    60-minute rule).

    ``rewrite_gps_job`` queues its next call at the end of one, and
    the event can wait over an hour for an instance (6,141 s on dev, 1 Dec 2026), while nothing
    writes to the job. The write before the queue records it, ``next_call_queued_at``, at its own
    ``updated_at``. The job is kept while that is still its last write, so the call has not
    started, and less than ``jobs/ingest.event_over_after`` ago, the age the queue keeps an event
    plus the Timeout and the lock's TTL. Once the call writes, or its event is over, the 60-minute
    rule applies; a job with no record (one queued before #730) meets it as before.
    """
    queued_at = jd.get("next_call_queued_at") or ""
    if not queued_at or (last and queued_at < last):
        return None
    from app.jobs.ingest import event_over_after  # noqa: PLC0415 - ingest imports this module

    now = now or datetime.now(timezone.utc)
    return "keep" if queued_at >= (now - event_over_after()).isoformat() else None


def batch_lease_name(lease_id: str) -> str:
    """The ``services.locks`` name of one cluster lease."""
    return f"batch-lease:{lease_id}"


def batch_reap_decision(status: str, jd: dict, now: Optional[datetime] = None) -> tuple[Optional[str], str]:
    """What the reaper does with a row of the REANNZ batch: ``keep``, ``requeue``, ``fail``,
    ``ingest`` or None (the 60-minute rule).

    A queued batch job waits for a window and the cluster's queue, so it is spared for
    ``BATCH_MAX_QUEUE_HOURS``. A leased job lives while its lease row (``services.locks``)
    does: an expired lease is requeued until ``BATCH_MAX_ATTEMPTS``, then failed. A released
    lease means the cluster finished and ingest owns the job: ``ingest``, which the reaper
    hands to ``jobs/ingest.released_lease_decision``.
    """
    from app.config import settings  # noqa: PLC0415

    dispatch = jd.get("dispatch")
    if not dispatch or dispatch.get("backend") != "batch":
        return None, ""
    now = now or datetime.now(timezone.utc)
    if status == JobStatus.QUEUED.value:
        queued_at = dispatch.get("queued_at") or jd.get("created_at") or ""
        limit = (now - timedelta(hours=settings.BATCH_MAX_QUEUE_HOURS)).isoformat()
        if queued_at and queued_at < limit:
            return "fail", f"Waited over {settings.BATCH_MAX_QUEUE_HOURS} hours for the GPU cluster."
        return "keep", ""
    lease = jd.get("lease") or {}
    if status != JobStatus.PROCESSING.value or not lease.get("id"):
        return None, ""
    from app.services.locks import lease_state  # noqa: PLC0415

    state = lease_state(batch_lease_name(lease["id"]))
    if state == "held":
        return "keep", ""
    if state == "released":
        return "ingest", ""
    if int(dispatch.get("attempts") or 0) + 1 < settings.BATCH_MAX_ATTEMPTS:
        return "requeue", "Requeued: the GPU cluster job stopped reporting."
    return "fail", "The GPU cluster job stopped reporting, and so did its retry."


def usual_batch_wait_minutes() -> int:
    """The wait the UI states for the next GPU run: the batch's own wait plus the cron's interval.

    The cluster's cron asks for work every ``BATCH_CRON_INTERVAL_MINUTES``, so a batch that is
    due can wait that long again. Rounded up to whole hours above an hour, else to 15 minutes
    (90 becomes 120): the defaults, 60 + 240, read "usually within 5 hours".
    """
    from app.config import settings  # noqa: PLC0415

    minutes = settings.BATCH_MAX_WAIT_MINUTES + settings.BATCH_CRON_INTERVAL_MINUTES
    step = 60 if minutes > 60 else 15
    return -(-minutes // step) * step


def wait_in_words(minutes: int) -> str:
    """A wait in words, "an hour", "5 hours", "45 minutes", as the website's ``waitInWords`` says it.

    The upload job's final message states the batch wait with it (#432), so the message and the
    upload dock (``frontend/src/lib/batchWait.ts``) say the same wait.
    """
    if minutes == 60:
        return "an hour"
    if minutes > 60 and minutes % 60 == 0:
        return f"{minutes // 60} hours"
    return "a minute" if minutes == 1 else f"{minutes} minutes"


# A scheduled run counts as starting for this long after its time: its Slurm job may still be
# waiting for a GPU, or pulling a new image (about 20 minutes). After that, a job still queued
# waits for the next run.
BATCH_RUN_STARTING_MINUTES = 60


def batch_run_times() -> list[tuple[int, int]]:
    """``BATCH_CRON_UTC_TIMES`` as sorted (hour, minute) pairs; entries that are not HH:MM are left out."""
    from app.config import settings  # noqa: PLC0415

    times = []
    for part in settings.BATCH_CRON_UTC_TIMES.split(","):
        hour, _, minute = part.strip().partition(":")
        if hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60:
            times.append((int(hour), int(minute)))
    return sorted(times)


def next_batch_run_at(queued_at: Optional[datetime] = None, now: Optional[datetime] = None) -> Optional[datetime]:
    """The scheduled cron run that takes a job queued at ``queued_at``, or None with no schedule.

    The cron submits a job once the oldest queued one has waited ``BATCH_MAX_WAIT_MINUTES``, so
    it is the first run at or after that. A run up to ``BATCH_RUN_STARTING_MINUTES`` ago is
    still starting; after that the next one counts.
    """
    from app.config import settings  # noqa: PLC0415

    times = batch_run_times()
    if not times:
        return None
    now = now or datetime.now(timezone.utc)
    queued_at = queued_at or now
    earliest = max(
        queued_at + timedelta(minutes=settings.BATCH_MAX_WAIT_MINUTES),
        now - timedelta(minutes=BATCH_RUN_STARTING_MINUTES),
    )
    midnight = earliest.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for day in range(2):
        for hour, minute in times:
            run = midnight + timedelta(days=day, hours=hour, minutes=minute)
            if run >= earliest:
                return run
    return None


def until_in_words(minutes: float) -> str:
    """Time left until a run in words, as the website's ``untilInWords`` says it: "about 4 hours",
    "about an hour", "about 40 minutes"."""
    if minutes >= 90:
        return f"about {int(minutes / 60 + 0.5)} hours"
    if minutes >= 45:
        return "about an hour"
    return f"about {max(5, math.ceil(minutes / 5) * 5)} minutes"


def batch_wait_phrase(queued_at: Optional[datetime] = None, now: Optional[datetime] = None) -> str:
    """How long until the next GPU run, as the website's ``batchWaitText`` ends: "in about 4 hours",
    "starting now", "usually within 19 hours" without a schedule, or "" with no wait to state."""
    now = now or datetime.now(timezone.utc)
    run = next_batch_run_at(queued_at, now)
    if run is not None:
        minutes = (run - now).total_seconds() / 60
        return f"in {until_in_words(minutes)}" if minutes > 0 else "starting now"
    usual = usual_batch_wait_minutes()
    return f"usually within {wait_in_words(usual)}" if usual > 0 else ""


def _parse_time(value: object) -> Optional[datetime]:
    """An ISO timestamp from ``job_data`` as an aware datetime (UTC when it has no offset), else None."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def on_gpu_batch(jd: dict) -> bool:
    """The job runs through the REANNZ batch: it reports every few minutes, not seconds."""
    return (jd.get("dispatch") or {}).get("backend") == "batch"


def batch_wait_of(status: Optional[str], jd: dict) -> Optional[dict]:
    """``{queued_at, usual_wait_minutes, next_run_at}`` while a job waits in the queue for the REANNZ
    batch, else None.

    The UI says the job waits for the next GPU run (#460), and how long until it (``next_run_at``).
    A leased job is ``processing`` and a job on another backend has no batch dispatch record, so
    both keep their usual wording.
    """
    if status != JobStatus.QUEUED.value or not on_gpu_batch(jd):
        return None
    queued_at = jd["dispatch"].get("queued_at") or jd.get("created_at")
    run = next_batch_run_at(_parse_time(queued_at) if queued_at else None)
    return {
        "queued_at": queued_at,
        "usual_wait_minutes": usual_batch_wait_minutes(),
        "next_run_at": run.isoformat() if run else None,
    }


def requeued_job_data(jd: dict, message: str) -> dict:
    """``jd`` back in the queue for the next lease, with one attempt used."""
    out = {k: v for k, v in jd.items() if k != "lease"}
    dispatch = dict(jd.get("dispatch") or {})
    dispatch["attempts"] = int(dispatch.get("attempts") or 0) + 1
    out["dispatch"] = dispatch
    out["status"] = JobStatus.QUEUED.value
    out["message"] = message
    out["updated_at"] = datetime.now(timezone.utc).isoformat()
    return out


async def set_job_dispatch(job_id: str, spec: dict) -> bool:
    """Record how a job is to run (``job_data.dispatch``) and write it through to Supabase.

    The REANNZ batch reads this record from ``api_jobs``: no broker holds the job. Awaited,
    so the row carries the record before the caller returns.
    """
    raw = await _get_raw(job_id)
    if not raw:
        logger.warning("set_job_dispatch_not_found", job_id=job_id)
        return False
    data = json.loads(raw)
    data["dispatch"] = spec
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    _memory_store[f"job:{job_id}"] = json.dumps(data)
    await flush_pending_syncs(job_id)
    await _sync_to_supabase(job_id, flush=True)
    return True


def _remember(job_id: str, jd: dict) -> None:
    """Keep this process's memory copy equal to a row just written."""
    data = dict(jd)
    events = data.pop("events", None)
    if events is not None:
        _memory_events[f"job:{job_id}:events"] = [json.dumps(e) for e in events]
    _memory_store[f"job:{job_id}"] = json.dumps(data)


async def patch_job_data(job_id: str, patch: dict, *, status: Optional[JobStatus] = None) -> Optional[dict]:
    """Merge ``patch`` into the job's row as Supabase holds it now, never a memory copy.

    For writers in another process from the job's runner (the lease endpoints, ingest), whose
    memory copy may be stale. Returns the new ``job_data``, or None when the row is gone.
    """

    def _run() -> Optional[dict]:
        client = create_service_client()
        rows = rows_of(client.table("api_jobs").select("job_data").eq("id", job_id).execute())
        if not rows:
            return None
        jd = dict(rows[0].get("job_data") or {})
        jd.update(patch)
        if status is not None:
            jd["status"] = status.value
        jd["updated_at"] = datetime.now(timezone.utc).isoformat()
        client.table("api_jobs").update({"status": jd.get("status") or JobStatus.QUEUED.value, "job_data": jd}).eq("id", job_id).execute()
        return jd

    jd = await asyncio.to_thread(_run)
    if jd is not None:
        _remember(job_id, jd)
    return jd


async def refresh_job(job_id: str) -> bool:
    """Reload this process's copy of a job from Supabase, before working on a job another process touched."""
    return await asyncio.to_thread(_hydrate_from_supabase, job_id) is not None


async def create_job(
    user_id: Optional[str] = None,
    kind: Optional[str] = None,
    label: Optional[str] = None,
    deployment_ids: Optional[List[str]] = None,
    organisation_id: Optional[str] = None,
) -> str:
    """Create a new job entry locally and sync to Supabase.

    ``user_id`` is stamped into ``job_data`` so the owner can list their own jobs
    (`api_jobs` has no owner column, see :func:`list_jobs`). ``organisation_id`` does the
    same for a job an organisation's API key started: only that organisation's keys may
    read it (``GET /api/v1/jobs/{id}``). ``kind`` is a coarse
    category ('upload', 'ai_pipeline', 'export', …) and ``label`` a human summary,
    both surfaced in the processing-history view. ``deployment_ids`` records which
    deployments the job touches so the Annotations grid can show a "being processed"
    banner for the deployments in view (see :func:`set_job_deployments` for jobs
    whose deployments are only known mid-run, like uploads).
    """
    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    job_data = {
        "job_id": job_id,
        "status": JobStatus.QUEUED.value,
        "progress": 0.0,
        "created_at": now,
        "updated_at": now,
        "result_url": None,
        "error": None,
        "message": None,
        "current_phase": None,
        "summary": None,
        "user_id": user_id,
        "organisation_id": organisation_id,
        "kind": kind,
        "label": label,
        "deployment_ids": deployment_ids or [],
        "_next_seq": 0,
    }

    _memory_store[f"job:{job_id}"] = json.dumps(job_data)
    await _sync_to_supabase(job_id)
    return job_id


async def set_job_deployments(job_id: str, deployment_ids: List[str]) -> None:
    """Record the deployments a job touches once they're known (best-effort).

    Uploads resolve their deployments mid-run (EXIF / folder binding after the file
    buffer), so they call this from the AI phase rather than at :func:`create_job`.
    """
    raw = await _get_raw(job_id)
    if not raw:
        return
    data = json.loads(raw)
    merged = sorted({*(data.get("deployment_ids") or []), *deployment_ids})
    data["deployment_ids"] = merged
    _memory_store[f"job:{job_id}"] = json.dumps(data)
    await _sync_to_supabase(job_id)


# A page cursor: the created time of the page's last job in UTC to the microsecond, and its id.
# The pattern also keeps the value safe to put in the PostgREST ``or`` filter.
JOB_CURSOR_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def job_cursor(row: dict) -> Optional[str]:
    """The ``before`` that reads the jobs after ``row`` (an ``api_jobs`` row), None without a created time."""
    created = row.get("created_at")
    if not created:
        return None
    at = datetime.fromisoformat(created).astimezone(timezone.utc)
    return f"{at.strftime('%Y-%m-%dT%H:%M:%S.%f')}Z|{row['id']}"


# Kinds a person does not start from a page, left out of every job list unless asked for by
# ``kind``: the iNaturalist sync that runs at each sign-in (``jobs/inat_sync.py``, #455). The
# page that starts one follows it by id, which still answers.
UNLISTED_KINDS = ("inat_sync",)
# PostgREST ``or`` body for the rest: a job with no kind is listed too, which a plain ``neq`` drops.
_LISTED_KINDS = "job_data->>kind.is.null,and(" + ",".join(f"job_data->>kind.neq.{k}" for k in UNLISTED_KINDS) + ")"


async def list_jobs(
    user_id: str,
    limit: int = 50,
    *,
    statuses: Optional[List[str]] = None,
    kind: Optional[str] = None,
    before: Optional[str] = None,
) -> tuple[List[dict], Optional[str]]:
    """Return summaries of a user's jobs (newest first) and the cursor of the next page, from Supabase.

    Scoped by ``job_data->>user_id`` because ``api_jobs`` has no owner column.
    Returns light summaries (no event lists) for the processing-history view;
    callers fetch full events per job via :func:`get_job`. ``statuses`` and ``kind``
    narrow the read; without ``kind`` the :data:`UNLISTED_KINDS` are left out. ``before`` (a
    :func:`job_cursor`, matching ``JOB_CURSOR_PATTERN``) starts after that job, by created
    time with ties broken on id. The cursor is None on the last page.
    """

    def _run() -> tuple[List[dict], Optional[str]]:
        client = create_service_client()
        q = client.table("api_jobs").select("id, status, job_data, created_at, updated_at").eq("job_data->>user_id", user_id)
        if statuses:
            q = q.in_("status", statuses)
        if kind:
            q = q.eq("job_data->>kind", kind)
        else:
            q = q.or_(_LISTED_KINDS)
        if before:
            at, job_id = before.split("|")
            q = q.or_(f"created_at.lt.{at},and(created_at.eq.{at},id.lt.{job_id})")
        # One row past the page says whether there is another.
        rows = rows_of(q.order("created_at", desc=True).order("id", desc=True).limit(limit + 1).execute())
        next_before = job_cursor(rows[limit - 1]) if len(rows) > limit else None
        out: List[dict] = []
        for row in rows[:limit]:
            jd = row.get("job_data") or {}
            out.append(
                {
                    "job_id": row["id"],
                    "status": row.get("status"),
                    "kind": jd.get("kind"),
                    "label": jd.get("label"),
                    "deployment_ids": jd.get("deployment_ids") or [],
                    "progress": jd.get("progress"),
                    "summary": jd.get("summary"),
                    "error": jd.get("error"),
                    "created_at": jd.get("created_at") or row.get("created_at"),
                    "updated_at": jd.get("updated_at") or row.get("updated_at"),
                    "event_count": len(jd.get("events") or []),
                    "batch_wait": batch_wait_of(row.get("status"), jd),
                }
            )
        return out, next_before

    try:
        return await asyncio.to_thread(_run)
    except Exception as e:
        logger.warning("list_jobs_failed", user_id=user_id, error=str(e))
        return [], None


async def find_active_ai_jobs(kind: str = "ai_pipeline") -> List[dict]:
    """Queued and processing jobs of ``kind`` → ``[{job_id, status, deployment_ids}]`` (from Supabase).

    Used to coalesce the upload flow's AI fan-out: a chunked upload (N batches) previously
    enqueued N annotate jobs for the *same* deployment, each paying the model's fixed
    per-run cost. A deployment covered by a **queued** job is skipped: that job reads its
    media only once it holds the deployment (it turns 'processing' at that moment), so it
    will include the images just registered. A deployment covered only by a
    **processing** job gets one follow-up job, which every later chunk then reuses (#284).
    ``POST /api/pipeline/run`` also reads its own kind, ``ai_run`` (``jobs/pipeline_run.py``).
    """

    def _run() -> List[dict]:
        client = create_service_client()
        resp = (
            client.table("api_jobs")
            .select("id, status, job_data")
            .in_("status", [JobStatus.QUEUED.value, JobStatus.PROCESSING.value])
            .eq("job_data->>kind", kind)
            .execute()
        )
        out = []
        for row in rows_of(resp):
            jd = row.get("job_data") or {}
            out.append({"job_id": row["id"], "status": row.get("status") or jd.get("status"), "deployment_ids": jd.get("deployment_ids") or []})
        return out

    try:
        return await asyncio.to_thread(_run)
    except Exception as e:
        logger.warning("find_active_ai_jobs_failed", error=str(e))
        return []


async def get_job(job_id: str) -> Optional[JobInfo]:
    """Read current job state (memory-first, Supabase for cross-process freshness)."""
    raw = await _get_raw(job_id)
    if not raw:
        return None

    data = json.loads(raw)
    # A non-terminal job may be executing on another process (a Lambda function): pick up
    # its Supabase writes when they're newer than our memory copy.
    if data.get("status") in (JobStatus.QUEUED.value, JobStatus.PROCESSING.value):
        fresh = await asyncio.to_thread(_refresh_if_newer, job_id, data.get("updated_at"))
        if fresh:
            data = json.loads(fresh)

    return _job_info(job_id, data)


def _job_info(job_id: str, data: dict) -> Optional[JobInfo]:
    """The job as the API answers it: ``data`` with its newest events and the batch fields.

    None for a stored job that no longer reads as a ``JobInfo`` (a phase or event type since
    renamed or removed), so one old row reads as not found instead of failing a read of many.
    """
    event_key = f"job:{job_id}:events"
    mem_events = _memory_events.get(event_key, [])
    events = [json.loads(e) for e in mem_events[-MAX_EVENTS_RETURNED:]]

    data["events"] = events
    data["event_count"] = len(mem_events)
    data["batch_wait"] = batch_wait_of(data.get("status"), data)
    data["gpu_batch"] = on_gpu_batch(data)
    data.pop("_next_seq", None)

    try:
        return JobInfo(**data)
    except ValidationError as exc:
        logger.warning("job_unreadable", job_id=job_id, errors=exc.error_count(), first=str(exc.errors()[0].get("msg")))
        return None


# The most jobs one read answers: POST /api/jobs/status takes this many ids.
MAX_JOBS_PER_READ = 200
# Ids per Supabase request: each goes in the request's URL, so a read of 200 jobs is two requests.
_IDS_PER_QUERY = 100


def _read_jobs_data(job_ids: list[str]) -> dict[str, dict]:
    """The jobs' ``job_data`` as Supabase holds it, by id; a job with no row is left out."""
    out: dict[str, dict] = {}
    for start in range(0, len(job_ids), _IDS_PER_QUERY):
        part = job_ids[start : start + _IDS_PER_QUERY]

        def _read(part: list[str] = part) -> list:
            return rows_of(create_service_client().table("api_jobs").select("id, job_data").in_("id", part).execute())

        out.update({row["id"]: (row.get("job_data") or {}) for row in _once_more_if_dropped(_read, part[0], "read_many")})
    return out


async def get_jobs(job_ids: list[str]) -> list[JobInfo]:
    """Several jobs' state from one Supabase read, in the order asked, each as :func:`get_job` gives it.

    The upload dock polls every job an upload made (one per batch of photos, so a large upload
    makes a hundred), and a request per job ran the API out of concurrent executions on Lambda.
    The read is one Supabase request per ``_IDS_PER_QUERY`` jobs.
    The rule for which copy wins is :func:`get_job`'s: the database's when it is newer than this
    process's memory, which only a job running in this process can be. A job with neither is
    left out.
    """
    ids = list(dict.fromkeys(job_ids))[:MAX_JOBS_PER_READ]
    if not ids:
        return []
    try:
        db = await asyncio.to_thread(_read_jobs_data, ids)
    except Exception as e:
        # Memory still answers for the jobs this process runs.
        logger.warning("job_read_many_failed", jobs=len(ids), error=str(e))
        db = {}
    jobs = []
    for job_id in ids:
        raw = _memory_store.get(f"job:{job_id}")
        db_data = db.get(job_id)
        local_updated = json.loads(raw).get("updated_at") if raw else None
        if db_data is not None and (raw is None or (db_data.get("updated_at") or "") > (local_updated or "")):
            events = db_data.pop("events", [])
            _memory_events[f"job:{job_id}:events"] = [json.dumps(e) for e in events]
            raw = json.dumps(db_data)
            _memory_store[f"job:{job_id}"] = raw
        if raw and (info := _job_info(job_id, json.loads(raw))) is not None:
            jobs.append(info)
    return jobs


async def update_job(
    job_id: str,
    *,
    status: Optional[JobStatus] = None,
    progress: Optional[float] = None,
    result_url: Optional[str] = None,
    error: Optional[str] = None,
    message: Optional[str] = None,
    current_phase: Optional[ProgressPhase] = None,
    result: Optional[dict] = None,
    next_call_queued: bool = False,
) -> None:
    """Write the given fields and refresh ``updated_at``. ``next_call_queued`` records, as
    ``next_call_queued_at``, that the job queues its own next call right after this write, so the
    reaper keeps it while that call waits for an instance (:func:`next_call_reap_decision`)."""
    raw = await _get_raw(job_id)
    if not raw:
        logger.warning("update_job_not_found", job_id=job_id)
        return

    data = json.loads(raw)
    if status is not None:
        data["status"] = status.value
    if progress is not None:
        data["progress"] = progress
    if result_url is not None:
        data["result_url"] = result_url
    if error is not None:
        data["error"] = error
    if message is not None:
        data["message"] = message
    if current_phase is not None:
        data["current_phase"] = current_phase.value
    if result is not None:
        data["result"] = result

    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    if next_call_queued:
        data["next_call_queued_at"] = data["updated_at"]
    _memory_store[f"job:{job_id}"] = json.dumps(data)

    if data.get("status") in _TERMINAL_STATUSES:
        # Terminal write: drain any in-flight detached syncs FIRST (let their writes
        # land), then write the terminal state LAST and durably (awaited) so nothing
        # overwrites it back to a running state. Combined with the write-time snapshot
        # in _sync_to_supabase, this makes 'completed'/'failed' the final word. Scope
        # the drain to THIS job so another job's slow sync can't stall completion.
        await flush_pending_syncs(job_id)
        await _sync_to_supabase(job_id, flush=True)
        _last_sync_at.pop(job_id, None)
    else:
        await _sync_to_supabase(job_id)


@contextlib.asynccontextmanager
async def job_heartbeat(job_id: str | None, interval: float = _HEARTBEAT_INTERVAL_SECONDS):
    """Keep ``api_jobs.updated_at`` fresh while a single long pipeline step runs.

    Progress is normally written only *between* steps (the ``on_step`` callback), so
    one long step — e.g. SpeciesNet over thousands of images at ~1–2 s/image — writes
    nothing for many minutes, and the **stale-job reaper** fails jobs idle for 60 min.

    This runs a background task that bumps ``updated_at`` every ``interval`` seconds
    (``update_job`` with no field changes still refreshes it and syncs, and the
    ``BEFORE UPDATE`` trigger on ``api_jobs`` advances the top-level column the reaper reads).
    The task is cancelled on exit — before the caller returns and any terminal write
    lands — so it can never resurrect a finished job.

    A no-op when ``job_id`` is falsy (in-process runs with no cloud job to heartbeat).
    Relies on the heavy step running via ``asyncio.to_thread`` (SpeciesNet/BioCLIP do),
    which keeps the event loop free to fire this timer.
    """
    if not job_id:
        yield
        return

    async def _beat() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await update_job(job_id)  # no fields → refresh updated_at + sync only
            except Exception as exc:  # noqa: BLE001 — a heartbeat must never break the pipeline
                logger.debug("job_heartbeat_failed", job_id=job_id, error=str(exc))

    task = asyncio.create_task(_beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def emit_event(job_id: str, event: ProgressEvent) -> None:
    event.job_id = job_id
    raw = await _get_raw(job_id)

    if raw:
        data = json.loads(raw)
        seq = data.get("_next_seq", 0)
        event.seq = seq
        data["_next_seq"] = seq + 1
        data["message"] = event.message
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _memory_store[f"job:{job_id}"] = json.dumps(data)

    event_json = json.dumps(event.model_dump(mode="json"), default=str)
    event_key = f"job:{job_id}:events"
    _memory_events.setdefault(event_key, []).append(event_json)

    await _sync_to_supabase(job_id)


async def update_summary(
    job_id: str,
    *,
    total: Optional[int] = None,
    downloaded_inc: int = 0,
    uploaded_inc: int = 0,
    skipped_inc: int = 0,
    failed_inc: int = 0,
    started_at: Optional[datetime] = None,
    test_photos_skipped: Optional[int] = None,
) -> None:
    lock = _summary_locks.setdefault(job_id, asyncio.Lock())

    async with lock:
        raw = await _get_raw(job_id)
        if not raw:
            return

        data = json.loads(raw)
        summary = data.get("summary") or {
            "total": 0,
            "downloaded": 0,
            "uploaded": 0,
            "skipped": 0,
            "failed": 0,
            "started_at": None,
        }

        if total is not None:
            summary["total"] = total
        summary["downloaded"] += downloaded_inc
        summary["uploaded"] += uploaded_inc
        summary["skipped"] += skipped_inc
        summary["failed"] += failed_inc
        if started_at is not None:
            summary["started_at"] = started_at.isoformat()
        if test_photos_skipped is not None:
            summary["test_photos_skipped"] = test_photos_skipped

        data["summary"] = summary
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _memory_store[f"job:{job_id}"] = json.dumps(data)

    await _sync_to_supabase(job_id)


_PHASE_START_MSG = {
    ProgressPhase.DOWNLOAD: "📥 Downloading images from temporary storage...",
    ProgressPhase.ARCHIVE: "☁️ Saving images to storage...",
    ProgressPhase.CLEANUP: "🧹 Cleaning up temporary files...",
}

_PHASE_COMPLETE_MSG = {
    ProgressPhase.DOWNLOAD: "📥 All images downloaded from temporary storage ✓",
    ProgressPhase.ARCHIVE: "☁️ All images saved to storage ✓",
    ProgressPhase.CLEANUP: "🧹 Temporary files cleaned up ✓",
}


async def start_phase(job_id: str, phase: ProgressPhase) -> None:
    await update_job(job_id, current_phase=phase)
    await emit_event(
        job_id,
        ProgressEvent(
            type=EventType.PHASE_START,
            phase=phase,
            message=_PHASE_START_MSG.get(phase, f"Starting {phase.value}..."),
        ),
    )


async def complete_phase(job_id: str, phase: ProgressPhase) -> None:
    await emit_event(
        job_id,
        ProgressEvent(
            type=EventType.PHASE_COMPLETE,
            phase=phase,
            message=_PHASE_COMPLETE_MSG.get(phase, f"{phase.value} complete"),
        ),
    )
