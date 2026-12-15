# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The GPS of a corrected deployment's archived originals, rewritten to its point (#582).

The upload writes a deployment's point into each photo's EXIF GPS (``domain/exif_gps.py``), so the
photos already archived when the location is corrected carry the old point. ``set_deployment_location``
stamps ``deployments.location_changed_at``, whether the website or the app made the correction,
and the tick compares it with the deployment's last rewrite, an ``api_jobs`` row of kind
:data:`JOB_KIND` (:func:`due_deployments`). A deployment corrected since its last rewrite gets a
job, which reads each of its originals in S3 and writes back the photos whose GPS is off, at the
same key (:func:`run`). Only for a project with ``record_gps_in_images`` on.

Every original is in S3 since #465 copied those on Google Drive (``cloud-infrastructure.md``). A
path anywhere else, or outside the deployment's own folder (``media_resolver.in_own_folder``), is
left as it is and counted as ``not_in_s3``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Optional

import structlog

from app.domain.exif_gps import corrected_photo, deployment_point

logger = structlog.get_logger()

JOB_KIND = "gps_rewrite"
# The outcomes a row of the run is counted under.
OUTCOMES = ("rewritten", "unchanged", "not_in_s3", "missing", "failed")
# A job that failed is tried again after this long, and at most this many times per correction.
RETRY_AFTER = timedelta(hours=1)
MAX_FAILURES = 3
# The deployments the tick queues at once; the next tick takes the rest.
MAX_PER_TICK = 10
# The corrections the tick looks at. Shorter than the 90 days a finished job is kept
# (``jobs/store.FINISHED_JOB_RETENTION_DAYS``), so a rewrite's record outlives its correction's
# turn and an old correction is never rewritten again.
CORRECTION_WINDOW = timedelta(days=30)
# The job's result names at most this many problems.
MAX_PROBLEMS = 50
# Media rows read per page.
PAGE = 200

_IN_FLIGHT = ("queued", "processing")
_DONE = ("completed", "completed_with_errors")


def _ts(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ── Which deployments are due ────────────────────────────────────────


def due_deployments(deployments: Iterable[Mapping[str, Any]], jobs: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    """The deployments to queue a rewrite for, oldest correction first, at most :data:`MAX_PER_TICK`.

    ``deployments`` are rows with ``id`` and ``location_changed_at``; ``jobs`` are ``api_jobs`` rows
    of :data:`JOB_KIND` with ``status``, ``created_at`` and ``job_data.deployment_ids``. A deployment
    is due when it was corrected after its newest finished rewrite was queued, and none is queued or
    running. A rewrite that failed is tried again after :data:`RETRY_AFTER`, up to
    :data:`MAX_FAILURES` times per correction.
    """
    by_deployment: dict[str, list[tuple[datetime, str]]] = {}
    for job in jobs:
        created = _ts(job.get("created_at"))
        if created is None:
            continue
        data = job.get("job_data") or {}
        status = str(job.get("status") or data.get("status") or "")
        for dep in data.get("deployment_ids") or []:
            by_deployment.setdefault(str(dep), []).append((created, status))

    due: list[tuple[datetime, str]] = []
    for row in deployments:
        dep, changed = str(row.get("id") or ""), _ts(row.get("location_changed_at"))
        if not dep or changed is None:
            continue
        history = sorted(by_deployment.get(dep, []), reverse=True)
        if any(status in _IN_FLIGHT for _created, status in history):
            continue
        if any(status in _DONE and created >= changed for created, status in history):
            continue
        failures = [created for created, status in history if status == "failed" and created >= changed]
        if len(failures) >= MAX_FAILURES or (failures and now - failures[0] < RETRY_AFTER):
            continue
        due.append((changed, dep))
    return [dep for _changed, dep in sorted(due)[:MAX_PER_TICK]]


def read_corrected(svc: Any, since: datetime) -> list[dict]:
    """The deployments corrected since ``since``, of projects that record GPS in their photos, with coordinates."""
    from app.services.db_utils import read_all

    return read_all(
        lambda: (
            svc.table("deployments")
            .select("id, location_changed_at, projects!inner(record_gps_in_images)")
            .gte("location_changed_at", since.isoformat())
            .is_("deleted_at", "null")
            .not_.is_("latitude", "null")
            .not_.is_("longitude", "null")
            .eq("projects.record_gps_in_images", True)
            .order("id")
        )
    )


def read_rewrites(svc: Any, since: datetime) -> list[dict]:
    """The rewrite jobs queued since ``since``."""
    from app.services.db_utils import read_all

    return read_all(
        lambda: (
            svc.table("api_jobs")
            .select("id, status, created_at, job_data")
            .eq("job_data->>kind", JOB_KIND)
            .gte("created_at", since.isoformat())
            .order("id")
        )
    )


def due_now(svc: Any, now: datetime) -> list[str]:
    """:func:`due_deployments` over the database, for the corrections of the last
    :data:`CORRECTION_WINDOW`. A rewrite in flight is at most an hour old (the reaper fails it then),
    so the jobs are read from an hour before the oldest correction."""
    deployments = read_corrected(svc, now - CORRECTION_WINDOW)
    changed = [ts for ts in (_ts(d.get("location_changed_at")) for d in deployments) if ts is not None]
    if not changed:
        return []
    return due_deployments(deployments, read_rewrites(svc, min(changed) - timedelta(hours=1)), now)


# ── The rewrite ─────────────────────────────────────────────────────


@dataclass
class Batch:
    """One call's work: its counts, its problems, and the media id to start the next call after."""

    counts: dict[str, int] = field(default_factory=dict)
    problems: list[dict] = field(default_factory=list)
    cursor: Optional[str] = None
    location_changed_at: Optional[str] = None
    skipped: Optional[str] = None

    def count(self, outcome: str, media_id: str, detail: str = "") -> None:
        self.counts[outcome] = self.counts.get(outcome, 0) + 1
        if outcome in ("missing", "failed") and len(self.problems) < MAX_PROBLEMS:
            self.problems.append({"media_id": media_id, "outcome": outcome, "detail": detail})


def merge(totals: Mapping[str, Any], batch: Batch) -> dict[str, Any]:
    """The job's totals so far with one more call's."""
    counts = dict(totals.get("counts") or {})
    for outcome, n in batch.counts.items():
        counts[outcome] = counts.get(outcome, 0) + n
    problems = (list(totals.get("problems") or []) + batch.problems)[:MAX_PROBLEMS]
    out: dict[str, Any] = {"counts": counts, "problems": problems}
    if batch.location_changed_at:
        out["location_changed_at"] = batch.location_changed_at
    return out


def summary(counts: Mapping[str, int]) -> str:
    """The job's message, such as ``GPS rewritten in 120 photos, 4 already right, 30 not in S3``."""
    rewritten = counts.get("rewritten", 0)
    parts = [f"GPS rewritten in {rewritten:,} photo{'s' if rewritten != 1 else ''}"]
    for outcome, words in (("unchanged", "already right"), ("not_in_s3", "not in S3"), ("missing", "missing from S3"), ("failed", "failed")):
        if counts.get(outcome):
            parts.append(f"{counts[outcome]:,} {words}")
    return ", ".join(parts)


def _read_deployment(svc: Any, deployment_id: str) -> Optional[dict]:
    from app.services.db_utils import rows_of

    rows = rows_of(
        svc.table("deployments")
        .select("id, latitude, longitude, altitude, location_changed_at, deleted_at, projects(record_gps_in_images)")
        .eq("id", deployment_id)
        .limit(1)
        .execute()
    )
    return rows[0] if rows else None


def _read_page(svc: Any, deployment_id: str, after: Optional[str]) -> list[dict]:
    from app.services.db_utils import rows_of

    query = svc.table("media").select("id, file_path").eq("deployment_id", deployment_id).is_("deleted_at", "null")
    if after:
        query = query.gt("id", after)
    return rows_of(query.order("id").limit(PAGE).execute())


async def _rewrite_one(row: Mapping[str, Any], deployment_id: str, projects: frozenset[str], point: tuple, batch: Batch) -> None:
    from app.domain.media_resolver import in_own_folder
    from app.services import object_store

    media_id, path = str(row.get("id") or ""), str(row.get("file_path") or "")
    if not in_own_folder(path, deployment_id, projects):
        batch.count("not_in_s3", media_id)
        return
    try:
        bucket, key = object_store.parse_s3_path(path)
        found = await object_store.get_object(key, bucket=bucket)
        if found is None:
            batch.count("missing", media_id, key)
            return
        corrected = corrected_photo(found[0], point)
        if corrected is None:
            batch.count("unchanged", media_id)
            return
        await object_store.put_s3_checked(key, corrected, "image/jpeg")
    except Exception as exc:  # noqa: BLE001 - one bad photo never stops the run
        logger.warning("gps_rewrite_failed", media_id=media_id, error=str(exc))
        batch.count("failed", media_id, str(exc))
        return
    batch.count("rewritten", media_id)


async def run(
    deployment_id: str, *, cursor: Optional[str] = None, budget_seconds: float = 600.0, clock: Callable[[], float] = time.monotonic
) -> Batch:
    """Rewrite the GPS of ``deployment_id``'s originals in S3, from the media row after ``cursor``.

    Stops after ``budget_seconds`` with the cursor to carry on from; reads the deployment's point
    at the start of each call, so a call after a later correction writes the later point.
    """
    import asyncio

    from app.domain.media_resolver import original_projects
    from app.services.supabase_client import create_service_client

    svc = create_service_client()
    batch = Batch()
    deployment = await asyncio.to_thread(_read_deployment, svc, deployment_id)
    if deployment is None or deployment.get("deleted_at"):
        batch.skipped = "The deployment is gone"
        return batch
    batch.location_changed_at = deployment.get("location_changed_at")
    point = deployment_point(deployment, deployment.get("projects"))
    if point is None:
        batch.skipped = "The project records no GPS in its photos, or the deployment has no coordinates"
        return batch
    projects = (await original_projects([deployment_id])).get(deployment_id, frozenset())

    started = clock()
    after = cursor
    while True:
        rows = await asyncio.to_thread(_read_page, svc, deployment_id, after)
        for row in rows:
            await _rewrite_one(row, deployment_id, projects, point, batch)
            after = str(row["id"])
            if clock() - started > budget_seconds:
                batch.cursor = after
                return batch
        if len(rows) < PAGE:
            return batch
