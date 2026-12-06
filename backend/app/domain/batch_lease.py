# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The REANNZ batch: what is queued, leasing it to the cluster, and where its results go.

GPU jobs dispatched under ``WORKER_BACKEND=lambda`` wait in ``api_jobs`` with a
``job_data.dispatch`` record (``jobs/dispatch.py``). The cluster's cron asks
:func:`pending_summary`, its Slurm job takes work with :func:`claim`, reports with
:func:`heartbeat`, uploads results parts (:func:`part_target`, :func:`store_part`),
announces each (:func:`part_complete`, which starts ingest) and ends with :func:`finish`.
A queued job of an archived project is completed at the claim instead of leased, and a job that
spans several projects leaves out the deployments of the archived ones (#657). :func:`pending_summary`
leaves such a job out of its count and completes it too, so it starts no GPU run (#682).
It asks for more until :func:`lease_answer` says nothing more can come, which waits for the
groupings its own annotate jobs queue once ingested (#572). Each request carries the Slurm job's
deadline, and :func:`claim` leases only the jobs that fit before it (:class:`TimeLeft`, #619),
except a job longer than any run, which the run's first lease takes alone (#659); the wait for a
grouping lasts only while the job's ingest and its grouping can both end before it
(:func:`awaiting_grouping`, #629).

State lives where no stale copy can overwrite it:

- the lease is a ``services.locks`` lease row, renewed by heartbeats and released by
  :func:`finish`; an expired one is requeued by the reaper (``jobs/store.py``);
- each job's row gets ``status = processing`` and ``job_data.lease = {"id": ...}`` once, at claim;
- parts and their progress are objects under ``results/{lease}/{job}/`` in the object store:
  the part, a ``.attempt`` and a ``.ingested`` marker per part, ``_done.json`` from the
  cluster and ``_finalized`` once the job is complete (``jobs/ingest.py``).

The cluster never gets a database credential and never fetches a URL a user could have
written: an original in its own S3 folder (``media_resolver.in_own_folder``) comes as a
presigned GET, everything else through ``/api/worker/lease/{id}/media/{media_id}``, which
resolves through the SSRF-guarded resolver and, on S3, redirects to a copy when the original
is too large for Lambda's answer.

A cluster that asks for a ``paged`` lease gets each job's ``items_total`` instead of its
``items`` and reads them a part at a time from :func:`items_page`, signed just before use: at
1.5 to 3 KB a presigned URL, a job of 2,000 to 4,000 photos (a job goes whole into a lease)
passes Lambda's 6 MB answer, and a URL signed at claim can expire before a late part of a long
job is downloaded. The photos of a paged job are kept at ``results/{lease}/{job}/_items.json``,
because the job's own query would no longer return the photos ingest has already annotated. A
cluster that does not ask gets today's manifest.

An annotate job's photos are leased burst by burst (``burst_evidence.group_bursts``, the grouper
evidence fusion runs on each part at ingest), and :func:`items_page` ends a page between two
bursts, so no burst is fused in two halves (#531). The cluster already reads the next page from
where the last one ended, so a shorter page needs no change on its side; only a burst longer than
a part is still cut at the part size.
"""

from __future__ import annotations

import asyncio
import heapq
import json
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import structlog

from app.config import settings
from app.domain.media_resolver import MediaRef, ServedMedia, in_own_folder, original_projects, serve_media
from app.domain.project_archive import MESSAGE as ARCHIVED_MESSAGE
from app.domain.project_archive import archived_deployment_ids
from app.jobs.store import batch_lease_name, patch_job_data
from app.schemas.job import JobStatus
from app.services import object_store
from app.services.db_utils import rows_of
from app.services.inference_cache import INFERENCE_CONTRACT
from app.services.supabase_client import create_service_client, did_not_answer, unanswered_cause

if TYPE_CHECKING:
    from app.jobs.pipeline_run import AnnotateRun

logger = structlog.get_logger()

# Seconds of L4 time budgeted per photo for the Slurm --time (twice the measured 1.5 s).
SECONDS_PER_PHOTO_BUDGET = 3
# The grouping an annotate job queues when it is finalised runs in the same Slurm job (#572), so
# the --time also covers the last part's ingest, at up to 12 s a photo with Gemini presence
# (BATCH_PART_MAX_PHOTOS), and DINOv3 on the job's deployments, at twice the measured 0.6 s a
# photo (57 photos in 34 s on one L4, 2026-11-21).
INGEST_SECONDS_PER_PHOTO_BUDGET = 12
EMBED_SECONDS_PER_PHOTO_BUDGET = 1.2
# The --time: that work plus the job's start-up and slack, between a floor and a cap.
TIME_LIMIT_OVERHEAD_MINUTES = 10
TIME_LIMIT_MIN_MINUTES = 20
TIME_LIMIT_MAX_MINUTES = 6 * 60
# The work the longest run takes: the cap less the overhead. A job that needs more is over the cap (#659).
LONGEST_RUN_SECONDS = (TIME_LIMIT_MAX_MINUTES - TIME_LIMIT_OVERHEAD_MINUTES) * 60
# What a lease keeps back before the Slurm job's deadline (#619): half the overhead above, the
# other half being the job's start-up before its first lease.
LEASE_MARGIN_SECONDS = TIME_LIMIT_OVERHEAD_MINUTES * 60 / 2
# How soon the cluster asks again while a job it ran still has to queue its grouping (#572), or
# when the API or its database did not answer (#628). A pace only: the cluster stops asking when
# the API answers that nothing more can come, or at its deadline.
RETRY_AFTER_SECONDS = 30
PART_UPLOAD_TTL_SECONDS = 900
PART_CONTENT_TYPE = "application/gzip"
# Photos in one items page. A presigned item is 1.5 to 3 KB, most of it the Lambda role's
# session token, so a page stays at 3 MB at most, half of Lambda's 6 MB answer.
ITEMS_PAGE_MAX = 1000


class LeaseError(Exception):
    """The lease is unknown or no longer held, or the job or media is not part of it."""


# ── keys in the object store ─────────────────────────────────────────


def results_prefix(lease_id: str, job_id: str) -> str:
    """The folder of the job's parts and markers."""
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/"


def part_key(lease_id: str, job_id: str, part: int) -> str:
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/part-{int(part):04d}.jsonl.gz"


def ingested_key(lease_id: str, job_id: str, part: int) -> str:
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/part-{int(part):04d}.ingested"


def attempt_key(lease_id: str, job_id: str, part: int) -> str:
    """The part's latest ingest try: its number and when it was queued, started or stopped (``jobs/ingest.py``)."""
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/part-{int(part):04d}.attempt"


def done_key(lease_id: str, job_id: str) -> str:
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/_done.json"


def finalized_key(lease_id: str, job_id: str) -> str:
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/_finalized"


def finalize_wanted_key(lease_id: str, job_id: str) -> str:
    """A call found the job's finalise lock held: the holder checks again once it lets go (``jobs/ingest.py``, #684)."""
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/_finalize_wanted"


def items_key(lease_id: str, job_id: str) -> str:
    return f"{object_store.RESULTS_PREFIX}{lease_id}/{job_id}/_items.json"


# ── reading the queue ────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _batch_rows(status: JobStatus) -> list[dict]:
    """``api_jobs`` rows of the batch in ``status``, oldest first. Blocking."""
    client = create_service_client()
    resp = (
        client.table("api_jobs")
        .select("id, status, job_data, created_at")
        .eq("status", status.value)
        .eq("job_data->dispatch->>backend", "batch")
        .order("created_at")
        .execute()
    )
    return rows_of(resp)


def _ready(row: dict, now: datetime) -> bool:
    """Past its debounce (``not_before``), so later upload chunks have joined it (#284)."""
    dispatch = (row.get("job_data") or {}).get("dispatch") or {}
    return str(dispatch.get("not_before") or "") <= now.isoformat()


def _job_deployments(dispatch: dict) -> list[str]:
    """The deployments a batch job covers, from its arguments."""
    args = dispatch.get("args") or []
    name = dispatch.get("name")
    if name == "annotate_deployments_job" or name == "embed_deployments_job":
        return [d for d in (args[0] if args else []) if d]
    return [args[0]] if args and args[0] else []


def _count_media(deployment_ids: list[str]) -> int:
    """Photos in the deployments, an upper bound on the work (some may be annotated already). Blocking."""
    if not deployment_ids:
        return 0
    resp = (
        create_service_client()
        .table("media")
        .select("id", count="exact", head=True)  # pyright: ignore[reportArgumentType]
        .in_("deployment_id", deployment_ids)
        .is_("deleted_at", "null")
        .execute()
    )
    return int(getattr(resp, "count", 0) or 0)


def _named_photos(dispatch: dict) -> Optional[int]:
    """The photos a job names (``media_ids``, a selection); None for a job over its deployments' photos."""
    kwargs = dispatch.get("kwargs") or {}
    args = dispatch.get("args") or []
    media_ids = kwargs.get("media_ids") or (args[3] if dispatch.get("name") == "annotate_deployments_job" and len(args) > 3 else None)
    return len(media_ids) if media_ids else None


def queues_grouping(dispatch: dict) -> bool:
    """Finalising this batch job queues more GPU work: an annotate job's grouping (``jobs/ingest._finalize_annotate``)."""
    return dispatch.get("kind") == "annotate"


def _grouping_photos(dispatch: dict) -> int:
    """Photos the grouping this job queues once finalised embeds: every photo of its deployments,
    an upper bound on the crops; 0 for a job that queues none. Blocking."""
    return _count_media(_job_deployments(dispatch)) if queues_grouping(dispatch) else 0


def _job_photos(dispatch: dict) -> tuple[int, int]:
    """A job's photos, an upper bound on its work (the selection it names, else every photo of its
    deployments), and those its grouping embeds (:func:`_grouping_photos`). Where both are the
    deployments' photos, one count serves both (#670). Blocking."""
    named = _named_photos(dispatch)
    grouping = queues_grouping(dispatch)
    counted = _count_media(_job_deployments(dispatch)) if named is None or grouping else 0
    return (counted if named is None else named), (counted if grouping else 0)


def _grouping_budget(photos: int) -> float:
    """Slurm time for groupings over ``photos`` photos: the last part's ingest, then DINOv3 on each."""
    return settings.BATCH_PART_MAX_PHOTOS * INGEST_SECONDS_PER_PHOTO_BUDGET + photos * EMBED_SECONDS_PER_PHOTO_BUDGET if photos else 0.0


async def pending_summary() -> dict:
    """What the cron needs: whether to submit a Slurm job, which image, and for how long.

    A ready job whose every deployment is in an archived project is left out (#682): the claim
    would only complete it (:func:`_prepare`), so it is completed here, and a queue of nothing else
    starts no GPU run. A job with active deployments too is counted as before, every photo of its
    deployments, as :func:`_job_cost` counts it.
    """

    def _run() -> tuple[dict, list[str]]:
        now = _now()
        ready = [r for r in _batch_rows(JobStatus.QUEUED) if _ready(r, now)]
        archived = _archived_jobs(ready)
        rows = [r for r in ready if r["id"] not in archived]
        counts = [_job_photos((r.get("job_data") or {}).get("dispatch") or {}) for r in rows]
        photos = sum(c[0] for c in counts)
        oldest = min((str((r.get("job_data") or {}).get("dispatch", {}).get("queued_at") or "") for r in rows), default="")
        oldest_minutes = (now - datetime.fromisoformat(oldest)).total_seconds() / 60 if oldest else 0.0
        submit = bool(rows) and (photos >= settings.BATCH_MIN_PHOTOS or oldest_minutes >= settings.BATCH_MAX_WAIT_MINUTES)
        grouping = _grouping_budget(sum(c[1] for c in counts))
        minutes = TIME_LIMIT_OVERHEAD_MINUTES + math.ceil((photos * SECONDS_PER_PHOTO_BUDGET + grouping) / 60)
        return {
            "jobs": len(rows),
            "photos": photos,
            "oldest_minutes": round(oldest_minutes, 1),
            "submit": submit,
            "image": settings.GPU_IMAGE,
            "time_limit_minutes": max(TIME_LIMIT_MIN_MINUTES, min(minutes, TIME_LIMIT_MAX_MINUTES)),
            "contract": INFERENCE_CONTRACT,
        }, archived

    summary, archived = await asyncio.to_thread(_run)
    if archived:
        await _complete_archived_jobs(archived)
    return summary


async def _complete_archived_jobs(job_ids: list[str]) -> None:
    """Complete the queued jobs among ``job_ids`` that are still queued and in archived projects only.

    Under the ``batch-claim`` lock, so no claim leases one meanwhile, and each read again inside it:
    a project unarchived since leaves its job queued. When a claim holds the lock, that claim
    completes them itself (:func:`_prepare`), so this one leaves them to it.
    """
    from app.services.locks import LockBusy, exclusive

    try:
        async with exclusive("batch-claim", wait=False, ttl_seconds=120):

            def _still() -> list[str]:
                rows = [r for r in _batch_rows(JobStatus.QUEUED) if r["id"] in job_ids]
                return _archived_jobs(rows)

            for job_id in await asyncio.to_thread(_still):
                logger.info("batch_pending_job_archived", job_id=job_id)
                await _complete_archived(job_id)
    except LockBusy:
        logger.info("batch_pending_archived_left_to_claim", jobs=len(job_ids))


def _job_cost(dispatch: dict) -> tuple[float, int]:
    """A batch job's GPU seconds and the photos its grouping embeds, counted as :func:`pending_summary`
    counts them: its photos (an upper bound) at :data:`SECONDS_PER_PHOTO_BUDGET`, or an embed job's
    at :data:`EMBED_SECONDS_PER_PHOTO_BUDGET`, DINOv3 alone. Blocking, one count query at most."""
    photos, grouping = _job_photos(dispatch)
    return photos * _photo_seconds(dispatch), grouping


def _photo_seconds(dispatch: dict) -> float:
    return EMBED_SECONDS_PER_PHOTO_BUDGET if dispatch.get("kind") == "embed" else SECONDS_PER_PHOTO_BUDGET


async def _sent_cost(dispatch: dict, sources: list[dict], bound: tuple[float, int]) -> tuple[float, int]:
    """A job's cost from the photos its lease sends, ``sources``, where :func:`_job_cost` gave ``bound`` (#650).

    The bound counts every photo of the job's deployments, but the lease sends only those still to
    analyse (an embed job's crops), so a job to a large deployment that is mostly analysed fits a
    run its bound does not. The grouping an annotate job queues embeds the deployments' crops: at
    most those there now plus one for each photo sent, and never more than the bound.
    """
    from app.domain.wildlife_brain import _fetch_crops

    grouping = bound[1]
    if grouping:
        crops = sum([len(await _fetch_crops(dep)) for dep in _job_deployments(dispatch)])
        grouping = min(grouping, crops + len(sources))
    return len(sources) * _photo_seconds(dispatch), grouping


@dataclass
class TimeLeft:
    """What a lease may still take before the Slurm job's deadline, less :data:`LEASE_MARGIN_SECONDS` (#619).

    Jobs count as :func:`_job_cost` counts them, or, when that does not fit, by the photos the
    lease would send (:func:`_sent_cost`, #650), plus the groupings the lease's annotate jobs queue
    (the last part's ingest once), so the run the cron sized for a queue takes all of it. A job
    over the cap (:func:`over_cap`) could never fit a run: the run's first lease takes it alone,
    whatever time is left (:func:`claim`, #659). First in a later lease, or in a claim that names
    no Slurm job, it counts as :data:`LONGEST_RUN_SECONDS`, so it fits only a run with all of that
    left (#619).
    """

    seconds: float
    # The jobs taken so far: their GPU seconds, and the photos their groupings embed.
    gpu_seconds: float = 0.0
    grouping_photos: int = 0

    @classmethod
    def until(cls, deadline: datetime, now: datetime) -> TimeLeft:
        return cls((deadline - now).total_seconds() - LEASE_MARGIN_SECONDS)

    def need(self, gpu_seconds: float, grouping_photos: int) -> float:
        """Seconds the lease needs with one more job of this :func:`_job_cost`."""
        need = self.gpu_seconds + gpu_seconds + _grouping_budget(self.grouping_photos + grouping_photos)
        if self.gpu_seconds:  # the lease holds a job already
            return need
        return min(need, LONGEST_RUN_SECONDS)

    def take(self, gpu_seconds: float, grouping_photos: int) -> None:
        self.gpu_seconds += gpu_seconds
        self.grouping_photos += grouping_photos


def over_cap(cost: tuple[float, int]) -> bool:
    """A job of this :func:`_job_cost` needs more than the longest run, alone (#659)."""
    return cost[0] + _grouping_budget(cost[1]) > LONGEST_RUN_SECONDS


# ── building a lease ─────────────────────────────────────────────────


def _media_item(lease_id: str, media: dict, projects: dict[str, frozenset[str]]) -> dict:
    """Where the cluster fetches one original: a presigned GET for an S3 original in its own
    folder (``projects``: :func:`original_projects`), else the API, which answers any other
    ``s3://`` path as a missing original."""
    item = {"media_id": media["id"], "deployment_id": media.get("deployment_id")}
    path = str(media.get("file_path") or "")
    deployment_id = str(media.get("deployment_id") or "")
    if in_own_folder(path, deployment_id, projects.get(deployment_id, frozenset())):
        bucket, key = object_store.parse_s3_path(path)
        item["url"] = object_store.presign_get(key, settings.BATCH_LEASE_MINUTES * 60, bucket=bucket)
    else:
        item["path"] = f"/api/worker/lease/{lease_id}/media/{media['id']}"
    return item


def _public_rendition(url: str) -> bool:
    """True for a crop anyone can fetch: one served from ``RENDITIONS_BASE_URL`` (#688), or one
    still in a public Supabase bucket until the rendition move rewrites it."""
    from app.services.storage import rendition_url, renditions_in_s3

    if renditions_in_s3() and url.startswith(rendition_url("")):
        return True
    return url.startswith(f"{settings.SUPABASE_URL.rstrip('/')}/storage/v1/object/public/")


def _crop_item(lease_id: str, crop: dict) -> dict:
    item = {"media_id": crop["id"], "deployment_id": crop.get("deployment_id")}
    if _public_rendition(str(crop.get("crop_url") or "")):
        item["url"] = crop["crop_url"]
    else:
        item["path"] = f"/api/worker/lease/{lease_id}/media/{crop['id']}?crop=1"
    if crop.get("classify"):
        item["classify"] = True
    return item


async def _items(lease_id: str, kind: Optional[str], sources: list[dict]) -> list[dict]:
    """The manifest items of a job's photos (``_annotate_work``, ``_embed_work``), URLs signed now."""
    if kind == "embed":
        return [_crop_item(lease_id, s) for s in sources]
    in_s3 = {str(s.get("deployment_id") or "") for s in sources if str(s.get("file_path") or "").startswith("s3://")}
    try:
        projects = await original_projects(in_s3) if in_s3 else {}
    except Exception as exc:  # noqa: BLE001 - the API route checks each original again
        logger.warning("batch_lease_folders_unread", lease_id=lease_id, error=str(exc))
        projects = {}
    return [_media_item(lease_id, s, projects) for s in sources]


def _annotate_config(run: AnnotateRun) -> dict:
    """The settings the cluster's models need, as ``run_pipeline`` will use them for ``run`` at ingest."""
    from app.domain.pipeline import DetectionCutoffs

    config: dict[str, Any] = {"confidence_threshold": run.confidence_threshold}
    config.update(DetectionCutoffs.from_config(run.config).as_config())
    config["per_detection"] = settings.FF_PER_CROP_CLASSIFY_ENABLED
    config["bioclip_rank"] = run.config.get("bioclip_rank", settings.BIOCLIP_RANK)
    config["bioclip_labels"] = run.config.get("bioclip_labels")
    return config


def _burst_sources(media: list[dict], gap_seconds: float, first_burst: int) -> list[dict]:
    """``media`` (``fetch_pipeline_media`` rows with the sequence tag) as lease sources, burst by
    burst, each with its burst's number from ``first_burst`` on.

    The bursts keep the order of their first photo in ``media`` (timestamp order), so the photos
    move only to join their burst.
    """
    from app.domain.burst_evidence import group_bursts

    position = {m["id"]: n for n, m in enumerate(media)}
    rows = [{**m, "exif_metadata": {"trigger_id": m.get("trigger_id"), "frame_index": m.get("frame_index")}} for m in media]
    bursts = sorted(group_bursts(rows, gap_seconds), key=lambda burst: min(position[m["id"]] for m in burst))
    return [
        {"id": m["id"], "deployment_id": m.get("deployment_id"), "file_path": m.get("file_path"), "burst": first_burst + n}
        for n, burst in enumerate(bursts)
        for m in burst
    ]


def part_end(sources: list[dict], start: int, end: int) -> int:
    """Where a page of ``sources`` from ``start`` stops instead of ``end``, so no burst spans two parts.

    Before the first photo of the burst ``end`` would cut, unless that burst fills the page from
    ``start`` (a burst longer than a part is cut at the part size). Sources with no burst number,
    in an ``_items.json`` written before #531, are cut at ``end``.
    """
    if end <= start or end >= len(sources):
        return end
    burst = sources[end].get("burst")
    if burst is None or sources[end - 1].get("burst") != burst:
        return end
    edge = end - 1
    while edge > start and sources[edge - 1].get("burst") == burst:
        edge -= 1
    return edge if edge > start else end


def _archived_deployments(deployment_ids: list[str]) -> set[str]:
    """The job's deployments whose project is archived (#657). Blocking."""
    return archived_deployment_ids(create_service_client(), deployment_ids) if deployment_ids else set()


def _archived_jobs(rows: list[dict]) -> list[str]:
    """The ids of the job rows whose every deployment is in an archived project: one read of the
    deployments of all of them (#682). Blocking."""
    covers = {r["id"]: _job_deployments((r.get("job_data") or {}).get("dispatch") or {}) for r in rows}
    archived = _archived_deployments(list(dict.fromkeys(d for deps in covers.values() for d in deps)))
    return [job_id for job_id, deps in covers.items() if deps and archived.issuperset(deps)]


async def _complete_archived(job_id: str) -> None:
    """Close a job queued before its project was archived, with the message the API answers such a request with."""
    await patch_job_data(job_id, {"progress": 1.0, "message": ARCHIVED_MESSAGE}, status=JobStatus.COMPLETED)


async def _annotate_work(dispatch: dict, skip: frozenset[str] = frozenset()) -> Optional[dict]:
    """The photos (``sources``) and models of one annotate job, or None when the pipeline has nothing
    to run. The deployments in ``skip`` are left out."""
    from app.domain.pipeline import fetch_pipeline_media
    from app.jobs.pipeline_run import AnnotateRun
    from app.schemas.pipeline import PipelineStepType

    # The job's own steps and settings (POST /api/pipeline/run), or the flags' for an upload.
    run = AnnotateRun.of_dispatch(dispatch)
    steps = run.steps
    speciesnet = PipelineStepType.SPECIESNET in steps
    bioclip = PipelineStepType.BIOCLIP in steps and settings.FF_BIOCLIP_ENABLED
    if not steps:
        return None
    args = dispatch.get("args") or []
    kwargs = dispatch.get("kwargs") or {}
    force = bool(kwargs.get("force", args[2] if len(args) > 2 else False))
    media_ids = kwargs.get("media_ids", args[3] if len(args) > 3 else None)
    # The burst gap evidence fusion uses at ingest for this run (EvidenceFusionStep).
    gap = float(run.config.get("burst_gap_seconds", settings.BURST_GAP_SECONDS))
    svc = create_service_client()
    sources: list[dict] = []
    for dep in (d for d in _job_deployments(dispatch) if d not in skip):
        media = await asyncio.to_thread(
            fetch_pipeline_media, svc, dep, steps, only_unannotated=run.only_unannotated, force=force, media_ids=media_ids, sequence_tag=True
        )
        sources.extend(_burst_sources(media, gap, sources[-1]["burst"] + 1 if sources else 0))
    config = _annotate_config(run)
    if speciesnet and sources and settings.FF_SPECIESNET_GEOFENCE_ENABLED:
        # Each deployment's point, from which the cluster gives SpeciesNet the photo's country (#714).
        # An image from before it ignores the field and runs without, as before: the contract stays 1.
        from app.services.speciesnet_geofence import deployment_locations

        config["locations"] = await asyncio.to_thread(deployment_locations, svc, {str(s.get("deployment_id") or "") for s in sources})
    return {"models": {"speciesnet": speciesnet, "bioclip": bioclip}, "config": config, "sources": sources}


async def _embed_work(dispatch: dict, skip: frozenset[str] = frozenset()) -> dict:
    """The hero crops (``sources``) of one embed job: DINOv3 embeds the same bytes the website stored.
    The deployments in ``skip`` are left out.

    The grouping an annotate job queues (``embed_deployments_job``) also marks ``classify`` the
    crops no classifier saw, those of the photos localisation recovery found
    (``domain/crop_recovery.py``, #165), and asks for BioCLIP with the rank the finalise will
    read them with; only with ``FF_BIOCLIP_ENABLED`` on."""
    from app.domain.crop_recovery import recovered_media_ids
    from app.domain.wildlife_brain import _fetch_crops

    args = dispatch.get("args") or []
    model = (dispatch.get("kwargs") or {}).get("model_name") or (args[1] if len(args) > 1 else None) or settings.EMBEDDING_DEFAULT_MODEL
    recover = settings.FF_BIOCLIP_ENABLED and dispatch.get("name") == "embed_deployments_job"
    svc = create_service_client() if recover else None
    sources: list[dict] = []
    for dep in (d for d in _job_deployments(dispatch) if d not in skip):
        recovered = await asyncio.to_thread(recovered_media_ids, svc, dep) if svc is not None else set()
        for c in await _fetch_crops(dep):
            source = {"id": c["id"], "deployment_id": c.get("deployment_id"), "crop_url": c.get("crop_url")}
            sources.append({**source, "classify": True} if c["id"] in recovered else source)
    if any(s.get("classify") for s in sources):
        config = {"bioclip_rank": settings.BIOCLIP_RANK, "bioclip_labels": None}
        return {"models": {"dinov3": model, "bioclip": True}, "config": config, "sources": sources}
    return {"models": {"dinov3": model}, "config": {}, "sources": sources}


# What :func:`_prepare` answers for a job whose work could not be read; it has failed the job.
_UNPREPARED: dict = {"unprepared": True}
# What :func:`_prepare` answers for a job whose every deployment is in an archived project; it has
# completed the job with the message the API answers such a request with (#657).
_ARCHIVED: dict = {"archived": True}


async def _prepare(job_id: str, dispatch: dict) -> Optional[dict]:
    """A queued job's work (:func:`_annotate_work`, :func:`_embed_work`), None when there is nothing to run.

    A job whose work cannot be read is failed, so one bad job does not block the queue, and
    :data:`_UNPREPARED` answered. A database that does not answer fails no job: it raises, and
    the lease says ask again (#628). A job queued before its project was archived is completed
    with the reason and :data:`_ARCHIVED` answered; one that spans projects runs without the
    archived ones' deployments (#657).
    """
    try:
        deployments = _job_deployments(dispatch)
        skip = frozenset(await asyncio.to_thread(_archived_deployments, deployments))
        if deployments and skip.issuperset(deployments):
            logger.info("batch_claim_job_archived", job_id=job_id)
            await _complete_archived(job_id)
            return _ARCHIVED
        return await (_embed_work(dispatch, skip) if dispatch.get("kind") == "embed" else _annotate_work(dispatch, skip))
    except Exception as exc:  # noqa: BLE001 - one bad job must not block the queue
        if did_not_answer(exc):
            raise
        logger.error("batch_claim_job_failed", job_id=job_id, error=str(exc))
        await patch_job_data(job_id, {"error": f"Could not prepare the GPU batch: {exc}"}, status=JobStatus.FAILED)
        return _UNPREPARED


@dataclass
class _Queued:
    """A ready queued job as :func:`claim` reads it: its cost and its work, each read once at most."""

    row: dict
    cost: Optional[tuple[float, int]] = None
    work: Optional[dict] = None
    read: bool = False
    # Failed (:func:`_prepare`) or completed with nothing to run: not to lease.
    settled: bool = False

    @property
    def dispatch(self) -> dict:
        return (self.row.get("job_data") or {}).get("dispatch") or {}

    async def counted(self) -> tuple[float, int]:
        """Its upper bound, :func:`_job_cost`."""
        if self.cost is None:
            self.cost = await asyncio.to_thread(_job_cost, self.dispatch)
        return self.cost

    async def prepare(self, count_sent: bool = False) -> None:
        """Read its work, and with ``count_sent`` count it by the photos the lease would send (#650)."""
        if self.read:
            return
        self.read, self.work = True, await _prepare(self.row["id"], self.dispatch)
        if self.work is _UNPREPARED or self.work is _ARCHIVED:
            self.settled = True
        elif not self.work or not self.work["sources"]:
            await _complete_empty(self.row["id"], self.dispatch)
            self.settled = True
        elif count_sent:
            self.cost = await _sent_cost(self.dispatch, self.work["sources"], await self.counted())


def _run_has_leased(slurm_job_id: str) -> bool:
    """A job was leased in the Slurm job ``slurm_job_id``, whatever its status since. Blocking."""
    resp = create_service_client().table("api_jobs").select("id").eq("job_data->lease->>slurm_job_id", slurm_job_id).limit(1).execute()
    return bool(rows_of(resp))


async def _oldest_over_cap(queued: list[_Queued]) -> Optional[_Queued]:
    """The oldest job over the cap (:func:`over_cap`), by its bound and then by the photos it would send (#650)."""
    for job in queued:
        if not over_cap(await job.counted()):
            continue
        await job.prepare(count_sent=True)
        if not job.settled and job.cost is not None and over_cap(job.cost):
            return job
    return None


async def claim(max_photos: Optional[int] = None, slurm_job_id: str = "", paged: bool = False, deadline: Optional[datetime] = None) -> Optional[dict]:
    """Lease queued batch jobs to the cluster, oldest first, up to ``max_photos`` photos.

    Returns the manifest, or None when nothing is ready. A job always goes whole into one
    lease (parts split it), so a lease may run over ``max_photos`` by one job. A job with
    nothing left to run, or only in archived projects (#657), is completed on the spot. ``paged``: each job carries ``items_total``
    and its photos come from :func:`items_page`; otherwise they are inline as ``items``.

    ``deadline``, when Slurm stops the job (#619): a job that does not fit before it
    (:class:`TimeLeft`) stays queued, untouched, for a run sized for it, and a later one that
    fits is still taken. A job is counted by its upper bound first and, only when that does not
    fit, by the photos it would send, which are read once either way (#650). None (an older GPU
    image) sizes the lease by photos alone.

    The run's first lease is the first claim with a deadline from ``slurm_job_id`` while no job
    carries that Slurm job in its ``job_data.lease``. When a job is over the cap
    (:func:`over_cap`), that lease takes the oldest such job, alone, whatever time is left: the
    cron sized the run at the cap for it (:func:`pending_summary`). The other jobs wait for the
    rest of the run or the next one (#659). Claims hold the ``batch-claim`` lock and mark a job
    leased before they let go of it, so a second claim of the run sees the first lease.
    """
    from app.services.locks import acquire_lease, exclusive, release_lease

    limit = max_photos or settings.BATCH_LEASE_MAX_PHOTOS
    lease_id = str(uuid.uuid4())
    name = batch_lease_name(lease_id)
    ttl = settings.BATCH_LEASE_MINUTES * 60
    async with exclusive("batch-claim", ttl_seconds=120):
        now = _now()
        left = TimeLeft.until(deadline, now) if deadline is not None else None
        if left is not None and left.seconds <= 0:
            logger.info("batch_lease_past_deadline", slurm_job_id=slurm_job_id, left_seconds=round(left.seconds))
            return None
        rows = [r for r in await asyncio.to_thread(_batch_rows, JobStatus.QUEUED) if _ready(r, now)]
        if not rows:
            return None
        if not await asyncio.to_thread(acquire_lease, name, lease_id, ttl):
            raise LeaseError("could not take a new lease row")
        queued = [_Queued(row) for row in rows]
        alone: Optional[_Queued] = None
        if left is not None and slurm_job_id and not await asyncio.to_thread(_run_has_leased, slurm_job_id):
            alone = await _oldest_over_cap(queued)
        if alone is not None and alone.cost is not None:
            logger.info(
                "batch_lease_over_cap_first",
                job_id=alone.row["id"],
                need_seconds=round(alone.cost[0] + _grouping_budget(alone.cost[1])),
                left_seconds=round(left.seconds) if left is not None else None,
                slurm_job_id=slurm_job_id,
            )
        jobs: list[dict] = []
        total = 0
        for job in [alone] if alone is not None else queued:
            if total >= limit:
                break
            if job.settled:
                continue
            row = job.row
            if left is not None and job is not alone and left.need(*await job.counted()) > left.seconds:
                # The bound counts every photo of the deployments: count those the lease sends (#650).
                await job.prepare(count_sent=True)
                if job.settled or job.cost is None:
                    continue
                need = left.need(*job.cost)
                if need > left.seconds:
                    logger.info(
                        "batch_lease_job_left_queued",
                        job_id=row["id"],
                        need_seconds=round(need),
                        left_seconds=round(left.seconds),
                        photos=len((job.work or {}).get("sources") or []),
                        slurm_job_id=slurm_job_id,
                    )
                    continue
            await job.prepare()
            if job.settled or job.work is None:
                continue
            work = job.work
            kind = job.dispatch.get("kind")
            sources = work.pop("sources")
            if left is not None and job.cost is not None:
                left.take(*job.cost)
            if paged:
                await object_store.put_object(items_key(lease_id, row["id"]), json.dumps(sources).encode("utf-8"), "application/json")
                work["items_total"] = len(sources)
            else:
                work["items"] = await _items(lease_id, kind, sources)
            await patch_job_data(
                row["id"],
                {
                    "lease": {"id": lease_id, "leased_at": now.isoformat(), "slurm_job_id": slurm_job_id},
                    "message": f"Running on the GPU cluster ({len(sources)} photos)",
                    "progress": 0.05,
                },
                status=JobStatus.PROCESSING,
            )
            jobs.append({"job_id": row["id"], "kind": kind, **work})
            total += len(sources)
        if not jobs:
            await asyncio.to_thread(release_lease, name, lease_id)
            return None
    logger.info(
        "batch_leased",
        lease_id=lease_id,
        jobs=len(jobs),
        photos=total,
        slurm_job_id=slurm_job_id,
        paged=paged,
        left_seconds=round(left.seconds) if left is not None else None,
    )
    return {
        "lease_id": lease_id,
        "contract": INFERENCE_CONTRACT,
        "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
        "heartbeat_seconds": max(60, ttl // 6),
        "part_max_photos": settings.BATCH_PART_MAX_PHOTOS,
        "jobs": jobs,
    }


async def _complete_empty(job_id: str, dispatch: dict) -> None:
    """A batch job with no photos left: close it as its in-process run would have."""
    message = "No new photos to analyse" if dispatch.get("kind") == "annotate" else "No crops to embed"
    await patch_job_data(job_id, {"progress": 1.0, "message": message}, status=JobStatus.COMPLETED)


def _slurm_job_rows(slurm_job_id: str) -> list[dict]:
    """Jobs leased in the Slurm job ``slurm_job_id`` and not finished. Blocking."""
    resp = (
        create_service_client()
        .table("api_jobs")
        .select("id, job_data")
        .eq("status", JobStatus.PROCESSING.value)
        .eq("job_data->lease->>slurm_job_id", slurm_job_id)
        .execute()
    )
    return rows_of(resp)


def _time_of(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def _marker(key: str) -> Optional[dict]:
    """The JSON marker at ``key``: None when there is none, ``{}`` when it cannot be read."""
    found = await object_store.get_object(key)
    if found is None:
        return None
    try:
        body = json.loads(found[0])
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def ingest_seconds_left(lease_id: str, job_id: str, now: datetime) -> float:
    """Seconds until the last part the cluster reported for the job is ingested, from the part markers (#629).

    A part takes the mean time of the job's parts ingested so far (``.attempt`` ``started_at`` to
    ``.ingested`` ``at``), or, before any is, ``BATCH_PART_MAX_PHOTOS`` at
    :data:`INGEST_SECONDS_PER_PHOTO_BUDGET`, as the --time budgets one. A part whose ingest runs
    holds a ``cpu`` instance for the rest of that time; each other part not yet ingested takes the
    first of the ``CPU_FUNCTION_CONCURRENCY`` instances to come free. Other work on the function is
    not counted, so this is the soonest the job can be in.
    """
    done = await _marker(done_key(lease_id, job_id)) or {}
    parts = range(1, int(done.get("parts_total") or 0) + 1)
    ingested = await asyncio.gather(*(_marker(ingested_key(lease_id, job_id, p)) for p in parts))
    tries = await asyncio.gather(*(_marker(attempt_key(lease_id, job_id, p)) for p in parts))
    measured: list[float] = []
    running: list[float] = []  # seconds each running ingest has run
    waiting = 0
    for marker, attempt in zip(ingested, tries):
        attempt = attempt or {}
        started = _time_of(attempt.get("started_at"))
        if marker is not None:
            finished = _time_of(marker.get("at"))
            if started and finished and finished > started:
                measured.append((finished - started).total_seconds())
            continue
        ran = (now - started).total_seconds() if started and not attempt.get("stopped_at") and not attempt.get("queued") else None
        if ran is not None and ran < settings.CPU_FUNCTION_TIMEOUT_SECONDS:
            running.append(ran)
        else:  # queued, stopped (the tick sends it again), timed out, or not started
            waiting += 1
    per_part = sum(measured) / len(measured) if measured else settings.BATCH_PART_MAX_PHOTOS * INGEST_SECONDS_PER_PHOTO_BUDGET
    free_at = [max(per_part - ran, 0.0) for ran in running]
    free_at += [0.0] * max(settings.CPU_FUNCTION_CONCURRENCY - len(free_at), 0)
    heapq.heapify(free_at)
    for _ in range(waiting):
        heapq.heappush(free_at, heapq.heappop(free_at) + per_part)
    return max(free_at) if running or waiting else 0.0


async def _grouping_fits(lease_id: str, job_id: str, dispatch: dict, deadline: datetime, now: datetime) -> bool:
    """The job's parts can be ingested, then its grouping leased and run, before ``deadline`` (#629).

    The grouping counts as :func:`claim` will count it (:class:`TimeLeft`, DINOv3 on the job's
    photos), so a wait this allows ends in a lease that takes the grouping.
    """
    left = TimeLeft.until(deadline, now)
    ingest = await ingest_seconds_left(lease_id, job_id, now)
    grouping = left.need(await asyncio.to_thread(_grouping_photos, dispatch) * EMBED_SECONDS_PER_PHOTO_BUDGET, 0)
    if ingest + grouping <= left.seconds:
        return True
    logger.info(
        "batch_grouping_after_deadline",
        job_id=job_id,
        ingest_seconds=round(ingest),
        grouping_seconds=round(grouping),
        seconds_left=round(left.seconds),
    )
    return False


@dataclass
class GroupingWait:
    """The Slurm job's annotate jobs reported done and not finalised yet, whose groupings are still to be queued (#572)."""

    # Their ingest and grouping can end before the deadline: the Slurm job waits for them.
    awaiting: list[str] = field(default_factory=list)
    # Theirs cannot (#629): the grouping waits in the queue for the next run.
    next_run: list[str] = field(default_factory=list)


async def awaiting_grouping(slurm_job_id: str, deadline: Optional[datetime] = None) -> GroupingWait:
    """Jobs the Slurm job reported done whose grouping is still to be queued: not finalised yet (#572).

    Finalising queues the grouping before it marks the job complete (``jobs/ingest._finalize_annotate``),
    so a job that has left these lists has its grouping in the queue already. With a ``deadline``,
    a job is waited for only while its ingest and grouping can both end before it (#629); without
    one (an older GPU image) every such job is, as before.
    """
    wait = GroupingWait()
    if not slurm_job_id:
        return wait
    now = _now()
    for row in await asyncio.to_thread(_slurm_job_rows, slurm_job_id):
        jd = row.get("job_data") or {}
        dispatch = jd.get("dispatch") or {}
        lease_id = str((jd.get("lease") or {}).get("id") or "")
        if not (queues_grouping(dispatch) and lease_id and await object_store.object_exists(done_key(lease_id, row["id"]))):
            continue
        if deadline is None or await _grouping_fits(lease_id, row["id"], dispatch, deadline, now):
            wait.awaiting.append(row["id"])
        else:
            wait.next_run.append(row["id"])
    return wait


async def lease_answer(max_photos: Optional[int] = None, slurm_job_id: str = "", paged: bool = False, deadline: Optional[datetime] = None) -> dict:
    """``POST /api/worker/lease``: a manifest (:func:`claim`, of the jobs that fit before ``deadline``);
    ``lease_id`` null with ``awaiting`` and ``retry_after_seconds`` while a job this Slurm job ran is
    still to queue a grouping that can run before ``deadline``; else ``lease_id`` null, nothing more
    can come, with ``grouping_at_next_run`` naming the jobs whose grouping cannot (#629).

    The jobs are read before the queue: a job finalised in between has queued its grouping
    already, so :func:`claim` finds it, and a bare null never leaves a grouping behind.

    When the database does not answer (:func:`did_not_answer`, a statement timeout included, #670),
    ``lease_id`` null with ``retry_after_seconds`` too, which an older GPU image also follows
    (#628), logged with its cause. A claim it stopped part way leaves the jobs it had marked to its
    lease, which no heartbeat renews: the reaper requeues them once it expires. Any other error is
    a 500, which ends the run: one that repeats on every call would keep it asking until its deadline.
    """
    try:
        wait = await awaiting_grouping(slurm_job_id, deadline)
        manifest = await claim(max_photos, slurm_job_id, paged=paged, deadline=deadline)
    except Exception as exc:
        if not did_not_answer(exc):
            raise
        logger.warning("batch_lease_database_unanswered", slurm_job_id=slurm_job_id, cause=unanswered_cause(exc), error=str(exc))
        return {"lease_id": None, "retry_after_seconds": RETRY_AFTER_SECONDS}
    if manifest:
        return manifest
    if wait.awaiting:
        logger.info("batch_lease_awaits_grouping", slurm_job_id=slurm_job_id, jobs=wait.awaiting)
        return {"lease_id": None, "awaiting": wait.awaiting, "retry_after_seconds": RETRY_AFTER_SECONDS}
    if wait.next_run:
        logger.info("batch_lease_grouping_at_next_run", slurm_job_id=slurm_job_id, jobs=wait.next_run)
        return {"lease_id": None, "grouping_at_next_run": wait.next_run}
    return {"lease_id": None}


# ── a live lease ─────────────────────────────────────────────────────


def _lease_rows(lease_id: str) -> list[dict]:
    resp = (
        create_service_client()
        .table("api_jobs")
        .select("id, status, job_data")
        .eq("status", JobStatus.PROCESSING.value)
        .eq("job_data->lease->>id", lease_id)
        .execute()
    )
    return rows_of(resp)


async def _lease_jobs(lease_id: str) -> list[dict]:
    rows = await asyncio.to_thread(_lease_rows, lease_id)
    if not rows:
        raise LeaseError(f"unknown lease {lease_id}")
    return rows


async def _require_job(lease_id: str, job_id: str) -> dict:
    for row in await _lease_jobs(lease_id):
        if row["id"] == job_id:
            return row
    raise LeaseError(f"job {job_id} is not in lease {lease_id}")


async def heartbeat(lease_id: str, done: int = 0, total: int = 0) -> dict:
    """Renew the lease and show the cluster's progress on its jobs. ``cancel`` tells the job to stop."""
    from app.services.locks import renew_lease

    ttl = settings.BATCH_LEASE_MINUTES * 60
    if not await asyncio.to_thread(renew_lease, batch_lease_name(lease_id), lease_id, ttl):
        return {"cancel": True}
    progress = 0.05 + 0.6 * (done / total) if total else 0.05
    for row in await asyncio.to_thread(_lease_rows, lease_id):
        await patch_job_data(row["id"], {"progress": round(min(progress, 0.65), 3), "message": f"GPU cluster: {done} of {total} photos"})
    return {"cancel": False, "expires_at": (_now() + timedelta(seconds=ttl)).isoformat()}


async def items_page(lease_id: str, job_id: str, offset: int = 0, limit: int = ITEMS_PAGE_MAX) -> dict:
    """Photos ``offset`` onwards of a paged job, at most ``limit`` (and :data:`ITEMS_PAGE_MAX`), URLs signed now.

    The cluster asks for one results part at a time, and the page ends between two bursts
    (:func:`part_end`), so it can hold fewer photos than ``limit`` with more to come.
    """
    row = await _require_job(lease_id, job_id)
    found = await object_store.get_object(items_key(lease_id, job_id))
    if not found:
        raise LeaseError(f"job {job_id} of lease {lease_id} was not leased in pages")
    sources = json.loads(found[0])
    end = part_end(sources, offset, offset + min(limit, ITEMS_PAGE_MAX))
    if 0 < end < len(sources) and sources[end - 1].get("burst") is not None and sources[end - 1].get("burst") == sources[end].get("burst"):
        logger.warning("batch_part_splits_burst", lease_id=lease_id, job_id=job_id, offset=offset, limit=limit)
    page = sources[offset:end]
    kind = ((row.get("job_data") or {}).get("dispatch") or {}).get("kind")
    return {"items": await _items(lease_id, kind, page), "offset": offset, "total": len(sources)}


async def part_target(lease_id: str, job_id: str, part: int) -> dict:
    """Where the cluster PUTs one results part: S3 directly, or the API on other backends."""
    await _require_job(lease_id, job_id)
    headers = {"Content-Type": PART_CONTENT_TYPE}
    if settings.OBJECT_STORE_BACKEND == "s3":
        return {
            "method": "PUT",
            "url": object_store.presign_put(part_key(lease_id, job_id, part), PART_UPLOAD_TTL_SECONDS, PART_CONTENT_TYPE),
            "headers": headers,
        }
    return {"method": "PUT", "path": f"/api/worker/lease/{lease_id}/part/{job_id}/{int(part)}", "headers": headers}


async def store_part(lease_id: str, job_id: str, part: int, data: bytes) -> None:
    """The API-side upload of a part, for the local backend."""
    await _require_job(lease_id, job_id)
    await object_store.put_object(part_key(lease_id, job_id, part), data, PART_CONTENT_TYPE)


async def part_complete(lease_id: str, job_id: str, part: int) -> None:
    """A part is uploaded: start its ingest (``jobs/ingest.py``)."""
    from app.jobs.dispatch import enqueue_job

    await _require_job(lease_id, job_id)
    if not await object_store.object_exists(part_key(lease_id, job_id, part)):
        raise LeaseError(f"part {part} of job {job_id} was not uploaded")
    await enqueue_job("ingest_results_part_job", lease_id, job_id, int(part))


async def finish(lease_id: str, reports: list[dict]) -> None:
    """The cluster is done with the lease: record each job's part count, free the lease, finalise.

    ``reports`` is ``[{"job_id", "parts_total", "failed_media": [...]}]``. A job whose parts
    are all ingested already is finalised now; otherwise the last ingest finalises it.
    """
    from app.jobs.dispatch import enqueue_job
    from app.services.locks import release_lease

    rows = {r["id"] for r in await asyncio.to_thread(_lease_rows, lease_id)}
    if not rows and not reports:
        raise LeaseError(f"unknown lease {lease_id}")
    for report in reports:
        job_id = str(report.get("job_id"))
        if job_id not in rows:
            # A done sent again because its answer was lost (#628): the first one recorded this
            # job, which has left processing since.
            if await object_store.object_exists(done_key(lease_id, job_id)):
                continue
            raise LeaseError(f"job {job_id} is not in lease {lease_id}")
        body = {
            "parts_total": int(report.get("parts_total") or 0),
            "failed_media": list(report.get("failed_media") or []),
            # Every part's ingest event was sent before this: the tick ages a part with no try from here (jobs/ingest.py).
            "finished_at": _now().isoformat(),
        }
        await object_store.put_object(done_key(lease_id, job_id), json.dumps(body).encode("utf-8"), "application/json")
    await asyncio.to_thread(release_lease, batch_lease_name(lease_id), lease_id)
    for report in reports:
        await enqueue_job("finalize_batch_job", lease_id, str(report.get("job_id")))
    logger.info("batch_lease_finished", lease_id=lease_id, jobs=len(reports))


async def media_served(lease_id: str, media_id: str, crop: bool = False) -> Optional[ServedMedia]:
    """One original (or hero crop) of a leased job, through the SSRF-guarded resolver: its bytes, or a link on S3."""
    deployments: set[str] = set()
    for row in await _lease_jobs(lease_id):
        deployments.update(_job_deployments((row.get("job_data") or {}).get("dispatch") or {}))

    def _media() -> Optional[dict]:
        resp = (
            create_service_client().table("media").select("id, deployment_id, file_path, media_assets(animal_crop_url)").eq("id", media_id).execute()
        )
        found = rows_of(resp)
        return found[0] if found else None

    media = await asyncio.to_thread(_media)
    if not media or media.get("deployment_id") not in deployments:
        raise LeaseError(f"media {media_id} is not in lease {lease_id}")
    source = media.get("file_path")
    if crop:
        assets = media.get("media_assets")
        if isinstance(assets, list):
            assets = assets[0] if assets else None
        source = (assets or {}).get("animal_crop_url")
    return await serve_media(str(source or ""), size="full", media=MediaRef.of(media)) if source else None
