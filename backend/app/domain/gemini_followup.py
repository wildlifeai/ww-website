# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ask Gemini again about the photos an ingest left unasked at its deadline (#721).

Under a Lambda deadline the Gemini presence step sends no call within
``GEMINI_PRESENCE_RESERVE_SECONDS`` of it, so a results part can be ingested with some photos
unasked. ``jobs/ingest.py`` records them by part, and the job's finalise writes a plan
(:func:`write_plan`) and queues ``gemini_followup_job`` (``jobs/gemini_followup.py``) for each
deployment, which calls :func:`ask_again_or_park` on one part's photos at a time.

Gemini's verdict weighs in the consensus (``burst_evidence.WEIGHTS_V1``), so evidence fusion runs
again on the part's photos once a verdict came in, as the ingest ran it, with every verdict there.

**Parking**, as ``jobs/ingest._run_or_park`` parks a results part: a call never waits for the
deployment's run lock. One that finds it held records itself as parked on the deployment
(:func:`park`) before a second look at the lock, so a holder that lets go after that look finds
the record, and one that let go before it left the lock free for this look. Every run that holds
the deployment sends the call parked on it longest once it lets go (:func:`send_parked`):
``run_pipeline`` (an ingest, an upload, a person's run) and a follow-up's own call. The tick sends
a parked call whose holder stopped without letting go (``jobs/gemini_followup.reap_decision``), so
none is stranded. No call waits and none counts tries.

The plan, each part's progress and the parked records are small JSON objects under
:data:`FOLLOWUP_PREFIX`, in the results folder the bucket keeps 90 days.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import structlog

from app.schemas.pipeline import PipelineStepType
from app.services import object_store
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

JOB_KIND = "gemini_followup"
FOLLOWUP_PREFIX = f"{object_store.RESULTS_PREFIX}gemini-followup/"


@dataclass(frozen=True)
class Asked:
    """What one :func:`ask_again` did: verdicts written, and photos its own deadline left unasked."""

    answered: int = 0
    unasked: int = 0


# ── the plan, each part's progress, the parked records ──────────────


def plan_key(job_id: str) -> str:
    return f"{FOLLOWUP_PREFIX}{job_id}/plan.json"


def progress_key(job_id: str, part: int) -> str:
    """One part of the plan: the verdicts its calls wrote, and whether it is done."""
    return f"{FOLLOWUP_PREFIX}{job_id}/part-{int(part):04d}.json"


def parked_prefix(deployment_id: str) -> str:
    return f"{FOLLOWUP_PREFIX}parked/{deployment_id}/"


def parked_key(deployment_id: str, job_id: str) -> str:
    return f"{parked_prefix(deployment_id)}{job_id}.json"


async def _read_json(key: str) -> Optional[dict]:
    found = await object_store.get_object(key)
    return json.loads(found[0]) if found else None


async def _write_json(key: str, body: dict) -> None:
    await object_store.put_object(key, json.dumps(body).encode("utf-8"), "application/json")


async def write_plan(job_id: str, deployment_id: str, parts: list[list[str]], pipeline: Optional[dict]) -> None:
    """The follow-up's deployment, its parts' photos (each part's photos of the deployment) and the annotate job's ``pipeline``."""
    await _write_json(plan_key(job_id), {"deployment_id": deployment_id, "parts": parts, "pipeline": pipeline})


async def read_plan(job_id: str) -> Optional[dict]:
    return await _read_json(plan_key(job_id))


async def read_progress(job_id: str, parts: int) -> list[Optional[dict]]:
    """Each part's ``{"answered", "done"}``, None for a part no call has finished."""
    return list(await asyncio.gather(*(_read_json(progress_key(job_id, p)) for p in range(parts))))


async def write_progress(job_id: str, part: int, answered: int, done: bool) -> None:
    await _write_json(progress_key(job_id, part), {"answered": answered, "done": done})


async def park(job_id: str, deployment_id: str) -> None:
    """Record the follow-up's call as waiting for ``deployment_id``."""
    await _write_json(parked_key(deployment_id, job_id), {"job_id": job_id, "parked_at": datetime.now(timezone.utc).isoformat()})


async def unpark(job_id: str, deployment_id: str) -> None:
    await object_store.delete_object(parked_key(deployment_id, job_id))


async def is_parked(job_id: str, deployment_id: str) -> bool:
    return await object_store.object_exists(parked_key(deployment_id, job_id))


async def send(job_id: str, deployment_id: str) -> None:
    """Queue the parked call. Its record goes first, so a call that parks again keeps its new one;
    when the call cannot be queued the record is written back, for the tick to send."""
    from app.jobs.dispatch import enqueue_job

    await unpark(job_id, deployment_id)
    try:
        await enqueue_job("gemini_followup_job", job_id)
    except Exception:
        await park(job_id, deployment_id)
        raise
    logger.info("gemini_followup_sent", job_id=job_id, deployment_id=deployment_id)


async def send_parked(deployment_id: str) -> Optional[str]:
    """A run let ``deployment_id`` go: send the follow-up parked on it longest; its job id.

    Best-effort and never raises: the tick sends a parked call whose signal is lost. One call is
    sent, as an ingest sends one parked part: when it lets go, it sends the next.
    """
    try:
        keys = await object_store.list_keys(parked_prefix(deployment_id))
        if not keys:
            return None
        bodies = await asyncio.gather(*(_read_json(k) for k in keys))
        waiting = sorted((str(b.get("parked_at") or ""), str(b["job_id"])) for b in bodies if b and b.get("job_id"))
        if not waiting:
            return None
        job_id = waiting[0][1]
        await send(job_id, deployment_id)
        return job_id
    except Exception as exc:  # noqa: BLE001 - the tick sends a call whose signal is lost
        logger.warning("gemini_followup_signal_failed", deployment_id=deployment_id, error=str(exc))
        return None


async def deployment_held(deployment_id: str) -> bool:
    """A run holds the deployment now; True also when the lock cannot be read, for the next tick to look again."""
    from app.domain.pipeline import deployment_lock_name
    from app.services.locks import is_held

    try:
        return await is_held(deployment_lock_name(deployment_id))
    except Exception as exc:  # noqa: BLE001 - one unreadable lock must not stop the tick
        logger.warning("gemini_followup_lock_unreadable", deployment_id=deployment_id, error=str(exc))
        return True


# ── one part ─────────────────────────────────────────────────────────


async def ask_again(
    job_id: str,
    deployment_id: str,
    media_ids: list[str],
    steps: list[PipelineStepType],
    confidence_threshold: float,
    config: dict[str, Any],
) -> Asked:
    """Gemini presence on ``media_ids`` (it skips the photos with a verdict), then evidence fusion on
    them again when ``steps``, the annotate run's, had it and a verdict came in.

    Holds the deployment's run lock, never waiting for it: ``LockBusy`` while another run holds it.
    Once it holds the lock the call is no longer parked, and once it lets go it sends the follow-up
    parked on the deployment longest (:func:`send_parked`).
    """
    from app.domain.pipeline import deployment_lock_name, fetch_pipeline_media, get_step, run_config
    from app.services.locks import exclusive

    ours = [s for s in (PipelineStepType.GEMINI_PRESENCE, PipelineStepType.EVIDENCE_FUSION) if s in steps]
    if PipelineStepType.GEMINI_PRESENCE not in ours:
        return Asked()
    svc = create_service_client()
    held = False
    asked = Asked()
    try:
        async with exclusive(deployment_lock_name(deployment_id), wait=False):
            held = True
            await unpark(job_id, deployment_id)
            # resume: only a person's verdict keeps a photo out, as for a later try of the part's ingest.
            media = await asyncio.to_thread(fetch_pipeline_media, svc, deployment_id, ours, media_ids=media_ids, resume=True)
            if media:
                step_config = run_config(dict(config), confidence_threshold, force=False)
                gemini = await get_step(PipelineStepType.GEMINI_PRESENCE).run(media, deployment_id, step_config)
                if PipelineStepType.EVIDENCE_FUSION in ours and gemini.observations_created:
                    await get_step(PipelineStepType.EVIDENCE_FUSION).run(media, deployment_id, step_config)
                asked = Asked(answered=gemini.observations_created, unasked=int(gemini.counts.get("photos_unasked", 0)))
    finally:
        if held:
            await send_parked(deployment_id)
    return asked


async def ask_again_or_park(
    job_id: str,
    deployment_id: str,
    media_ids: list[str],
    steps: list[PipelineStepType],
    confidence_threshold: float,
    config: dict[str, Any],
) -> Optional[Asked]:
    """:func:`ask_again`, or None with the call parked on the deployment while another run holds it.

    The call is recorded as parked before its second look at the lock, so a holder that lets go
    after that look finds the record and sends the call, and one that let go before it left the
    lock free for this look, which then runs the part (and takes the record away).
    """
    from app.services.locks import LockBusy

    args = (job_id, deployment_id, media_ids, steps, confidence_threshold, config)
    try:
        return await ask_again(*args)
    except LockBusy:
        await park(job_id, deployment_id)
    try:
        return await ask_again(*args)
    except LockBusy:
        logger.info("gemini_followup_parked", job_id=job_id, deployment_id=deployment_id)
        return None


def missing(deployment_id: str, media_ids: list[str], model: str) -> list[str]:
    """The photos of ``media_ids`` that exist and still have no verdict from ``model``, a photo a
    person ruled on left out (Gemini writes none beside it). Blocking."""
    from app.domain.pipeline import human_verdict_media_ids, read_by_media

    svc = create_service_client()
    present = read_by_media(media_ids, lambda ids: svc.table("media").select("id").in_("id", ids).order("id"))
    answered = read_by_media(
        media_ids, lambda ids: svc.table("observations").select("media_id").in_("media_id", ids).eq("source_model_version", model).order("id")
    )
    exists = {r["id"] for r in present}
    have = {r["media_id"] for r in answered}
    held = human_verdict_media_ids(svc, deployment_id=deployment_id)
    return [m for m in media_ids if m in exists and m not in have and m not in held]
