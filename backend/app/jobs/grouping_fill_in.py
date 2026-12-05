# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The nightly fill-in of the Wildlife Brain's groups (#652).

An AI run queues its deployments' grouping (#572 on the batch, in process locally), so a
deployment with animal crops and no groups is one analysed before that, or whose grouping failed.
Once a day, from the reaper's loop and the Lambda tick, ``grouping_fill_in_job`` finds them
(``embedding_lifecycle.ungrouped_deployments``, which skips archived projects, #657) and queues a
grouping for each, oldest first, up to one lease's worth of crops (``BATCH_LEASE_MAX_PHOTOS``), so a
backlog takes a little of each day's GPU runs and never holds up fresh uploads for long.

Never raises into the tick that calls it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional

import structlog

from app.config import settings

logger = structlog.get_logger()

JOB_KIND = "grouping_fill_in"
# 1 or 2 am in New Zealand, an hour before the nightly label checks.
HOUR_UTC = 13


def due(now: datetime, last_run: Optional[str]) -> bool:
    """Whether the fill-in should start: in its hour, and not yet today (UTC)."""
    if now.hour != HOUR_UTC:
        return False
    return last_run is None or datetime.fromisoformat(last_run) < now.replace(hour=0, minute=0, second=0, microsecond=0)


def _last_run() -> Optional[str]:
    from app.services.db_utils import rows_of
    from app.services.supabase_client import create_service_client

    query = create_service_client().table("api_jobs").select("id, created_at").eq("job_data->>kind", JOB_KIND)
    rows = rows_of(query.order("created_at", desc=True).limit(1).execute())
    return rows[0]["created_at"] if rows else None


async def maybe_queue_nightly(now: Optional[datetime] = None) -> Optional[str]:
    """The fill-in job, once a day. The lock keeps two API replicas from both starting it; its own
    ``api_jobs`` row says it ran today."""
    now = now or datetime.now(timezone.utc)
    if now.hour != HOUR_UTC:
        return None
    try:
        from app.jobs.dispatch import enqueue_job
        from app.jobs.store import create_job
        from app.services.locks import LockBusy, exclusive

        try:
            async with exclusive("grouping-fill-in", wait=False, ttl_seconds=120):
                if not due(now, await asyncio.to_thread(_last_run)):
                    return None
                job_id = await create_job(kind=JOB_KIND, label="Grouping fill-in, nightly")
        except LockBusy:
            return None
        await enqueue_job("grouping_fill_in_job", job_id)
        return job_id
    except Exception as exc:
        logger.warning("grouping_fill_in_queue_failed", error=str(exc))
        return None


async def queue_groupings() -> list[tuple[str, int]]:
    """A grouping job for each deployment the fill-in finds; returns them with their crops."""
    from app.domain.embedding_lifecycle import ungrouped_deployments
    from app.jobs.dispatch import enqueue_job
    from app.jobs.store import create_job
    from app.services.supabase_client import create_service_client

    chosen = await asyncio.to_thread(ungrouped_deployments, create_service_client(), settings.BATCH_LEASE_MAX_PHOTOS)
    for deployment_id, _crops in chosen:
        job_id = await create_job(kind="embedding", label=f"Grouping fill-in, deployment {deployment_id[:8]}", deployment_ids=[deployment_id])
        await enqueue_job("embed_deployment_job", job_id, deployment_id)
    return chosen
