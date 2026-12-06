# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Localisation recovery (#165): a species for the photos the detector did not box.

When SpeciesNet boxes no animal on a photo, the animal-crop step still crops it: from Gemini's
box (``generate_observation_crops`` crops every AI animal row with a box), or, with
``FF_MOTION_ROI_FALLBACK_ENABLED``, from the burst's motion ROI. The step records how each
photo's animal was localised as the ``crop_method`` signal (``media_evidence``, source
``crop``): ``detector``, ``vlm_bbox`` or ``motion_roi`` (:func:`crop_method_of`).

The species classifier never sees those crops in the pipeline: on AWS it runs in the REANNZ
annotate batch, before ingest makes them, and the per-crop path classifies SpeciesNet's crops
only. So once the consensus says animal, :func:`classify_recovered_crops` classifies the crop of
each such photo that the embedding takes (``wildlife_brain._fetch_crops``) and writes the
classifier's species row, replacing its own earlier row there. On AWS it runs in the embed job's
finalise, from the labels the embed lease computed for the photos it marked ``classify``
(``batch_lease._embed_work``); in process it runs after the pipeline, before the embedding
(``jobs.definitions.auto_annotate_deployments``). Both read the same photos
(:func:`recovered_media_ids`) and write the same rows.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from datetime import datetime, timezone
from typing import Iterable, Optional

import structlog

from app.services.db_utils import read_all

logger = structlog.get_logger()

CROP_METHOD_SIGNAL = "crop_method"
CROP_METHOD_SOURCE = "crop"
DETECTOR, VLM_BBOX, MOTION_ROI = "detector", "vlm_bbox", "motion_roi"
# The methods whose crop no classifier saw in the pipeline.
RECOVERED = (VLM_BBOX, MOTION_ROI)


def crop_method_of(rows: list[dict], motion_cropped: bool) -> Optional[str]:
    """How a photo's animal was localised, from its AI animal rows (pure).

    ``detector`` when a SpeciesNet row has a box, else ``vlm_bbox`` when a Gemini row has one,
    else ``motion_roi`` when the motion ROI cropped the photo, else None. The rows are told
    apart by ``source_model_version``: SpeciesNet's starts ``speciesnet``, Gemini's is its model
    id, ``gemini-...``. A classifier's row is neither, so a species row with a box never
    changes the method on a later run.
    """
    from app.domain.pipeline import bbox_of

    versions = [str(r.get("source_model_version") or "") for r in rows if bbox_of(r) is not None]
    if any(v.startswith("speciesnet") for v in versions):
        return DETECTOR
    if any(v.startswith("gemini") for v in versions):
        return VLM_BBOX
    return MOTION_ROI if motion_cropped else None


def record_crop_methods(
    svc, media_ids: list[str], deployment_id: str, motion_ids: Iterable[str], *, source_version: str, run_id: Optional[str] = None
) -> int:
    """Write each photo's ``crop_method`` (one upsert per photo, so a re-run replaces it). Blocking.

    A photo with no crop gets no row. Returns the rows written (0 without the table).
    """
    from app.domain.pipeline import read_by_media
    from app.services.media_evidence import signal_rows, write_signals

    motion = set(motion_ids)
    rows = read_by_media(
        media_ids,
        lambda ids: (
            svc.table("observations")
            .select("id, media_id, source_model_version, bbox_x, bbox_y, bbox_w, bbox_h")
            .in_("media_id", ids)
            .eq("source_type", "ai")
            .eq("observation_type", "animal")
            .not_.is_("bbox_x", "null")
            .order("id")
        ),
    )
    by_media: dict[str, list[dict]] = {}
    for r in rows:
        by_media.setdefault(r["media_id"], []).append(r)
    computed_at = datetime.now(timezone.utc).isoformat()
    evidence: list[dict] = []
    for media_id in media_ids:
        method = crop_method_of(by_media.get(media_id, []), media_id in motion)
        evidence.extend(
            signal_rows(
                media_id,
                deployment_id,
                {CROP_METHOD_SIGNAL: method},
                source=CROP_METHOD_SOURCE,
                source_version=source_version,
                computed_at=computed_at,
                run_id=run_id,
            )
        )
    return write_signals(svc, evidence, deployment_id)


def recovered_media_ids(svc, deployment_id: str) -> set[str]:
    """The deployment's photos to classify: ``crop_method`` ``vlm_bbox`` or ``motion_roi`` (the
    latest row wins) and a live consensus row that says animal. Empty without the table. Blocking."""
    from app.domain.pipeline import read_by_media
    from app.services.media_evidence import table_available

    if not table_available(svc):
        return set()
    latest: dict[str, tuple[str, str]] = {}
    for r in read_all(
        lambda: (
            svc.table("media_evidence")
            .select("id, media_id, value_text, computed_at")
            .eq("deployment_id", deployment_id)
            .eq("signal", CROP_METHOD_SIGNAL)
            .eq("source", CROP_METHOD_SOURCE)
            .order("id")
        )
    ):
        stamp = str(r.get("computed_at") or "")
        if r["media_id"] not in latest or stamp > latest[r["media_id"]][0]:
            latest[r["media_id"]] = (stamp, str(r.get("value_text") or ""))
    candidates = sorted(m for m, (_stamp, method) in latest.items() if method in RECOVERED)
    if not candidates:
        return set()
    consensus = read_by_media(
        candidates,
        lambda ids: (
            svc.table("observations")
            .select("id, media_id")
            .in_("media_id", ids)
            .eq("source_type", "consensus")
            .eq("observation_type", "animal")
            .is_("deleted_at", "null")
            .order("id")
        ),
    )
    return {r["media_id"] for r in consensus}


async def classify_recovered_crops(deployment_id: str) -> int:
    """Classify the recovered photos' crops and write the classifier's species rows; returns rows written.

    The crops are those the embedding takes (``_fetch_crops``: the hero crop, or a person's box
    where label checks put one), so the embed lease and this read the same bytes. With a results
    part active (the embed job's finalise on AWS) the labels come from it, keyed by media id
    with no box, and only the photos it has a label for are classified; otherwise the classifier
    runs here. Each row is ``build_bioclip_observations``'s, with no box, and this classifier's
    earlier rows on the photo are replaced; a photo a person has ruled on is left alone.
    Nothing happens with ``FF_BIOCLIP_ENABLED`` off.
    """
    from app.config import settings
    from app.domain.classifiers import resolve_classifier, resolve_classifier_name
    from app.domain.pipeline import bioclip_min_score, build_bioclip_observations, delete_superseded_ai_observations, without_human_verdicts
    from app.domain.wildlife_brain import _fetch_crops, _resolve_crops_concurrent
    from app.services import inference_cache
    from app.services.supabase_client import create_service_client

    if not settings.FF_BIOCLIP_ENABLED:
        return 0
    svc = create_service_client()
    wanted = await asyncio.to_thread(recovered_media_ids, svc, deployment_id)
    if not wanted:
        return 0
    crops = [c for c in await _fetch_crops(deployment_id) if c["id"] in wanted]
    part = inference_cache.active()
    if part is not None:
        crops = [c for c in crops if (c["id"], None) in part.bioclip]
    if not crops:
        return 0

    config: dict = {}
    classifier = resolve_classifier(resolve_classifier_name(config))
    model_version = classifier.version
    tmpdir = tempfile.mkdtemp(prefix="crop_recovery_")
    try:
        path_to_media: dict[str, str] = {}
        if part is not None:
            # The cluster classified these crops already: no download, the path only names the photo.
            path_to_media = {os.path.join(tmpdir, f"{c['id']}.jpg"): c["id"] for c in crops}
            predictions = await classifier.classify(list(path_to_media), config, keys=[(mid, None) for mid in path_to_media.values()])
        else:
            for media_id, _dep, data in await _resolve_crops_concurrent(crops):
                path = os.path.join(tmpdir, f"{media_id}.jpg")
                await asyncio.to_thread(_write, path, data)
                path_to_media[path] = media_id
            predictions = await classifier.classify(list(path_to_media), config) if path_to_media else []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    timestamp = datetime.now(timezone.utc).isoformat()
    min_score = bioclip_min_score(config)
    rows: list[dict] = []
    for pred in predictions:
        media_id = path_to_media.get(pred.filepath)
        if media_id:
            rows.extend(build_bioclip_observations({"id": media_id}, deployment_id, pred, model_version, timestamp, min_score))

    def _persist() -> int:
        keep, held = without_human_verdicts(svc, rows, model_version, False)
        delete_superseded_ai_observations(svc, {r["media_id"] for r in rows} - held, model_version)
        for i in range(0, len(keep), 50):
            svc.table("observations").insert(keep[i : i + 50]).execute()
        return len(keep)

    written = await asyncio.to_thread(_persist) if rows else 0
    logger.info(
        "crop_recovery_classified",
        deployment_id=deployment_id,
        classifier=classifier.name,
        recovered=len(wanted),
        classified=len(predictions),
        observations_created=written,
        from_cluster=part is not None,
    )
    return written


async def recover_species(deployment_id: str) -> None:
    """:func:`classify_recovered_crops`, best-effort: a failure is logged and never raised, as the
    embedding and the notifications beside it are."""
    try:
        await classify_recovered_crops(deployment_id)
    except Exception as exc:  # noqa: BLE001 - never fails the run or the embed job it follows
        logger.warning("crop_recovery_failed", deployment_id=deployment_id, error=str(exc))


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
