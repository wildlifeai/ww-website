# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The REANNZ cluster's GPU job: lease work from the API, run the models, upload results parts.

    python -m app.jobs.batch_infer --api https://<api> --token-file ~/.config/ww/prod.token --work /work

Run by ``cluster/reannz/ww_infer.sl`` inside the GPU image (Apptainer). It needs no database,
no feature flags and no AWS key: the lease manifest says which models to run on which photos,
originals come from presigned URLs or through the API, and results go up as parts that the
API's ingest step (``jobs/ingest.py``) turns into rows. It asks for a paged lease and reads each
part's photos just before it fetches them (``domain/batch_lease.items_page``); an API from
before paging answers with the photos inline, and those are used as they are. It leases again
until the API answers that nothing more can come, then exits 0; while an annotate job it ran is
still being ingested, the API says when to ask again, so the grouping that job queues runs in
this job too (``domain/batch_lease.lease_answer``, #572). Each lease request carries the job's
deadline, the Slurm end time ``ww_infer.sl`` passes as ``WW_JOB_DEADLINE``, and the API leases
only the work that fits before it (#619), and waits for a grouping only while it can still run
before then: otherwise the job exits, freeing the GPU, and the grouping goes to the next run
(#629). An API that does not answer is asked again at its own
pace, never past the deadline (:class:`Asking`, #628). A crash, or a deadline reached while a lease
is held, leaves the lease to expire; the reaper requeues the jobs.

Per photo the job records the SpeciesNet prediction, a BioCLIP label for every crop the
pipeline will make (the boxes ``build_speciesnet_observations`` keeps, or the whole frame
where there is none) and, for an embed lease, the DINOv3 vector of the hero crop, with a BioCLIP
label of that crop when the lease marks it ``classify`` (localisation recovery, #165). Each part's
header carries ``gpu_seconds``, the time of its model calls with the models already loaded
(:func:`load_models`), which ingest writes to ``annotation_runs`` for the cost split (#585,
``domain/gpu_usage.py``).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, TypeVar

import structlog

from app.logging_setup import configure_logging

logger = structlog.get_logger()

DOWNLOAD_CONCURRENCY = 8
HTTP_TIMEOUT_SECONDS = 120
# API Gateway's answers when the API did not answer in time or could not run, and the API's own
# when its database did not answer (routers/worker.py): the call is sent again.
UNANSWERED_STATUSES = frozenset({502, 503, 504})

T = TypeVar("T")


@dataclass
class Models:
    """Where the models come from; tests pass fakes with the services' interfaces."""

    speciesnet: Callable[[], Any]
    bioclip: Callable[[], Any]
    dinov3: Callable[[Optional[str]], Any]


def default_models() -> Models:
    from app.services.bioclip_service import get_bioclip_service
    from app.services.dinov3 import DinoV3Service
    from app.services.speciesnet_service import get_speciesnet_service

    # One DINOv3 service per model for the whole job, as SpeciesNet's and BioCLIP's are per
    # process: a new one per part loaded the weights again for every part, inside its timing.
    dinov3: dict[Optional[str], Any] = {}

    def dinov3_of(name: Optional[str]) -> Any:
        if name not in dinov3:
            dinov3[name] = DinoV3Service(name)
        return dinov3[name]

    return Models(speciesnet=get_speciesnet_service, bioclip=get_bioclip_service, dinov3=dinov3_of)


# ── the API ──────────────────────────────────────────────────────────


class Api:
    """The lease endpoints. The bearer token goes to the API only, never to a presigned URL."""

    def __init__(self, base_url: str, token: str, *, authed: Any = None, plain: Any = None) -> None:
        import httpx

        self.authed = authed or httpx.AsyncClient(base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=HTTP_TIMEOUT_SECONDS)
        self.plain = plain or httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)

    async def post(self, path: str, body: dict) -> dict:
        resp = await self.authed.post(path, json=body)
        resp.raise_for_status()
        return resp.json()

    async def get(self, path: str, params: dict) -> dict:
        resp = await self.authed.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    async def fetch(self, item: dict) -> bytes:
        """One photo or crop: a presigned or public URL without the token, an API path with it.

        The API redirects to a presigned copy when an original is too large for its answer;
        the copy is fetched without the token, which goes to the API only.
        """
        if item.get("url"):
            resp = await self.plain.get(item["url"])
        else:
            resp = await self.authed.get(item["path"])
            if resp.is_redirect:
                resp = await self.plain.get(resp.headers["location"])
        resp.raise_for_status()
        return resp.content

    async def put(self, target: dict, data: bytes) -> None:
        headers = target.get("headers") or {}
        resp = await (
            self.plain.put(target["url"], content=data, headers=headers)
            if target.get("url")
            else self.authed.put(target["path"], content=data, headers=headers)
        )
        resp.raise_for_status()

    async def aclose(self) -> None:
        await self.authed.aclose()
        await self.plain.aclose()


class OutOfTime(Exception):
    """The API's next answer would come after the job's deadline."""


def unanswered(exc: BaseException) -> bool:
    """A 502, 503 or 504, or no answer at all (a dropped connection, a timeout)."""
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in UNANSWERED_STATUSES
    return isinstance(exc, httpx.TransportError)


def _stated_retry_after(exc: BaseException) -> Optional[float]:
    """The ``retry_after_seconds`` of the API's own 503; None for a gateway's, which has none."""
    import httpx

    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    try:
        body = exc.response.json()
    except ValueError:
        return None
    value = body.get("retry_after_seconds") if isinstance(body, dict) else None
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


@dataclass
class Asking:
    """When the job asks the API again: after the API's own ``retry_after_seconds``, never past the
    job's deadline (#628).

    The API states the pace when it says to wait (a grouping to come, #572, or its database not
    answering). A 502, 503 or 504, or a dropped connection, is taken as that same answer at the
    pace the API last stated, and the call is sent again: every call the job makes is safe to
    repeat. Without a deadline (an older ``ww_infer.sl``), Slurm's time limit is the bound.
    """

    deadline: Optional[datetime] = None
    retry_after: Optional[float] = None

    async def wait(self, retry_after: Optional[float] = None) -> None:
        """Sleep until the API's next answer, or raise :class:`OutOfTime` when it would come after the deadline."""
        from app.domain.batch_lease import RETRY_AFTER_SECONDS

        self.retry_after = float(retry_after or self.retry_after or RETRY_AFTER_SECONDS)
        if self.deadline is not None and datetime.now(timezone.utc) + timedelta(seconds=self.retry_after) >= self.deadline:
            raise OutOfTime()
        await asyncio.sleep(self.retry_after)

    async def call(self, what: str, send: Callable[[], Awaitable[T]]) -> T:
        """``send()``, sent again while the API does not answer."""
        import httpx

        while True:
            try:
                return await send()
            except Exception as exc:
                if not unanswered(exc):
                    raise
                # The status alone: a presigned URL in the message would put its signature in the log.
                error = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else f"{type(exc).__name__}: {exc}"
                retry_after = _stated_retry_after(exc)
                logger.warning("batch_api_unanswered", call=what, error=error, retry_after_seconds=retry_after or self.retry_after)
                await self.wait(retry_after)


# ── inference ────────────────────────────────────────────────────────


async def download(api: Api, items: list[dict], work: Path) -> tuple[list[dict], list[dict]]:
    """Fetch ``items`` into ``work``; returns ``(fetched with "path" and "bytes", failed records)``."""
    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
    fetched: list[dict] = []
    failed: list[dict] = []

    async def _one(item: dict) -> None:
        async with sem:
            try:
                data = await api.fetch(item)
            except Exception as exc:  # noqa: BLE001 - one unreadable photo never sinks the part
                failed.append({"media_id": item["media_id"], "deployment_id": item.get("deployment_id"), "error": f"download: {exc}"})
                return
        path = work / f"{item['media_id']}.jpg"
        await asyncio.to_thread(path.write_bytes, data)
        fetched.append({**item, "local_path": str(path), "bytes": data})

    await asyncio.gather(*[_one(i) for i in items])
    order = {i["media_id"]: n for n, i in enumerate(items)}
    fetched.sort(key=lambda f: order[f["media_id"]])
    return fetched, failed


def crop_boxes(media_id: str, deployment_id: str, pred: Any, config: dict) -> list[tuple[float, float, float, float]]:
    """The boxes of the animal observations ``run_pipeline`` will write for this prediction, as it builds them."""
    from app.domain.pipeline import DetectionCutoffs, bbox_of, build_speciesnet_observations
    from app.services.speciesnet_service import SPECIESNET_VERSION

    rows = build_speciesnet_observations(
        {"id": media_id},
        deployment_id,
        pred,
        SPECIESNET_VERSION,
        datetime.now(timezone.utc).isoformat(),
        float(config.get("confidence_threshold", 0.2)),
        per_detection=bool(config.get("per_detection")),
        cutoffs=DetectionCutoffs.from_config(config),
    )
    boxes = [bbox_of(r) for r in rows if r.get("observation_type") == "animal"]
    return [b for b in boxes if b is not None]


async def infer_annotate(fetched: list[dict], job: dict, models: Models, work: Path) -> list[dict]:
    """SpeciesNet on every photo, then BioCLIP on every crop the pipeline will classify."""
    from app.domain.media_registry import CROP_PADDING
    from app.services import image_processing as imgproc
    from app.services.inference_cache import media_id_of, prediction_to_json

    flags, config = job.get("models") or {}, job.get("config") or {}
    records = {
        f["media_id"]: {"media_id": f["media_id"], "deployment_id": f.get("deployment_id"), "speciesnet": None, "bioclip": []} for f in fetched
    }
    preds: dict[str, Any] = {}
    if flags.get("speciesnet") and fetched:
        paths = [f["local_path"] for f in fetched]
        # Each photo's deployment point, sent with FF_SPECIESNET_GEOFENCE_ENABLED on, for its country (#714).
        points = config.get("locations") or {}
        located = [points.get(str(f.get("deployment_id"))) for f in fetched]
        service = models.speciesnet()
        for pred in await (service.predict(paths, locations=located) if any(located) else service.predict(paths)):
            preds[media_id_of(pred.filepath)] = pred
            records[media_id_of(pred.filepath)]["speciesnet"] = prediction_to_json(pred)
    if not flags.get("bioclip"):
        return list(records.values())

    crops: list[tuple[str, Optional[tuple[float, float, float, float]], str]] = []
    for f in fetched:
        mid = f["media_id"]
        boxes = crop_boxes(mid, str(f.get("deployment_id")), preds[mid], config) if mid in preds else []
        for n, box in enumerate(boxes):
            path = work / f"{mid}.crop{n}.jpg"
            await asyncio.to_thread(path.write_bytes, imgproc.crop_bbox(f["bytes"], box, CROP_PADDING))
            crops.append((mid, box, str(path)))
        if not boxes and not config.get("per_detection"):
            crops.append((mid, None, f["local_path"]))  # the whole-frame fallback of the BioCLIP step
    if crops:
        labels = config.get("bioclip_labels") or None
        found = await models.bioclip().predict([c[2] for c in crops], labels=labels, rank=config.get("bioclip_rank", "species"))
        by_path = {p.filepath: p for p in found}
        for mid, box, path in crops:
            p = by_path.get(path)
            if p is not None:
                records[mid]["bioclip"].append(_label(p, box))
    return list(records.values())


def _label(p: Any, box: Optional[tuple[float, float, float, float]]) -> dict:
    """A BioCLIP prediction as a part records it: ``bbox`` null for a whole frame, or in an embed part the hero crop."""
    return {"bbox": list(box) if box else None, "scientific_name": p.scientific_name, "common_name": p.common_name, "score": p.score, "rank": p.rank}


async def infer_embed(fetched: list[dict], job: dict, models: Models) -> list[dict]:
    """DINOv3 on the hero crops the website stored, and BioCLIP on those the lease marks
    ``classify``, the crops localisation recovery found (#165), each label with no box."""
    if not fetched:
        return []
    flags, config = job.get("models") or {}, job.get("config") or {}
    vectors = await models.dinov3(flags.get("dinov3")).embed([f["bytes"] for f in fetched])
    records = [{"media_id": f["media_id"], "deployment_id": f.get("deployment_id"), "dinov3": v} for f, v in zip(fetched, vectors)]
    marked = [f["local_path"] for f in fetched if f.get("classify")]
    if flags.get("bioclip") and marked:
        found = await models.bioclip().predict(marked, labels=config.get("bioclip_labels") or None, rank=config.get("bioclip_rank", "species"))
        by_path = {p.filepath: p for p in found}
        for record, f in zip(records, fetched):
            p = by_path.get(f["local_path"]) if f.get("classify") else None
            if p is not None:
                record["bioclip"] = [_label(p, None)]
    return records


async def load_models(job: dict, models: Models) -> None:
    """Load the models ``job`` uses before its part is timed, so the part's ``gpu_seconds`` leave
    loading out (#585). A service without a ``load`` method (the tests' fakes) loads on its first call."""
    flags, config = job.get("models") or {}, job.get("config") or {}
    services: list[tuple[Any, tuple]] = []
    if job.get("kind") == "embed":
        services.append((models.dinov3(flags.get("dinov3")), ()))
    elif flags.get("speciesnet"):
        services.append((models.speciesnet(), ()))
    if flags.get("bioclip"):
        services.append((models.bioclip(), (config.get("bioclip_labels") or None,)))
    for service, args in services:
        load = getattr(service, "load", None)
        if callable(load):
            await asyncio.to_thread(load, *args)


def part_header(lease_id: str, job: dict, part: int, gpu_seconds: Optional[float] = None) -> dict:
    config, flags = job.get("config") or {}, job.get("models") or {}
    header = {
        "lease_id": lease_id,
        "job_id": job["job_id"],
        "part": part,
        "kind": job.get("kind"),
        "image": os.environ.get("WW_GPU_IMAGE", ""),
        "slurm_job_id": os.environ.get("SLURM_JOB_ID", ""),
        "bioclip_labels": config.get("bioclip_labels"),
        "bioclip_rank": config.get("bioclip_rank"),
        "embedding_model": flags.get("dinov3"),
    }
    if gpu_seconds is not None:
        header["gpu_seconds"] = round(gpu_seconds, 3)
    return header


# ── a lease ──────────────────────────────────────────────────────────


@dataclass
class Progress:
    done: int = 0
    total: int = 0
    cancelled: bool = False


async def _heartbeats(api: Api, lease_id: str, every: float, progress: Progress) -> None:
    while True:
        await asyncio.sleep(every)
        try:
            reply = await api.post(f"/api/worker/lease/{lease_id}/heartbeat", {"done": progress.done, "total": progress.total})
            if reply.get("cancel"):
                logger.warning("batch_lease_cancelled", lease_id=lease_id)
                progress.cancelled = True
                return
        except Exception as exc:  # noqa: BLE001 - a missed beat is retried; the lease outlives a few
            logger.warning("batch_heartbeat_failed", lease_id=lease_id, error=str(exc))


def job_size(job: dict) -> int:
    """Photos in a leased job: its inline ``items``, or the ``items_total`` of a paged one."""
    return len(job["items"]) if "items" in job else int(job.get("items_total") or 0)


async def part_items(api: Api, lease_id: str, job: dict, start: int, size: int, asking: Asking) -> list[dict]:
    """The photos of the part that starts at ``start``: inline, or a page signed by the API now."""
    if "items" in job:
        return list(job["items"][start : start + size])
    path = f"/api/worker/lease/{lease_id}/items/{job['job_id']}"
    page = await asking.call("items", lambda: api.get(path, {"offset": start, "limit": size}))
    return list(page.get("items") or [])


async def upload_part(api: Api, lease_id: str, job_id: str, part: int, data: bytes, asking: Asking) -> None:
    """PUT one results part, then start its ingest. Each step is sent again while unanswered: the
    target is asked for again with its PUT, as a presigned URL can expire during a long wait, and
    ingest skips a part already ingested (``jobs/ingest.py``)."""

    async def put() -> None:
        target = await api.post(f"/api/worker/lease/{lease_id}/part", {"job_id": job_id, "part": part})
        await api.put(target, data)

    await asking.call("part", put)
    await asking.call("part complete", lambda: api.post(f"/api/worker/lease/{lease_id}/part/complete", {"job_id": job_id, "part": part}))


async def run_job(
    api: Api, lease_id: str, job: dict, work: Path, models: Models, part_size: int, progress: Progress, asking: Optional[Asking] = None
) -> dict:
    """All parts of one leased job; returns its report for ``done``."""
    asking = asking or Asking()
    total = job_size(job)
    failed_media: list[str] = []
    parts = 0
    start = 0
    while start < total:
        if progress.cancelled:
            break
        chunk = await part_items(api, lease_id, job, start, part_size, asking)
        if not chunk:
            break
        # A paged part can be shorter than part_size: the API ends it between two bursts (#531).
        start += len(chunk)
        fetched, failed = await download(api, chunk, work)
        if fetched:
            await load_models(job, models)
        # The part's model time, loading left out: what the GPU line of the bill is split by (#585).
        started = time.monotonic()
        records = await (infer_embed(fetched, job, models) if job.get("kind") == "embed" else infer_annotate(fetched, job, models, work))
        gpu_seconds = time.monotonic() - started if fetched else 0.0
        failed_media.extend(f["media_id"] for f in failed)
        parts += 1
        from app.services.inference_cache import encode_part

        data = encode_part(part_header(lease_id, job, parts, gpu_seconds), records + failed)
        await upload_part(api, lease_id, job["job_id"], parts, data, asking)
        progress.done += len(chunk)
        for f in fetched:
            for p in work.glob(f"{f['media_id']}*"):
                p.unlink(missing_ok=True)
        logger.info(
            "batch_part_uploaded",
            lease_id=lease_id,
            job_id=job["job_id"],
            part=parts,
            photos=len(chunk),
            failed=len(failed),
            gpu_seconds=round(gpu_seconds, 3),
        )
    return {"job_id": job["job_id"], "parts_total": parts, "failed_media": failed_media}


async def run_lease(api: Api, manifest: dict, work: Path, models: Models, asking: Asking) -> None:
    lease_id = manifest["lease_id"]
    progress = Progress(total=sum(job_size(j) for j in manifest.get("jobs") or []))
    beat = asyncio.create_task(_heartbeats(api, lease_id, float(manifest.get("heartbeat_seconds") or 300), progress))
    try:
        reports = [
            await run_job(api, lease_id, job, work, models, int(manifest.get("part_max_photos") or 40), progress, asking)
            for job in manifest.get("jobs") or []
        ]
        # A done sent again finds its jobs recorded (domain/batch_lease.finish).
        if not progress.cancelled:
            await asking.call("done", lambda: api.post(f"/api/worker/lease/{lease_id}/done", {"jobs": reports}))
    finally:
        beat.cancel()


def job_deadline() -> Optional[datetime]:
    """When Slurm stops this job, from ``WW_JOB_DEADLINE`` (ISO 8601 with an offset); None when not known."""
    raw = os.environ.get("WW_JOB_DEADLINE", "").strip()
    if not raw:
        return None
    try:
        deadline = datetime.fromisoformat(raw)
    except ValueError:
        deadline = None
    if deadline is None or deadline.tzinfo is None:
        logger.warning("batch_deadline_unreadable", value=raw)
        return None
    return deadline


async def run(api: Api, work: Path, models: Optional[Models] = None, max_leases: int = 0) -> int:
    """Lease and run until the API has nothing left (or ``max_leases``); returns the leases run."""
    models = models or default_models()
    work.mkdir(parents=True, exist_ok=True)
    request: dict[str, Any] = {"slurm_job_id": os.environ.get("SLURM_JOB_ID", ""), "paged": True}
    deadline = job_deadline()
    if deadline is not None:
        request["deadline"] = deadline.isoformat()  # an older API ignores it
    asking = Asking(deadline)
    leases = 0
    while not max_leases or leases < max_leases:
        lease_id = None
        try:
            manifest = await asking.call("lease", lambda: api.post("/api/worker/lease", request))
            if not manifest.get("lease_id"):
                # A job this one ran is still being ingested, and queues its grouping once finalised
                # (#572), or the API's database did not answer (#628): ask again when the API says.
                # A null without it means nothing more can come before the deadline, naming any
                # grouping left to the next run as it could not end before then (#629).
                if not manifest.get("retry_after_seconds"):
                    if manifest.get("grouping_at_next_run"):
                        deadline_text = deadline.isoformat() if deadline else None
                        logger.info("batch_grouping_at_next_run", jobs=manifest["grouping_at_next_run"], deadline=deadline_text)
                    break
                event = "batch_awaiting_grouping" if manifest.get("awaiting") else "batch_lease_ask_again"
                logger.info(event, jobs=manifest.get("awaiting"), retry_after_seconds=manifest["retry_after_seconds"])
                await asking.wait(manifest["retry_after_seconds"])
                continue
            lease_id = manifest["lease_id"]
            logger.info("batch_lease_taken", lease_id=lease_id, jobs=len(manifest.get("jobs") or []))
            await run_lease(api, manifest, work, models, asking)
        except OutOfTime:
            # A lease still held expires with no heartbeat, and the reaper requeues its jobs.
            logger.warning("batch_out_of_time", deadline=deadline.isoformat() if deadline else None, lease_left_to_expire=lease_id)
            break
        leases += 1
    logger.info("batch_infer_done", leases=leases)
    return leases


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Lease work from the API, run the models, upload results parts.")
    parser.add_argument("--api", required=True, help="API base URL, e.g. https://<id>.execute-api.ap-southeast-6.amazonaws.com")
    parser.add_argument("--token-file", required=True, help="File holding the environment's lease token (mode 600)")
    parser.add_argument("--work", required=True, help="Scratch directory for the photos (nobackup)")
    parser.add_argument("--max-leases", type=int, default=0, help="Stop after this many leases (0: until none is left)")
    args = parser.parse_args(argv)
    configure_logging()
    token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()

    async def _go() -> int:
        api = Api(args.api.rstrip("/"), token)
        try:
            return await run(api, Path(args.work), max_leases=args.max_leases)
        finally:
            await api.aclose()

    asyncio.run(_go())
    return 0


if __name__ == "__main__":
    sys.exit(main())
