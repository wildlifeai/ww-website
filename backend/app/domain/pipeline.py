# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pluggable AI inference pipeline framework — pure domain logic.

Defines the PipelineStep abstract base class and the concrete steps that run in
production: media preparation (thumbnails/previews), the SpeciesNet ensemble
(detection + species classification, including blank-frame handling), and animal
cropping for DINOv3. Steps are composable and run sequentially.

No HTTP or FastAPI imports — this module runs in the domain layer.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import time
import uuid
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import structlog

from app.domain.gpu_usage import insert_run
from app.schemas.pipeline import (
    PipelineRunResult,
    PipelineStepResult,
    PipelineStepType,
)
from app.services import inference_cache
from app.services.bioclip_service import BIOCLIP_VERSION
from app.services.db_utils import read_all, read_all_by_key, rows_of
from app.services.speciesnet_service import SPECIESNET_VERSION, taxon_name
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

# Steps that run a model on the GPU (SpeciesNet's detector and classifier, BioCLIP). The others
# run on the CPU or call an API; on AWS the REANNZ batch runs only the models (inference_cache).
GPU_MODEL_STEPS = frozenset({PipelineStepType.SPECIESNET, PipelineStepType.BIOCLIP})


# ── Cloud-model registry IDs ─────────────────────────────────────────
# annotation_runs.chk_annotation_run_provenance requires every ai_inference run to
# cite a model_id (FK → ai_models). The cloud models below have no uploaded artifact,
# so they are seeded as stable system rows (see ww-backend cloud-model seed). These
# UUIDs MUST match those rows. The run's model_id is the primary model among the steps
# that ran, in this priority order.
CLOUD_MODEL_IDS: dict[PipelineStepType, str] = {
    PipelineStepType.SPECIESNET: "a0000000-0000-4000-8000-000000000001",
    PipelineStepType.BIOCLIP: "a0000000-0000-4000-8000-000000000002",
}


def _resolve_run_model_id(steps: list[PipelineStepType]) -> Optional[str]:
    """Pick the primary model for the annotation_runs provenance row (SpeciesNet > BioCLIP)."""
    for step_type in (PipelineStepType.SPECIESNET, PipelineStepType.BIOCLIP):
        if step_type in steps and step_type in CLOUD_MODEL_IDS:
            return CLOUD_MODEL_IDS[step_type]
    return None


# ── Abstract Pipeline Step ───────────────────────────────────────────


class PipelineStep(ABC):
    """Base class for all pipeline inference steps.

    Each step receives a list of media dicts (id, deployment_id, file_path, etc.)
    and produces observation rows which are inserted into the database.
    """

    step_type: PipelineStepType
    model_version: Optional[str] = None
    # Optional ``(done, total)`` callback, set by run_pipeline when its caller asks for progress
    # within a step. A step that reports none leaves the bar where on_step put it.
    on_progress: Optional[Callable[[int, int], Awaitable[None]]] = None

    @abstractmethod
    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        """Execute the pipeline step on a batch of media.

        Args:
            media: List of media dicts from Supabase (id, file_path, etc.).
            deployment_id: UUID of the deployment being processed.
            config: Step-specific configuration overrides.

        Returns:
            PipelineStepResult summarising what was created/updated.
        """
        ...


# ── Media Preparation Step (thumbnails + previews) ───────────────────

# Photos prepared at once: each is a download of the original, a resize and two uploads, mostly waiting
# on the network, and a few at a time stays well inside the container's 2 GiB.
PREP_CONCURRENCY = 4


def newest_first(media: list[dict]) -> list[dict]:
    """``media`` by ``timestamp``, newest first and undated last, without reordering the input."""
    dated = sorted((m for m in media if m.get("timestamp")), key=lambda m: m["timestamp"], reverse=True)
    return dated + [m for m in media if not m.get("timestamp")]


class MediaPreparationStep(PipelineStep):
    """Generate thumbnail + preview renditions into media_assets (``services/storage.upload_rendition``).

    Runs before SpeciesNet so the UI grid and (later) crops have CDN URLs and
    never read the originals on the hot path. Creates no observations.

    Photos are prepared newest first, the Review grid's default order, so the top of its
    first page fills first, and up to ``PREP_CONCURRENCY`` at a time (#286).

    A photo whose ``media_assets`` already holds its thumbnail and preview keeps them unless the
    run is forced (#641): a REANNZ results part's ingest runs this step on photos whose upload
    made them. Rows without the embedded ``media_assets`` (a batch's new rows) are all prepared.

    With ``FF_IMAGE_QUALITY_ENABLED`` each photo it prepares has its image quality measured from
    the original already in memory, and each photo it keeps the renditions of is measured from
    its original when it has no quality row yet. The rows go to ``media_evidence``, source
    ``quality`` (#164). The upload calls this step with about 10 photos from one or more
    deployments, so each row takes its photo's own deployment.
    """

    step_type = PipelineStepType.MEDIA_PREP
    model_version = "media-prep-v1"

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        from app.config import settings
        from app.domain.media_registry import _PROGRESS_EVERY, has_renditions, is_permission_error, prepare_media_assets_with_retry

        start = time.monotonic()
        todo = media if config.get("force") else [m for m in media if not has_renditions(m)]
        reports: Optional[dict[str, Any]] = {} if settings.FF_IMAGE_QUALITY_ENABLED else None
        pending = iter(newest_first(todo))
        total = len(todo)
        taken = done = errors = 0
        refused = False

        async def _worker() -> None:
            nonlocal taken, done, errors, refused
            # One shared iterator, so each photo goes to exactly one worker, and none starts a
            # new photo once the database has refused one.
            while not refused and (m := next(pending, None)) is not None:
                taken += 1
                try:
                    await prepare_media_assets_with_retry(m, reports=reports)
                except Exception as exc:
                    if is_permission_error(exc):
                        # Every remaining photo would be refused the same way; say so once and stop.
                        if not refused:
                            logger.error("media_prep_refused", deployment_id=deployment_id, media_id=m.get("id"), error=str(exc))
                        refused = True
                        errors += 1
                        return
                    logger.warning("media_prep_error", media_id=m.get("id"), error=str(exc))
                    errors += 1
                if refused:
                    return
                done += 1
                if self.on_progress is not None and (done % _PROGRESS_EVERY == 0 or done == total):
                    await self.on_progress(done, total)

        await asyncio.gather(*(_worker() for _ in range(min(PREP_CONCURRENCY, total))))
        if refused:
            errors += total - taken  # the photos never started count as failed, as before
        if reports is not None:
            await self._record_quality(media, todo, reports, deployment_id)

        skipped = len(media) - total
        if skipped:
            logger.info("media_prep_skipped_existing", deployment_id=deployment_id, skipped=skipped, prepared=total)
        return PipelineStepResult(
            step=self.step_type,
            media_processed=total,
            errors=errors,
            duration_seconds=round(time.monotonic() - start, 2),
            model_version=self.model_version,
            counts={"skipped_existing": skipped} if skipped else {},
        )

    async def _record_quality(self, media: list[dict], todo: list[dict], reports: dict[str, Any], deployment_id: str) -> None:
        """Measure the kept photos with no quality row, then write every report (#164); best-effort, as the other steps' signals."""
        from collections import Counter

        from app.domain.image_quality import QUALITY_VERSION, quality_signals
        from app.domain.media_registry import measure_quality
        from app.services.media_evidence import media_with_signal, signal_rows, table_available, write_signals

        try:
            svc = create_service_client()
            if not await asyncio.to_thread(table_available, svc):
                return
            prepared = {m["id"] for m in todo}
            kept = [m for m in media if m["id"] not in prepared]
            have = await asyncio.to_thread(media_with_signal, svc, [m["id"] for m in kept], "quality_class", "quality") if kept else set()
            unmeasured = iter([m for m in kept if m["id"] not in have])

            async def _worker() -> None:
                while (m := next(unmeasured, None)) is not None:
                    try:
                        report = await measure_quality(m)
                    except Exception as exc:
                        logger.warning("media_quality_error", media_id=m.get("id"), error=str(exc))
                        continue
                    if report is not None:
                        reports[m["id"]] = report

            await asyncio.gather(*(_worker() for _ in range(PREP_CONCURRENCY)))
            computed_at = datetime.now(timezone.utc).isoformat()
            run_id = str(uuid.uuid4())
            deployment_of = {m["id"]: m.get("deployment_id") or deployment_id for m in media}
            rows = [
                row
                for media_id, report in reports.items()
                for row in signal_rows(
                    media_id,
                    deployment_of[media_id],
                    quality_signals(report),
                    source="quality",
                    source_version=QUALITY_VERSION,
                    computed_at=computed_at,
                    run_id=run_id,
                )
            ]
            written = await asyncio.to_thread(write_signals, svc, rows, deployment_id)
            classes = dict(Counter(r.quality_class for r in reports.values()))
            logger.info("media_quality_written", deployment_id=deployment_id, measured=len(reports), rows=written, classes=classes)
        except Exception as exc:  # the renditions are already in; a quality row is not worth failing the step
            logger.warning("media_quality_write_failed", deployment_id=deployment_id, error=str(exc))


# ── Animal Crop Step (DINOv3 input) ──────────────────────────────────


def bbox_of(row: dict) -> Optional[tuple[float, float, float, float]]:
    """An observation's box as ``(x, y, w, h)``, or None when it has none (``chk_bbox_complete``)."""
    values = (row.get("bbox_x"), row.get("bbox_y"), row.get("bbox_w"), row.get("bbox_h"))
    return None if any(v is None for v in values) else tuple(float(v) for v in values)  # type: ignore[return-value]


def hero_detection(rows: list[dict]) -> Optional[dict]:
    """The observation whose crop becomes the photo's hero ``animal_crop_url``: the most
    confident one with a box, the first of equals. ``generate_observation_crops`` orders the
    crops by it, and the BioCLIP step names the hero crop by its box for the REANNZ batch."""
    boxed = [r for r in rows if bbox_of(r) is not None]
    return max(boxed, key=lambda r: float(r.get("confidence") or 0.0)) if boxed else None


ANIMAL_CROP_VERSION = "animal-crop-v1"


class AnimalCropStep(PipelineStep):
    """Crop every AI animal detection on each frame.

    Writes one crop per observation to observations.crop_url and points the
    media's hero media_assets.animal_crop_url at the highest-confidence crop.
    Runs after SpeciesNet (needs the detection bboxes it wrote). Creates no
    observations; produces the crop DINOv3 consumes in Phase 5. Records how
    each cropped photo's animal was localised, the ``crop_method`` signal
    (``domain/crop_recovery.py``, #165).
    """

    step_type = PipelineStepType.ANIMAL_CROP
    model_version = ANIMAL_CROP_VERSION

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        from app.config import settings
        from app.domain.crop_recovery import record_crop_methods
        from app.domain.media_registry import generate_motion_roi_crops, generate_observation_crops

        start = time.monotonic()
        errors = 0
        cropped_ids: set[str] = set()
        motion_ids: list[str] = []
        for m in media:
            try:
                if await generate_observation_crops(m["id"]):
                    cropped_ids.add(m["id"])
            except Exception as exc:
                logger.warning("animal_crop_error", media_id=m.get("id"), error=str(exc))
                errors += 1

        # SpeciesNet-free fallback: for frames with no detection crop, crop the motion ROI
        # across each burst so DINOv3 still gets an animal region (e.g. on the lean dev-cloud
        # image where SpeciesNet can't load). Gated, off by default.
        if settings.FF_MOTION_ROI_FALLBACK_ENABLED and len(cropped_ids) < len(media):
            try:
                motion_ids = await generate_motion_roi_crops(
                    deployment_id,
                    media,
                    skip_media_ids=cropped_ids,
                    burst_gap_seconds=settings.BURST_GAP_SECONDS,
                )
            except Exception as exc:
                logger.warning("motion_roi_fallback_error", deployment_id=deployment_id, error=str(exc))

        try:
            svc = create_service_client()
            await asyncio.to_thread(
                record_crop_methods,
                svc,
                [m["id"] for m in media],
                deployment_id,
                motion_ids,
                source_version=ANIMAL_CROP_VERSION,
                run_id=str(uuid.uuid4()),
            )
        except Exception as exc:  # best-effort, as the other steps' signals; the crops are already in
            logger.warning("crop_method_write_failed", deployment_id=deployment_id, error=str(exc))

        return PipelineStepResult(
            step=self.step_type,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(time.monotonic() - start, 2),
            model_version=self.model_version,
        )


# ── Gemini Presence Step (VLM animal-present verdict) ────────────────

# Verdict rows written per insert as the calls answer, so an ingest the cpu function stops
# keeps the verdicts already paid for, and its next try skips them (#531).
GEMINI_WRITE_EVERY = 10


def build_gemini_presence_observation(
    media: dict,
    deployment_id: str,
    verdict,  # services.gemini_presence.PresenceVerdict (duck-typed)
    model: str,
    timestamp: str,
) -> dict:
    """Map one Gemini presence verdict to a CamtrapDP observation row (pure).

    Column names and CHECK constraints verified against ww-backend
    ``supabase/schemas/public/tables/35_observations.sql`` (2026-09-26):
    ``observation_type`` in (animal, human, vehicle, blank, unknown); ``ai_origin``
    in (edge, cloud); ``source_type`` in (ai, human, imported, consensus);
    ``review_status`` in (unreviewed, ai_reviewed, ...); ``classification_method``
    in (human, machine); ``confidence`` 0-1; bbox is a complete quad on 0-1 or
    absent (``chk_bbox_complete``). ``source_model_version`` and ``classified_by``
    carry the Gemini model id, which is how the row is told apart from
    SpeciesNet's and how a re-run finds it (idempotence).

    ``confidence`` is the model's own number on a v1 answer (the default prompt)
    and the computed one on v2 and v3; it is never used in a decision.
    ``observation_comments`` carries the v2/v3 structured fields as
    ``visibility=..; size=..; location=..; conditions=.. | description``
    (``services.gemini_presence.format_verdict_comment``) until the
    media_evidence table exists; a v1 answer keeps the bare description, which
    evidence fusion reads as "no visibility label" and scores as a plain yes/no.
    """
    from app.services.gemini_presence import format_verdict_comment

    row = {
        "id": str(uuid.uuid4()),
        "deployment_id": deployment_id,
        "media_id": media["id"],
        "observation_level": "media",
        "observation_type": "animal" if verdict.has_animal else "blank",
        "classifier_category": "animal" if verdict.has_animal else "blank",
        "source_type": "ai",
        "ai_origin": "cloud",
        "source_model_version": model,
        "review_status": "ai_reviewed",
        "classification_method": "machine",
        "classified_by": model,
        "classification_timestamp": timestamp,
    }
    if getattr(verdict, "confidence", None) is not None:
        row["confidence"] = round(min(1.0, max(0.0, float(verdict.confidence))), 4)
    if getattr(verdict, "prompt_version", "v1") != "v1":
        row["observation_comments"] = format_verdict_comment(verdict)[:500]
    elif verdict.description:
        row["observation_comments"] = verdict.description[:500]
    if verdict.has_animal and verdict.bbox is not None:
        x, y, w, h = verdict.bbox
        if all(0.0 <= v <= 1.0 for v in (x, y, w, h)) and w > 0 and h > 0:
            row.update(bbox_x=x, bbox_y=y, bbox_w=w, bbox_h=h)
    return row


def chunk_bursts(bursts: list[list[dict]], max_cells: int) -> list[list[dict]]:
    """Split each burst into contact-sheet-sized groups of at most ``max_cells`` frames (pure)."""
    return [burst[i : i + max_cells] for burst in bursts for i in range(0, len(burst), max_cells)]


def gemini_evidence_signals(verdict) -> dict[str, Any]:
    """The media_evidence signals one Gemini verdict contributes (pure; report section 8).

    ``gemini_presence`` is ``has_animal`` as 0/1; the visibility-weighted fusion
    input is derived later by ``burst_evidence``. A v1 verdict has no labels and
    contributes ``gemini_presence`` only; v3 adds visibility, and only v2 asks
    for a size.
    """
    from app.services.gemini_presence import SIZE_VALUE, VISIBILITY_VALUE

    signals: dict[str, Any] = {"gemini_presence": 1.0 if verdict.has_animal else 0.0}
    if verdict.prompt_version != "v1":
        signals["gemini_visibility"] = (VISIBILITY_VALUE.get(verdict.animal_visibility, 0.0), verdict.animal_visibility)
    if verdict.prompt_version == "v2":
        signals["gemini_size"] = (SIZE_VALUE.get(verdict.animal_size, 0.0), verdict.animal_size)
    return signals


class GeminiPresenceStep(PipelineStep):
    """Ask Gemini whether each frame contains an animal; one observation row per frame.

    Runs before SpeciesNet on EVERY frame of the batch and writes its own
    ``animal``/``blank`` row tagged with the Gemini model id. It never touches
    SpeciesNet's rows: for now the two run side by side so
    ``scripts/eval_presence.py`` can compare their recall on labelled frames.
    Gated on ``FF_GEMINI_PRESENCE_ENABLED`` and a non-empty ``GEMINI_API_KEY``
    (both must be set wherever the pipeline runs). Idempotent: a media row that already
    has an observation for this model is skipped.

    The ``single`` and ``contact_sheet`` calls run ``GEMINI_PRESENCE_CONCURRENCY`` at a
    time, each with its own quota and 5xx backoff, and their rows are written every
    :data:`GEMINI_WRITE_EVERY` verdicts as they answer, so a run that stops part way keeps
    what it has paid for (#531). ``batch`` is one Batch API job, written when it ends.

    Under a deadline (``services/deadline.py``: a Lambda invocation's) the ``single`` and
    ``contact_sheet`` calls stop ``GEMINI_PRESENCE_RESERVE_SECONDS`` before it: no call or
    retry starts after that, a call in flight ends by it, and the photos left unasked are
    logged (``gemini_presence_stopped_for_deadline``) and counted (``counts["photos_unasked"]``),
    so the steps after this one finish and a results part's ingest completes instead of being cut
    off (#531). The ingest records them, and the job's finalise has them asked again
    (``jobs/gemini_followup.py``, #721). ``batch`` waits for its Batch API job whatever the
    invocation has left, so under a deadline the step asks ``single`` instead.

    Config overrides: ``gemini_model``, ``gemini_variant`` (single |
    contact_sheet | batch), ``gemini_prompt_version`` (default
    ``gemini_presence.PROMPT_VERSION``, v1), ``gemini_thinking_level``,
    ``gemini_batch_max_wait_seconds``.
    """

    step_type = PipelineStepType.GEMINI_PRESENCE
    model_version = None  # the Gemini model id, resolved at run time

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        from app.config import settings
        from app.domain.burst_evidence import group_bursts
        from app.domain.media_resolver import MediaRef, resolve_media
        from app.services import deadline
        from app.services import gemini_presence as gp
        from app.services.media_evidence import signal_rows, write_signals

        start = time.monotonic()
        model = config.get("gemini_model") or settings.GEMINI_PRESENCE_MODEL
        variant = config.get("gemini_variant") or settings.GEMINI_PRESENCE_VARIANT
        self.model_version = model
        if not settings.FF_GEMINI_PRESENCE_ENABLED or not gp.is_enabled():
            logger.info("gemini_presence_step_skipped_disabled", deployment_id=deployment_id)
            return PipelineStepResult(step=self.step_type, media_processed=0, model_version=model)
        if variant not in gp.VARIANTS:
            raise ValueError(f"GEMINI_PRESENCE_VARIANT must be one of {gp.VARIANTS}, got {variant!r}")
        if variant == "batch" and deadline.at() is not None:
            # A Batch API job waits up to gemini_batch_max_wait_seconds whatever the invocation has
            # left, so under a deadline the photos are asked one call each, which stop in time (#721).
            logger.warning("gemini_presence_batch_refused_under_deadline", deployment_id=deployment_id, variant="single")
            variant = "single"
        prompt_version = config.get("gemini_prompt_version") or gp.PROMPT_VERSION
        if prompt_version not in gp.PROMPT_VERSIONS:
            raise ValueError(f"gemini_prompt_version must be one of {gp.PROMPT_VERSIONS}, got {prompt_version!r}")

        svc = create_service_client()
        media_ids = [m["id"] for m in media]

        def _already_done() -> set[str]:
            rows = read_by_media(
                media_ids, lambda ids: svc.table("observations").select("media_id").in_("media_id", ids).eq("source_model_version", model).order("id")
            )
            return {r["media_id"] for r in rows}

        done = await asyncio.to_thread(_already_done)
        todo = [m for m in media if m["id"] not in done]

        errors = 0
        # Calls (and the reads before them) in flight at once; 1 is one at a time.
        concurrency = max(1, settings.GEMINI_PRESENCE_CONCURRENCY)
        reads = asyncio.Semaphore(concurrency)
        frames: dict[str, bytes] = {}

        async def _read(m: dict) -> None:
            nonlocal errors
            async with reads:
                try:
                    resolved = await resolve_media(m["file_path"], size="full", media=MediaRef.of(m))
                except Exception as exc:
                    logger.warning("gemini_presence_resolve_error", media_id=m.get("id"), error=str(exc))
                    errors += 1
                    return
            if not resolved:
                errors += 1
                return
            frames[m["id"]] = resolved[0]

        await asyncio.gather(*(_read(m) for m in todo))
        resolvable = [m for m in todo if m["id"] in frames]

        # One call per frame, or one per burst chunk for the contact sheet (the same
        # bursts evidence fusion and the motion-ROI crop see).
        if variant == "contact_sheet":
            groups = chunk_bursts(group_bursts(resolvable, settings.BURST_GAP_SECONDS), gp.SHEET_MAX_CELLS)
        else:
            groups = [[m] for m in resolvable]

        thinking_level = config.get("gemini_thinking_level")
        timestamp = datetime.now(timezone.utc).isoformat()
        run_id = str(uuid.uuid4())
        observations_created = evidence_written = 0
        input_tokens = output_tokens = 0
        total_cost = 0.0
        # (group index, observation rows, evidence rows) answered but not yet written.
        pending: list[tuple[int, list[dict], list[dict]]] = []
        # Under a deadline (a Lambda invocation's) no call or retry starts after this, and a call
        # in flight ends by it, so the steps after this one and the writes finish in time (#531).
        ends = deadline.at()
        give_up_at = None if ends is None else ends - settings.GEMINI_PRESENCE_RESERVE_SECONDS
        unasked = 0  # photos left without a call because the deadline was near

        def _take(index: int, result) -> None:
            nonlocal errors, input_tokens, output_tokens, total_cost, unasked
            if result is None:  # not sent: the deadline was near
                unasked += len(groups[index])
                return
            input_tokens += result.usage.input_tokens
            output_tokens += result.usage.billed_output_tokens
            total_cost += result.cost_usd
            if result.error:
                errors += 1
            rows: list[dict] = []
            evidence: list[dict] = []
            for m, verdict in zip(groups[index], result.verdicts):
                if verdict is None:
                    continue
                rows.append(build_gemini_presence_observation(m, deployment_id, verdict, model, timestamp))
                evidence.extend(
                    signal_rows(
                        m["id"],
                        deployment_id,
                        gemini_evidence_signals(verdict),
                        source="gemini",
                        # model id plus prompt version, so a v2 answer adds rows beside v1 instead of replacing them
                        source_version=f"{model}:{getattr(verdict, 'prompt_version', 'v1')}",
                        computed_at=timestamp,
                        run_id=run_id,
                    )
                )
            pending.append((index, rows, evidence))

        def _persist(rows: list[dict], evidence: list[dict]) -> tuple[int, int]:
            keep, _held = without_human_verdicts(svc, rows, model, config.get("force", False))
            for i in range(0, len(keep), 50):
                svc.table("observations").insert(keep[i : i + 50]).execute()
            written = 0
            try:
                written = write_signals(svc, evidence, deployment_id)
            except Exception as exc:  # the observations are already in; evidence is best-effort
                logger.warning("gemini_presence_evidence_write_failed", error=str(exc))
            return len(keep), written

        async def _flush() -> None:
            nonlocal observations_created, evidence_written
            answered = sorted(pending, key=lambda p: p[0])
            pending.clear()
            rows = [r for _, part, _ in answered for r in part]
            if not rows:
                return
            created, written = await asyncio.to_thread(_persist, rows, [e for _, _, part in answered for e in part])
            observations_created += created
            evidence_written += written

        def _ask(index: int):
            if give_up_at is not None and deadline.now() >= give_up_at:
                return index, None
            payload = [frames[m["id"]] for m in groups[index]]
            try:
                return index, gp.presence(
                    payload, variant, model, thinking_level=thinking_level, prompt_version=prompt_version, give_up_at=give_up_at
                )
            except Exception as exc:  # one failed call must not sink the batch
                logger.warning("gemini_presence_call_error", model=model, error=str(exc))
                return index, gp.PresenceResult(
                    model=model, variant=variant, verdicts=[None] * len(payload), error=str(exc), prompt_version=prompt_version
                )

        async def _ask_all() -> None:
            if variant == "batch":
                results = await asyncio.to_thread(
                    gp.presence_batch,
                    [[frames[m["id"]] for m in g] for g in groups],
                    variant,
                    model,
                    thinking_level=thinking_level,
                    max_wait_seconds=float(config.get("gemini_batch_max_wait_seconds", gp.BATCH_MAX_WAIT_SECONDS)),
                    display_name=f"ww-presence-{deployment_id[:8]}",
                    prompt_version=prompt_version,
                )
                for index, result in enumerate(results):
                    _take(index, result)
                return
            # Each call keeps its own quota and 5xx backoff (gemini_presence._generate_with_backoff),
            # in its own thread, so one call waiting out a 429 does not hold up the others.
            loop = asyncio.get_running_loop()
            pool = ThreadPoolExecutor(max_workers=min(concurrency, len(groups)), thread_name_prefix="gemini-presence")

            def _in_context(index: int) -> Callable[[], Any]:
                """As asyncio.to_thread does, the call carries this task's context (the log's bound fields)."""
                context = contextvars.copy_context()
                return lambda: context.run(_ask, index)

            calls = [loop.run_in_executor(pool, _in_context(i)) for i in range(len(groups))]
            try:
                for answered in asyncio.as_completed(calls):
                    _take(*await answered)
                    if sum(len(rows) for _, rows, _ in pending) >= GEMINI_WRITE_EVERY:
                        await _flush()
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        try:
            if groups:
                await _ask_all()
            await _flush()
        finally:
            if pending:  # stopped by an error or a cancellation: keep the verdicts already paid for
                unwritten = sum(len(rows) for _, rows, _ in pending)
                try:
                    await _flush()
                except Exception as exc:
                    logger.warning("gemini_presence_flush_failed", rows=unwritten, error=str(exc))
        if unasked:
            logger.warning(
                "gemini_presence_stopped_for_deadline",
                deployment_id=deployment_id,
                photos_unasked=unasked,
                reserve_seconds=settings.GEMINI_PRESENCE_RESERVE_SECONDS,
            )

        duration = time.monotonic() - start
        logger.info(
            "gemini_presence_step_complete",
            deployment_id=deployment_id,
            model=model,
            variant=variant,
            prompt_version=prompt_version,
            media_processed=len(media),
            skipped_existing=len(done),
            calls=len(groups),
            photos_unasked=unasked,
            observations_created=observations_created,
            evidence_rows=evidence_written,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=round(total_cost, 6),
            errors=errors,
            duration_seconds=round(duration, 2),
        )
        return PipelineStepResult(
            step=self.step_type,
            observations_created=observations_created,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(duration, 2),
            model_version=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=round(total_cost, 6),
            counts={"evidence_rows": evidence_written, "photos_unasked": unasked},
        )


# ── Evidence Fusion Step (consensus verdict per frame) ───────────────

EVIDENCE_FUSION_VERSION = "evidence_fusion_v1"
BURSTS_VERSION = "bursts_v1"
MOTION_VERSION = "motion_v1"

_OBS_COLUMNS = (
    "id, media_id, observation_type, source_type, ai_origin, source_model_version, classified_by, "
    "confidence, classification_probability, classification_timestamp, observation_comments, scientific_name, vernacular_name"
)


def build_consensus_observation(
    media: dict,
    deployment_id: str,
    score: float,
    threshold: float,
    signals: dict[str, Any],
    timestamp: str,
    cutoffs: str = "",
) -> dict:
    """The consensus row for one media (pure; report section 7).

    Columns and CHECKs verified against ww-backend ``35_observations.sql``
    (2026-09-29): ``source_type`` in (ai, human, imported, consensus);
    ``ai_origin`` NULL allowed (``IS NULL OR IN (edge, cloud)``), and NULL is
    what a consensus row gets, so the key is left out; ``review_status``
    ``ai_reviewed`` (never ``consensus_approved``, which ``HUMAN_VERDICT_STATES``
    reads as a person's verdict); ``classification_method`` in (human, machine);
    ``observation_type`` in (animal, human, vehicle, blank, unknown);
    ``confidence`` on [0, 1]; ``observation_level`` in (media, event). No bbox,
    taxon, classifier_category or count: presence only in v1, the rest stays
    on the per-model rows. ``source_model_version`` is what
    ``delete_superseded_ai_observations`` keys on for the replace-not-append
    contract; ``classified_by`` carries the same value for readers.
    ``cutoffs`` (the run's SpeciesNet box cutoffs) ends the audit comment.
    """
    from app.domain.burst_evidence import audit_line, consensus_type

    return {
        "id": str(uuid.uuid4()),
        "deployment_id": deployment_id,
        "media_id": media["id"],
        "observation_level": "media",
        "observation_type": consensus_type(score, signals.get("speciesnet_type"), threshold),
        "source_type": "consensus",
        "source_model_version": EVIDENCE_FUSION_VERSION,
        "review_status": "ai_reviewed",
        "confidence": round(min(1.0, max(0.0, float(score))), 4),
        "classification_method": "machine",
        "classified_by": EVIDENCE_FUSION_VERSION,
        "classification_timestamp": timestamp,
        "observation_comments": audit_line(score, threshold, signals, EVIDENCE_FUSION_VERSION, cutoffs)[:500],
    }


def fusion_evidence_signals(signals: dict[str, Any], score: float, threshold: float) -> dict[str, dict[str, Any]]:
    """The media_evidence rows the fusion step writes, grouped by source (pure; report section 8).

    SpeciesNet and Gemini signals are written by their own steps; edge signals
    are derived here from the edge rows because edge reflection has no step.
    """
    from app.domain.burst_evidence import WEIGHTS_VERSION

    return {
        "bursts": {
            "burst_id": signals.get("burst_id"),
            "burst_index": signals.get("burst_index"),
            "burst_len": signals.get("burst_len"),
            "burst_animal_count": signals.get("burst_animal_count"),
            "neighbour_animal": signals.get("neighbour_animal"),
        },
        "motion": {"motion_frac": signals.get("motion_frac")},
        "edge": {
            "edge_presence": signals.get("edge_presence"),
            "edge_score": None if signals.get("edge_score") is None else (signals.get("edge_score"), signals.get("edge_label")),
        },
        "fusion": {
            "evidence_score": score,
            "evidence_threshold": threshold,
            "evidence_weights_version": WEIGHTS_VERSION,
        },
    }


class EvidenceFusionStep(PipelineStep):
    """One consensus observation per frame from every signal the batch already has.

    Runs last. Re-reads the batch's media (with ``exif_metadata`` for the
    sequence tag and the edge NN scores) and their live observation rows, reads
    ``speciesnet_max_conf`` from ``media_evidence`` when that table exists,
    groups the batch into trigger bursts (``domain.burst_evidence.group_bursts``),
    computes frame-to-frame motion within each burst, scores every frame
    (``evidence_score``, weights v1) and writes ``source_type='consensus'`` rows
    tagged ``EVIDENCE_FUSION_VERSION``. Idempotent through
    ``delete_superseded_ai_observations`` (replace-not-append, keyed on our own
    ``source_model_version``); no other writer's rows are touched. The signals
    behind each score go to ``media_evidence`` when the table exists.

    Gated on ``FF_EVIDENCE_FUSION_ENABLED`` (set wherever the pipeline runs). Config
    overrides: ``evidence_threshold``, ``burst_gap_seconds``,
    ``confidence_threshold`` (the SpeciesNet cutoff used for near_threshold).
    The audit comment ends with the run's SpeciesNet cutoffs (``DetectionCutoffs``).
    """

    step_type = PipelineStepType.EVIDENCE_FUSION
    model_version = EVIDENCE_FUSION_VERSION

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        import io

        from PIL import Image

        from app.config import settings
        from app.domain.burst_evidence import SUSPICIOUS_V1, band_of, burst_signals, evidence_score, group_bursts
        from app.domain.media_resolver import MediaRef, resolve_media
        from app.domain.motion_roi import compute_motion_fractions
        from app.services.media_evidence import read_signal, signal_rows, write_signals

        start = time.monotonic()
        if not settings.FF_EVIDENCE_FUSION_ENABLED:
            logger.info("evidence_fusion_step_skipped_disabled", deployment_id=deployment_id)
            return PipelineStepResult(step=self.step_type, media_processed=0, model_version=self.model_version)
        threshold = float(config.get("evidence_threshold", settings.EVIDENCE_FUSION_THRESHOLD))
        gap = float(config.get("burst_gap_seconds", settings.BURST_GAP_SECONDS))
        det_threshold = float(config.get("confidence_threshold", 0.2))
        cutoffs = f"det={det_threshold:.2f} {DetectionCutoffs.from_config(config).audit()}"
        svc = create_service_client()
        media_ids = [m["id"] for m in media]
        errors = 0

        def _load() -> tuple[list[dict], dict[str, list[dict]], dict[str, float]]:
            rows: list[dict] = []
            obs: dict[str, list[dict]] = {}
            for i in range(0, len(media_ids), 100):
                chunk = media_ids[i : i + 100]
                rows.extend(
                    rows_of(svc.table("media").select("id, deployment_id, file_path, file_name, timestamp, exif_metadata").in_("id", chunk).execute())
                )
                for o in rows_of(svc.table("observations").select(_OBS_COLUMNS).in_("media_id", chunk).is_("deleted_at", "null").execute()):
                    obs.setdefault(o["media_id"], []).append(o)
            max_conf = read_signal(svc, media_ids, "speciesnet_max_conf", source="speciesnet")
            return rows, obs, max_conf

        media_rows, obs_by_media, max_conf = await asyncio.to_thread(_load) if media_ids else ([], {}, {})
        bursts = group_bursts(media_rows, gap)

        async def _motion(burst: list[dict]) -> list[Optional[float]]:
            """Per-frame motion fractions; None throughout when the burst is a singleton or nothing else resolved."""
            nonlocal errors
            if len(burst) < 2:
                return [None] * len(burst)
            images: list[Optional[Image.Image]] = []
            for m in burst:
                try:
                    resolved = await resolve_media(m["file_path"], size="full", media=MediaRef.of(m))
                    images.append(Image.open(io.BytesIO(resolved[0])).convert("RGB") if resolved else None)
                except Exception as exc:
                    logger.warning("evidence_fusion_resolve_error", media_id=m.get("id"), error=str(exc))
                    errors += 1
                    images.append(None)
            if sum(im is not None for im in images) < 2:
                return [None] * len(burst)
            try:
                fracs = await asyncio.to_thread(compute_motion_fractions, images)
            except Exception as exc:
                logger.warning("evidence_fusion_motion_error", burst=[m.get("id") for m in burst], error=str(exc))
                errors += 1
                return [None] * len(burst)
            return [f if im is not None else None for f, im in zip(fracs, images)]

        timestamp = datetime.now(timezone.utc).isoformat()
        run_id = str(uuid.uuid4())
        consensus: list[dict] = []
        evidence: list[dict] = []
        bands = {"animal": 0, "suspicious": 0, "confirmed_blank": 0}
        camera_shift = 0
        for burst in bursts:
            fracs = await _motion(burst)
            for m, signals in zip(burst, burst_signals(burst, obs_by_media, fracs, max_conf, det_threshold)):
                score, _contributions = evidence_score(signals)
                consensus.append(build_consensus_observation(m, deployment_id, score, threshold, signals, timestamp, cutoffs))
                bands[band_of(score, threshold, SUSPICIOUS_V1)] += 1
                camera_shift += bool(signals.get("camera_shift"))
                for source, values in fusion_evidence_signals(signals, score, threshold).items():
                    version = {"bursts": BURSTS_VERSION, "motion": MOTION_VERSION, "fusion": EVIDENCE_FUSION_VERSION}.get(
                        source, EVIDENCE_FUSION_VERSION
                    )
                    evidence.extend(
                        signal_rows(m["id"], deployment_id, values, source=source, source_version=version, computed_at=timestamp, run_id=run_id)
                    )

        def _persist() -> tuple[int, int]:
            keep, _held = without_human_verdicts(svc, consensus, EVIDENCE_FUSION_VERSION, config.get("force", False))
            delete_superseded_ai_observations(svc, [r["media_id"] for r in keep], EVIDENCE_FUSION_VERSION)
            for i in range(0, len(keep), 50):
                svc.table("observations").insert(keep[i : i + 50]).execute()
            written = 0
            try:
                written = write_signals(svc, evidence, deployment_id)
            except Exception as exc:
                logger.warning("evidence_fusion_evidence_write_failed", error=str(exc))
            return len(keep), written

        created, evidence_written = await asyncio.to_thread(_persist) if consensus else (0, 0)
        duration = time.monotonic() - start
        counts = {
            "bursts": len(bursts),
            "consensus_animal": bands["animal"],
            "consensus_blank": bands["suspicious"] + bands["confirmed_blank"],
            "suspicious": bands["suspicious"],
            "camera_shift": camera_shift,
            "evidence_rows": evidence_written,
        }
        logger.info(
            "evidence_fusion_step_complete",
            deployment_id=deployment_id,
            run_id=run_id,
            media_processed=len(media),
            threshold=threshold,
            weights=EVIDENCE_FUSION_VERSION,
            observations_created=created,
            errors=errors,
            duration_seconds=round(duration, 2),
            **counts,
        )
        return PipelineStepResult(
            step=self.step_type,
            observations_created=created,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(duration, 2),
            model_version=self.model_version,
            counts=counts,
        )


# ── SpeciesNet Step (detector + classifier) ──────────────────────────

# Confidence-based taxonomic roll-up: SpeciesNet's species guess is only trusted
# when the classification score clears SPECIES_CONFIDENCE; below that we back off
# to genus, then to the most specific available higher rank. This prevents shaky
# species-level claims (e.g. a 0.4 "Apteryx mantelli" recorded as "Apteryx").
SPECIES_CONFIDENCE = 0.5
GENUS_CONFIDENCE = 0.35


def rollup_taxon(
    taxonomy: dict,
    score: Optional[float],
    fallback_scientific: Optional[str] = None,
    fallback_vernacular: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Choose the (scientific_name, vernacular_name) at a confidence-appropriate rank.

    - score ≥ SPECIES_CONFIDENCE and a binomial exists → "Genus species" + common name.
    - score ≥ GENUS_CONFIDENCE and a genus exists → "Genus" (no common name).
    - otherwise → the most specific of family/order/class that is present.
    When ``taxonomy`` is empty (older predictions), fall back to the raw values.

    Each rank goes through ``taxon_name`` here as well as in ``parse_taxonomy``: a GPU
    results part carries the ranks as the GPU image parsed them, so one built before #741
    still holds SpeciesNet's ``no cv result``.
    """
    if not taxonomy:
        return fallback_scientific, fallback_vernacular

    s = score if score is not None else 0.0
    genus = taxon_name(taxonomy.get("genus")) or ""
    species = taxon_name(taxonomy.get("species")) or ""
    common = taxon_name(taxonomy.get("common"))

    if s >= SPECIES_CONFIDENCE and genus and species:
        return f"{genus} {species}".capitalize(), common
    if s >= GENUS_CONFIDENCE and genus:
        return genus.capitalize(), None
    for rank in ("family", "order", "class"):
        name = taxon_name(taxonomy.get(rank))
        if name:
            return name.capitalize(), None
    # No confident higher rank — keep whatever binomial we have rather than nothing.
    if genus and species:
        return f"{genus} {species}".capitalize(), common
    return fallback_scientific, fallback_vernacular


@dataclass(frozen=True)
class DetectionCutoffs:
    """The SpeciesNet box filters applied beside ``confidence_threshold`` (#285).

    A box covering more than ``whole_frame_area`` of the frame is dropped below
    ``whole_frame_min_confidence``, whatever its class: the detector reacting to
    the scene, not an object. With ``drop_vehicles`` every vehicle box is dropped:
    vehicles never matter to a deployment, and on night IR the detector calls the
    scene a vehicle at up to 0.95. The defaults here filter nothing; the pipeline
    builds the live values with :meth:`from_config` (run config, then settings).
    """

    whole_frame_area: float = 1.0
    whole_frame_min_confidence: float = 0.0
    drop_vehicles: bool = False

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "DetectionCutoffs":
        from app.config import settings

        return cls(
            whole_frame_area=float(config.get("whole_frame_area", settings.SPECIESNET_WHOLE_FRAME_AREA)),
            whole_frame_min_confidence=float(config.get("whole_frame_min_confidence", settings.SPECIESNET_WHOLE_FRAME_MIN_CONFIDENCE)),
            drop_vehicles=bool(config.get("drop_vehicles", settings.SPECIESNET_DROP_VEHICLES)),
        )

    def as_config(self) -> dict[str, Any]:
        """The cutoffs under their run-config keys, for ``annotation_runs.config``."""
        return {
            "whole_frame_area": self.whole_frame_area,
            "whole_frame_min_confidence": self.whole_frame_min_confidence,
            "drop_vehicles": self.drop_vehicles,
        }

    def drop_reason(self, detection) -> Optional[str]:
        """``whole_frame`` or ``vehicle`` when a rule drops the detection, None when it stays."""
        confidence = float(detection.confidence)
        bbox = getattr(detection, "bbox", None)
        if bbox is not None and bbox[2] * bbox[3] > self.whole_frame_area and confidence < self.whole_frame_min_confidence:
            return "whole_frame"
        if self.drop_vehicles and getattr(detection, "observation_type", None) == "vehicle":
            return "vehicle"
        return None

    def audit(self) -> str:
        """The cutoffs as they appear in the evidence fusion audit line."""
        vehicle = "dropped" if self.drop_vehicles else "kept"
        return f"frame_area={self.whole_frame_area:.2f} frame_conf={self.whole_frame_min_confidence:.2f} vehicle={vehicle}"


def build_speciesnet_observations(
    media: dict,
    deployment_id: str,
    prediction,  # services.speciesnet_service.ImagePrediction (duck-typed)
    model_version: str,
    timestamp: str,
    confidence_threshold: float = 0.0,
    per_detection: bool = False,
    cutoffs: Optional[DetectionCutoffs] = None,
) -> list[dict]:
    """Map a SpeciesNet ImagePrediction to CamtrapDP observation rows (pure).

    Detections below ``confidence_threshold`` or dropped by ``cutoffs`` (the
    whole-frame and vehicle rules) are left out; an image with no kept
    detections yields a single ``blank`` observation.

    SpeciesNet classifies **one species per image** but may emit several detection
    boxes. Two modes (``per_detection`` flag — wired to FF_PER_CROP_CLASSIFY_ENABLED):

    - **Collapsed (default):** same-type boxes collapse into **one** observation
      carrying a ``count`` (number of boxes) and the highest-confidence box as the
      representative bbox — fewer rows to review.
    - **Per-detection:** **one observation per box** (``count = 1``, its own bbox),
      so a crop + an independent classification can be attached to each animal
      (see the per-crop-classification spec). The image-level SpeciesNet species is
      a *provisional* label on each animal row, refined per-crop downstream.

    Either way the animal species is taxonomically rolled up (see ``rollup_taxon``);
    bbox fields are set as a complete quad or omitted (honours chk_bbox_complete).
    """
    base = {
        "deployment_id": deployment_id,
        "media_id": media["id"],
        "observation_level": "media",
        "source_type": "ai",
        # Cloud-pipeline provenance (mirrors edge_reflection's ai_origin='edge').
        # Makes ai_origin authoritative rather than relying on the NULL=cloud
        # display fallback; applies to animal and blank rows alike.
        "ai_origin": "cloud",
        "source_model_version": model_version,
        "review_status": "ai_reviewed",
        "classification_method": "machine",
        "classified_by": model_version,
        "classification_timestamp": timestamp,
    }

    cutoffs = cutoffs or DetectionCutoffs()
    kept = [d for d in prediction.detections if d.confidence >= confidence_threshold and cutoffs.drop_reason(d) is None]
    if not kept:
        return [{**base, "id": str(uuid.uuid4()), "observation_type": "blank"}]

    sci_name, vern_name = rollup_taxon(
        getattr(prediction, "taxonomy", {}) or {},
        prediction.classification_score,
        prediction.scientific_name,
        prediction.common_name,
    )

    def _make_row(obs_type: str, representative, count: int) -> dict:
        row = {
            **base,
            "id": str(uuid.uuid4()),
            "observation_type": obs_type,
            "classifier_category": representative.category,
            "confidence": representative.confidence,
            "count": count,
        }
        if obs_type == "animal":
            row["scientific_name"] = sci_name
            row["vernacular_name"] = vern_name
            row["classification_probability"] = prediction.classification_score
        if representative.bbox is not None:
            x, y, w, h = representative.bbox
            row.update(bbox_x=x, bbox_y=y, bbox_w=w, bbox_h=h)
        return row

    if per_detection:
        # One observation per box — the substrate for per-crop classification.
        return [_make_row(det.observation_type, det, 1) for det in kept]

    # Collapse boxes by observation_type (animal / human / vehicle / unknown).
    by_type: dict[str, list] = {}
    for det in kept:
        by_type.setdefault(det.observation_type, []).append(det)
    return [_make_row(obs_type, max(dets, key=lambda d: d.confidence), len(dets)) for obs_type, dets in by_type.items()]


def speciesnet_evidence_signals(prediction, rows: list[dict], cutoffs: Optional[DetectionCutoffs] = None) -> dict[str, Any]:
    """``speciesnet_presence`` (a kept non-blank row) and ``speciesnet_max_conf`` (pure).

    ``speciesnet_max_conf`` covers the sub-threshold boxes too (that is what
    near_threshold measures) but not the boxes ``cutoffs`` drop, so a whole-frame
    scene box or a vehicle adds nothing to the evidence score.
    """
    cutoffs = cutoffs or DetectionCutoffs()
    detections = [d for d in (getattr(prediction, "detections", None) or []) if cutoffs.drop_reason(d) is None]
    max_conf = max((float(d.confidence) for d in detections), default=0.0)
    presence = any(r.get("observation_type") in ("animal", "human", "vehicle", "unknown") for r in rows)
    return {"speciesnet_presence": 1.0 if presence else 0.0, "speciesnet_max_conf": min(1.0, max(0.0, max_conf))}


def cloud_annotated_media_ids(ai_rows: list[dict]) -> set[str]:
    """Media the cloud pipeline has already annotated, from ``source_type='ai'`` rows.

    Camera AI rows (``ai_origin='edge'``) are ``source_type='ai'`` too, and they are
    written before the pipeline runs, so counting them would skip exactly the frames
    the camera flagged (#161). A NULL ``ai_origin`` is a cloud row from before the
    column existed.
    """
    return {r["media_id"] for r in ai_rows if r.get("ai_origin") != "edge"}


# Review states that mean a person has ruled on the photo (the frontend's
# HUMAN_REVIEWED_STATES).
HUMAN_VERDICT_STATES = ("human_reviewed", "expert_reviewed", "consensus_approved")


def read_by_media(media_ids: list[str], build: Callable[[list[str]], Any]) -> list[dict]:
    """Every row of a read filtered on ``media_ids``: 100 ids a request, each paged past
    PostgREST's 1,000-row cap (#599). ``build(ids)`` returns the query for those ids, ordered on a
    unique key. A run in process can hand a step its whole photo list. Blocking."""
    rows: list[dict] = []
    for i in range(0, len(media_ids), 100):
        chunk = media_ids[i : i + 100]
        rows.extend(read_all(lambda: build(chunk)))
    return rows


def human_verdict_media_ids(svc, *, deployment_id: str | None = None, media_ids=None, model_version: str | None = None) -> set[str]:
    """Media that carry a live human verdict, by deployment or by media id.

    With ``model_version``, only verdicts on that model's rows count: a reviewer who
    corrects a SpeciesNet row leaves it ``source_type='ai'`` with SpeciesNet's version.
    """

    def _query(ids: list[str] | None):
        def build():
            q = svc.table("observations").select("media_id").in_("review_status", list(HUMAN_VERDICT_STATES)).is_("deleted_at", "null")
            q = q.in_("media_id", ids) if ids is not None else q.eq("deployment_id", deployment_id).not_.is_("media_id", "null")
            if model_version:
                q = q.eq("source_model_version", model_version)
            return q.order("id")

        return build

    if media_ids is None:
        return {r["media_id"] for r in read_all(_query(None))}
    ids = list(media_ids)
    held: set[str] = set()
    for i in range(0, len(ids), 100):
        held |= {r["media_id"] for r in read_all(_query(ids[i : i + 100]))}
    return held


def without_human_verdicts(svc, rows: list[dict], model_version: str | None, force: bool) -> tuple[list[dict], set[str]]:
    """Drop the machine rows for photos a person has ruled on, read at write time (#284).

    A run picks its photos when it starts, and a reviewer can label one while the
    model is still working on it, so each step asks again just before it writes.
    A normal run adds nothing to a reviewed photo. A ``force`` run still writes
    there, except that it adds no row of a model whose own row a reviewer ruled on.
    Returns the rows to write and the media held back. There is no transaction
    across the read and the insert, so a review landing in that gap still races.
    """
    if not rows:
        return rows, set()
    held = human_verdict_media_ids(svc, media_ids={r["media_id"] for r in rows}, model_version=model_version if force else None)
    if held:
        logger.info("pipeline_rows_held_for_human_verdict", model_version=model_version, media=len(held), force=force)
    return [r for r in rows if r["media_id"] not in held], held


def delete_superseded_ai_observations(svc, media_ids, model_version: str) -> None:
    """Delete prior *machine* observations for these media + model version.

    Makes a (re)run replace rather than append: without this, every run on the
    same media inserts a fresh set of AI rows, so re-uploads / force reprocess /
    a re-run with a new model accumulate duplicate detections (the cause of the
    "10 identical human rows on one image" bug).

    Only rows still in the ``ai_reviewed`` state are removed. A human who
    confirms or edits an AI label keeps ``source_type='ai'`` but advances
    ``review_status`` to ``human_reviewed`` (see lib/observations) — those are
    preserved, so reprocessing never discards human work.

    Each removed observation's per-observation crop
    (``crops/{deployment}/{media}/{observation}.jpg``) is deleted from storage
    from S3 first so reprocessing doesn't leak orphaned crops
    (``services/storage.remove_renditions``). Storage cleanup is best-effort,
    a failure there never blocks the row deletion.
    """
    from app.services.storage import remove_renditions

    ids = list(media_ids)
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        # Identify the rows about to be deleted so their crops can be removed too.
        doomed = (
            svc.table("observations")
            .select("id, media_id, deployment_id")
            .in_("media_id", chunk)
            .eq("source_model_version", model_version)
            .eq("review_status", "ai_reviewed")
            .execute()
        ).data or []
        crop_paths = [f"crops/{r['deployment_id']}/{r['media_id']}/{r['id']}.jpg" for r in doomed if r.get("media_id") and r.get("deployment_id")]
        remove_renditions(crop_paths)  # best-effort; never blocks the row deletion
        (
            svc.table("observations")
            .delete()
            .in_("media_id", chunk)
            .eq("source_model_version", model_version)
            .eq("review_status", "ai_reviewed")
            .execute()
        )


async def _deployment_point(svc: Any, deployment_id: str) -> Optional[list[float]]:
    """The deployment's ``[latitude, longitude]`` for SpeciesNet's geofence (#714), or None: with the
    flag off, at ingest (the cluster applied it), or for a deployment with no valid point."""
    from app.config import settings
    from app.services import inference_cache
    from app.services.speciesnet_geofence import deployment_locations

    if not settings.FF_SPECIESNET_GEOFENCE_ENABLED or inference_cache.active() is not None:
        return None
    try:
        return (await asyncio.to_thread(deployment_locations, svc, [deployment_id])).get(str(deployment_id))
    except Exception as exc:  # noqa: BLE001 - without a point the photos run as before, unfenced
        logger.warning("speciesnet_deployment_point_unread", deployment_id=deployment_id, error=str(exc))
        return None


class SpeciesNetStep(PipelineStep):
    """SpeciesNet ensemble — detection + species classification in one pass.

    Downloads each media item to a temp file (via the media resolver), runs the
    SpeciesNet ensemble, and writes media-level observations with bounding boxes,
    detection confidence, and a species guess. Images with no kept detection yield
    a single ``blank`` observation. Besides ``confidence_threshold`` the run's
    ``DetectionCutoffs`` drop low-confidence whole-frame boxes and vehicles
    (config overrides ``whole_frame_area``, ``whole_frame_min_confidence``,
    ``drop_vehicles``; settings otherwise).
    """

    step_type = PipelineStepType.SPECIESNET
    model_version: str = SPECIESNET_VERSION

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        import os
        import shutil
        import tempfile

        from app.domain.media_resolver import MediaRef, resolve_media
        from app.services.media_evidence import signal_rows, write_signals
        from app.services.speciesnet_service import get_speciesnet_service

        start = time.monotonic()
        threshold = config.get("confidence_threshold", 0.2)
        cutoffs = DetectionCutoffs.from_config(config)
        dropped = {"dropped_whole_frame": 0, "dropped_vehicle": 0}
        svc = create_service_client()
        errors = 0
        observations_created = 0
        evidence_written = 0

        tmpdir = tempfile.mkdtemp(prefix="speciesnet_")
        path_to_media: dict[str, dict] = {}
        try:
            # Resolve each media item to a local temp file for the model.
            for m in media:
                try:
                    resolved = await resolve_media(m["file_path"], size="full", media=MediaRef.of(m))
                    if not resolved:
                        errors += 1
                        continue
                    data, _content_type = resolved
                    path = os.path.join(tmpdir, f"{m['id']}.jpg")
                    with open(path, "wb") as fh:
                        fh.write(data)
                    path_to_media[path] = m
                except Exception as exc:
                    logger.warning("speciesnet_resolve_error", media_id=m.get("id"), error=str(exc))
                    errors += 1

            paths = list(path_to_media.keys())
            speciesnet = get_speciesnet_service()
            point = await _deployment_point(svc, deployment_id) if paths else None
            predictions = await (speciesnet.predict(paths, locations=[point] * len(paths)) if point else speciesnet.predict(paths))

            timestamp = datetime.now(timezone.utc).isoformat()
            from app.config import settings

            per_detection = settings.FF_PER_CROP_CLASSIFY_ENABLED
            obs_batch: list[dict] = []
            evidence: list[dict] = []
            run_id = str(uuid.uuid4())
            for pred in predictions:
                m = path_to_media.get(pred.filepath)
                if not m:
                    continue
                rows = build_speciesnet_observations(
                    m,
                    deployment_id,
                    pred,
                    self.model_version,
                    timestamp,
                    threshold,
                    per_detection=per_detection,
                    cutoffs=cutoffs,
                )
                obs_batch.extend(rows)
                for det in pred.detections:
                    reason = cutoffs.drop_reason(det) if det.confidence >= threshold else None
                    if reason:
                        dropped[f"dropped_{reason}"] += 1
                # Evidence signals (report section 6.1): the detector's best confidence over
                # the boxes the cutoffs keep, before the threshold filter drops the sub-threshold
                # ones, so the fusion step can compute near_threshold.
                evidence.extend(
                    signal_rows(
                        m["id"],
                        deployment_id,
                        speciesnet_evidence_signals(pred, rows, cutoffs),
                        source="speciesnet",
                        source_version=self.model_version,
                        computed_at=timestamp,
                        run_id=run_id,
                    )
                )

            if obs_batch:
                # Replace, don't append: clear this model's prior machine rows for the
                # media we just re-ran, then insert the fresh set. Idempotent under
                # re-uploads / force reprocess; human-reviewed rows are kept, and a
                # photo reviewed since the run started gets no new row at all.
                resolved_ids = {m["id"] for m in path_to_media.values()}

                def _persist() -> tuple[int, int]:
                    keep, held = without_human_verdicts(svc, obs_batch, self.model_version, config.get("force", False))
                    delete_superseded_ai_observations(svc, resolved_ids - held, self.model_version)
                    inserted = 0
                    for i in range(0, len(keep), 50):
                        batch = keep[i : i + 50]
                        svc.table("observations").insert(batch).execute()
                        inserted += len(batch)
                    written = 0
                    try:
                        written = write_signals(svc, evidence, deployment_id)
                    except Exception as exc:  # best-effort; the observations are already in
                        logger.warning("speciesnet_evidence_write_failed", error=str(exc))
                    return inserted, written

                observations_created, evidence_written = await asyncio.to_thread(_persist)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        duration = time.monotonic() - start
        logger.info(
            "speciesnet_step_complete",
            deployment_id=deployment_id,
            media_processed=len(media),
            observations_created=observations_created,
            evidence_rows=evidence_written,
            errors=errors,
            duration_seconds=round(duration, 2),
            cutoffs=cutoffs.audit(),
            **dropped,
        )
        return PipelineStepResult(
            step=self.step_type,
            observations_created=observations_created,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(duration, 2),
            model_version=self.model_version,
            counts={"evidence_rows": evidence_written, **dropped},
        )


# ── BioCLIP Step (secondary zero-shot classifier) ────────────────────


def build_bioclip_observations(
    media: dict,
    deployment_id: str,
    prediction,  # services.bioclip_service.CropPrediction (duck-typed)
    model_version: str,
    timestamp: str,
    min_score: float = 0.0,
) -> list[dict]:
    """Map a BioCLIP CropPrediction to a CamtrapDP observation row (pure).

    BioCLIP has no detector, so it never produces blanks — it only adds an
    ``animal`` observation carrying its species guess. The row is tagged with
    BioCLIP's own ``source_model_version`` so it sits alongside (not on top of)
    the SpeciesNet observation, enabling ensemble/disagreement views. Below
    ``min_score`` (BioCLIP's own floor, :func:`bioclip_min_score`), or with no
    name, nothing is emitted.
    """
    if not prediction.scientific_name:
        return []
    if prediction.score is not None and prediction.score < min_score:
        return []
    return [
        {
            "id": str(uuid.uuid4()),
            "deployment_id": deployment_id,
            "media_id": media["id"],
            "observation_level": "media",
            "observation_type": "animal",
            "source_type": "ai",
            "ai_origin": "cloud",  # cloud-pipeline provenance (see build_speciesnet_observations)
            "source_model_version": model_version,
            "review_status": "ai_reviewed",
            "classification_method": "machine",
            "classified_by": model_version,
            "classification_timestamp": timestamp,
            "scientific_name": prediction.scientific_name,
            "vernacular_name": prediction.common_name,
            "classification_probability": prediction.score,
            "confidence": prediction.score,
        }
    ]


def build_crop_classification_observation(
    detection: dict,
    deployment_id: str,
    prediction,  # services.bioclip_service.CropPrediction (duck-typed)
    model_version: str,
    timestamp: str,
    min_score: float = 0.0,
) -> Optional[dict]:
    """The per-crop classifier's own row for one detector observation (pure).

    The per-crop path (``FF_PER_CROP_CLASSIFY_ENABLED``) classifies each detection's
    crop and writes the result beside the detector's row, never onto it, so each
    model keeps its own verdict (#162). The row carries the detection's box and
    detection confidence, which is what links it to that detection, and the
    classifier's species, score and version. It has no ``crop_url``: the crop
    belongs to the detector's row.

    Returns ``None`` when the classifier has no usable name or scores below
    ``min_score``, as for the whole-image rows (``build_bioclip_observations``).
    The detector's row is untouched either way, so a crop under the floor keeps
    SpeciesNet's label only (#433).
    """
    if not prediction.scientific_name:
        return None
    if prediction.score is not None and prediction.score < min_score:
        return None
    return {
        "id": str(uuid.uuid4()),
        "deployment_id": deployment_id,
        "media_id": detection["media_id"],
        "observation_level": "media",
        "observation_type": "animal",
        "source_type": "ai",
        "ai_origin": "cloud",
        "source_model_version": model_version,
        "review_status": "ai_reviewed",
        "classification_method": "machine",
        "classified_by": model_version,
        "classification_timestamp": timestamp,
        "scientific_name": prediction.scientific_name,
        "vernacular_name": prediction.common_name,
        "classification_probability": prediction.score,
        "confidence": detection.get("confidence"),
        "count": 1,
        "bbox_x": detection.get("bbox_x"),
        "bbox_y": detection.get("bbox_y"),
        "bbox_w": detection.get("bbox_w"),
        "bbox_h": detection.get("bbox_h"),
    }


def bioclip_min_score(config: dict[str, Any]) -> float:
    """BioCLIP's own floor: the run config's ``bioclip_min_score``, else ``settings.BIOCLIP_MIN_SCORE``.

    Never the run's ``confidence_threshold``, which is SpeciesNet's box cutoff (0.2 by
    default) and let a 0.21 BioCLIP guess through as a species row (#433).
    """
    from app.config import settings

    return float(config.get("bioclip_min_score", settings.BIOCLIP_MIN_SCORE))


class BioCLIPStep(PipelineStep):
    """Classify stage — labels animal crops with a pluggable classifier.

    The "Classify" node of the detect → crop → classify tree. Prefers each
    media's ``media_assets.animal_crop_url`` (produced by AnimalCropStep) and
    falls back to the full image. Writes one extra ``animal`` observation per
    crop tagged with the classifier's model version — a second opinion that
    complements SpeciesNet rather than replacing it.

    The classifier is resolved from the registry (``domain/classifiers.py``):
    BioCLIP by default, or whatever ``config['classifier']`` selects, so a
    project can route its crops to a custom species model. Keeps the BIOCLIP
    step type + flag for back-compat.

    Config overrides:
      - ``classifier``:    str       → registry id (default 'bioclip').
      - ``bioclip_labels``: list[str] → constrain to a custom label set.
      - ``bioclip_rank``:   str       → Tree-of-Life rank (default 'species').
      - ``bioclip_min_score``: float  → the classifier's floor (``bioclip_min_score``);
        the run's ``confidence_threshold`` does not apply to it.
    """

    step_type = PipelineStepType.BIOCLIP
    model_version = BIOCLIP_VERSION

    async def run(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
    ) -> PipelineStepResult:
        import os
        import shutil
        import tempfile

        from app.config import settings
        from app.domain.classifiers import resolve_classifier, resolve_classifier_name
        from app.domain.media_resolver import MediaRef, resolve_media

        start = time.monotonic()
        if not settings.FF_BIOCLIP_ENABLED:
            logger.info("classify_step_skipped_disabled", deployment_id=deployment_id)
            return PipelineStepResult(step=self.step_type, media_processed=0, model_version=self.model_version)

        # Resolve which classifier labels these crops (config → project → default).
        classifier = resolve_classifier(resolve_classifier_name(config))
        model_version = classifier.version

        min_score = bioclip_min_score(config)

        # Per-crop path: refine each per-detection observation in place rather than
        # adding one hero-crop second-opinion row per image (mixed-species frames get
        # a distinct species per animal). Pairs with build_speciesnet_observations(
        # per_detection=True). The hero-crop branch below is the legacy default.
        if settings.FF_PER_CROP_CLASSIFY_ENABLED:
            return await self._refine_crops_per_detection(media, deployment_id, config, classifier, model_version, min_score, start)

        svc = create_service_client()
        errors = 0
        observations_created = 0
        skipped_confident = 0

        # Prefer the animal crop (better signal) over the full frame.
        media_ids = [m["id"] for m in media]

        def _fetch_crops() -> dict[str, str]:
            rows = read_by_media(
                media_ids, lambda ids: svc.table("media_assets").select("media_id, animal_crop_url").in_("media_id", ids).order("media_id")
            )
            return {r["media_id"]: r["animal_crop_url"] for r in rows if r.get("animal_crop_url")}

        crop_map = await asyncio.to_thread(_fetch_crops)

        # Avoid showing the user three rows for one cat: BioCLIP is a *second opinion*,
        # so only emit it where SpeciesNet was NOT already confident. Where SpeciesNet
        # produced a confident animal label, skip BioCLIP so a single observation shows.
        # Set config['bioclip_always']=True to keep the full ensemble (disagreement views).
        suppress_when_confident = not config.get("bioclip_always", False)

        def _fetch_confident_speciesnet() -> set[str]:
            rows = read_by_media(
                media_ids,
                lambda ids: (
                    svc.table("observations")
                    .select("media_id")
                    .in_("media_id", ids)
                    .eq("source_type", "ai")
                    .eq("observation_type", "animal")
                    .like("source_model_version", "speciesnet%")
                    .gte("confidence", SPECIES_CONFIDENCE)
                    .order("id")
                ),
            )
            return {r["media_id"] for r in rows}

        confident_ids = await asyncio.to_thread(_fetch_confident_speciesnet) if suppress_when_confident else set()

        tmpdir = tempfile.mkdtemp(prefix="bioclip_")
        path_to_media: dict[str, dict] = {}
        try:
            for m in media:
                source = crop_map.get(m["id"]) or m.get("file_path")
                if not source:
                    continue
                try:
                    resolved = await resolve_media(source, size="full", media=MediaRef.of(m))
                    if not resolved:
                        errors += 1
                        continue
                    data, _content_type = resolved
                    path = os.path.join(tmpdir, f"{m['id']}.jpg")
                    with open(path, "wb") as fh:
                        fh.write(data)
                    path_to_media[path] = m
                except Exception as exc:
                    logger.warning("bioclip_resolve_error", media_id=m.get("id"), error=str(exc))
                    errors += 1

            paths = list(path_to_media.keys())
            if inference_cache.active() is not None:
                # The REANNZ batch answers by (media, box): the hero crop's box, or None for a whole frame.
                heroes = await asyncio.to_thread(_hero_boxes, svc, list(crop_map))
                keys = [(path_to_media[p]["id"], heroes.get(path_to_media[p]["id"]) if path_to_media[p]["id"] in crop_map else None) for p in paths]
                predictions = await classifier.classify(paths, config, keys=keys)
            else:
                predictions = await classifier.classify(paths, config)

            timestamp = datetime.now(timezone.utc).isoformat()
            obs_batch: list[dict] = []
            for pred in predictions:
                m = path_to_media.get(pred.filepath)
                if not m:
                    continue
                if m["id"] in confident_ids:
                    skipped_confident += 1
                    continue  # SpeciesNet already labelled this animal confidently — no redundant row
                obs_batch.extend(build_bioclip_observations(m, deployment_id, pred, model_version, timestamp, min_score))

            if obs_batch:
                # Replace this classifier's prior machine rows for the media it just
                # re-ran (keyed by the classifier's own model version, so SpeciesNet
                # rows are untouched), then insert fresh. Idempotent on re-run.
                written_ids = {o["media_id"] for o in obs_batch}

                def _persist():
                    keep, held = without_human_verdicts(svc, obs_batch, model_version, config.get("force", False))
                    delete_superseded_ai_observations(svc, written_ids - held, model_version)
                    inserted = 0
                    for i in range(0, len(keep), 50):
                        batch = keep[i : i + 50]
                        svc.table("observations").insert(batch).execute()
                        inserted += len(batch)
                    return inserted

                observations_created = await asyncio.to_thread(_persist)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        duration = time.monotonic() - start
        logger.info(
            "classify_step_complete",
            deployment_id=deployment_id,
            classifier=classifier.name,
            min_score=min_score,
            media_processed=len(media),
            observations_created=observations_created,
            skipped_confident_speciesnet=skipped_confident,
            errors=errors,
            duration_seconds=round(duration, 2),
        )
        return PipelineStepResult(
            step=self.step_type,
            observations_created=observations_created,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(duration, 2),
            model_version=model_version,
        )

    async def _refine_crops_per_detection(
        self,
        media: list[dict],
        deployment_id: str,
        config: dict[str, Any],
        classifier,
        model_version: str,
        min_score: float,
        start: float,
    ) -> PipelineStepResult:
        """Classify *each* per-detection animal crop into its own row beside the detector's.

        The ``FF_PER_CROP_CLASSIFY_ENABLED`` path. Each ``animal`` observation already
        carries its own ``crop_url`` (written by ``generate_observation_crops`` in the
        Animal-Crop step), so we run the classifier on every crop and write one
        classifier row per detection, with that detection's box
        (``build_crop_classification_observation``). The SpeciesNet row is never edited,
        so a cat+rat frame keeps SpeciesNet's two rows and gains the classifier's two
        (#162). This classifier's prior rows for the same media are replaced, as on the
        whole-image path; crops under ``min_score`` or with no name add nothing.
        """
        import os
        import shutil
        import tempfile

        from app.domain.media_resolver import MediaRef, resolve_media

        svc = create_service_client()
        media_ids = [m["id"] for m in media]
        # A crop is read as part of its photo's row.
        refs = {m["id"]: MediaRef.of(m) for m in media}
        errors = 0
        observations_created = 0

        def _fetch_animal_crops() -> list[dict]:
            rows = read_by_media(
                media_ids,
                lambda ids: (
                    svc.table("observations")
                    .select("id, media_id, crop_url, confidence, bbox_x, bbox_y, bbox_w, bbox_h")
                    .in_("media_id", ids)
                    .eq("source_type", "ai")
                    .eq("observation_type", "animal")
                    .like("source_model_version", "speciesnet%")
                    .order("id")
                ),
            )
            return [r for r in rows if r.get("crop_url")]

        obs_rows = await asyncio.to_thread(_fetch_animal_crops)

        tmpdir = tempfile.mkdtemp(prefix="crop_classify_")
        path_to_obs: dict[str, dict] = {}
        try:
            for obs in obs_rows:
                try:
                    resolved = await resolve_media(obs["crop_url"], size="full", media=refs.get(obs["media_id"]))
                    if not resolved:
                        errors += 1
                        continue
                    data, _content_type = resolved
                    path = os.path.join(tmpdir, f"{obs['id']}.jpg")
                    with open(path, "wb") as fh:
                        fh.write(data)
                    path_to_obs[path] = obs
                except Exception as exc:
                    logger.warning("crop_classify_resolve_error", observation_id=obs.get("id"), error=str(exc))
                    errors += 1

            paths = list(path_to_obs.keys())
            if inference_cache.active() is not None:
                keys = [(path_to_obs[p]["media_id"], bbox_of(path_to_obs[p])) for p in paths]
                predictions = await classifier.classify(paths, config, keys=keys)
            else:
                predictions = await classifier.classify(paths, config)
            timestamp = datetime.now(timezone.utc).isoformat()

            obs_batch: list[dict] = []
            for pred in predictions:
                obs = path_to_obs.get(pred.filepath)
                if not obs:
                    continue
                row = build_crop_classification_observation(obs, deployment_id, pred, model_version, timestamp, min_score)
                if row:
                    obs_batch.append(row)

            def _persist() -> int:
                # Replace this classifier's prior rows for the media it re-ran (keyed by its
                # own model version, so the SpeciesNet rows are untouched), then insert.
                keep, _held = without_human_verdicts(svc, obs_batch, model_version, config.get("force", False))
                delete_superseded_ai_observations(svc, {o["media_id"] for o in keep}, model_version)
                for i in range(0, len(keep), 50):
                    svc.table("observations").insert(keep[i : i + 50]).execute()
                return len(keep)

            if obs_batch:
                observations_created = await asyncio.to_thread(_persist)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        duration = time.monotonic() - start
        logger.info(
            "classify_crops_complete",
            deployment_id=deployment_id,
            classifier=classifier.name,
            min_score=min_score,
            crops_classified=len(path_to_obs),
            observations_created=observations_created,
            errors=errors,
            duration_seconds=round(duration, 2),
        )
        return PipelineStepResult(
            step=self.step_type,
            observations_created=observations_created,
            media_processed=len(media),
            errors=errors,
            duration_seconds=round(duration, 2),
            model_version=model_version,
        )


def _hero_boxes(svc, media_ids: list[str]) -> dict[str, Optional[tuple[float, float, float, float]]]:
    """The hero crop's box per photo, as ``generate_observation_crops`` chose it. Blocking."""
    out: dict[str, Optional[tuple[float, float, float, float]]] = {}
    for i in range(0, len(media_ids), 100):
        resp = (
            svc.table("observations")
            .select("media_id, bbox_x, bbox_y, bbox_w, bbox_h, confidence")
            .in_("media_id", media_ids[i : i + 100])
            .eq("source_type", "ai")
            .eq("observation_type", "animal")
            .not_.is_("bbox_x", "null")
            .execute()
        )
        by_media: dict[str, list[dict]] = {}
        for r in rows_of(resp):
            by_media.setdefault(r["media_id"], []).append(r)
        for mid, rows in by_media.items():
            hero = hero_detection(rows)
            out[mid] = bbox_of(hero) if hero else None
    return out


# ── Step Registry ────────────────────────────────────────────────────


_STEP_REGISTRY: dict[PipelineStepType, type[PipelineStep]] = {
    PipelineStepType.MEDIA_PREP: MediaPreparationStep,
    PipelineStepType.GEMINI_PRESENCE: GeminiPresenceStep,
    PipelineStepType.SPECIESNET: SpeciesNetStep,
    PipelineStepType.ANIMAL_CROP: AnimalCropStep,
    PipelineStepType.BIOCLIP: BioCLIPStep,
    PipelineStepType.EVIDENCE_FUSION: EvidenceFusionStep,
}


def get_step(step_type: PipelineStepType) -> PipelineStep:
    """Instantiate a pipeline step by its type."""
    cls = _STEP_REGISTRY.get(step_type)
    if cls is None:
        raise ValueError(f"Unknown pipeline step type: {step_type}")
    return cls()


# ── Pipeline Orchestrator ────────────────────────────────────────────


class PipelineBusyError(RuntimeError):
    """Another AI run holds this deployment and the caller asked not to wait (#284)."""

    def __init__(self, deployment_id: str):
        super().__init__(f"An AI run is already in progress on deployment {deployment_id}")
        self.deployment_id = deployment_id


def deployment_lock_name(deployment_id: str) -> str:
    """The ``services.locks`` name that serialises AI runs on one deployment."""
    return f"pipeline:deployment:{deployment_id}"


def _capture_order(media: dict) -> tuple:
    """Sort key for ``ORDER BY timestamp, id`` as Postgres gives it: a photo with no timestamp last."""
    try:
        taken = datetime.fromisoformat(media["timestamp"]) if media.get("timestamp") else None
    except (TypeError, ValueError):
        taken = None
    if taken is not None and taken.tzinfo is None:
        taken = taken.replace(tzinfo=timezone.utc)
    return (taken is None, taken or datetime.min.replace(tzinfo=timezone.utc), str(media.get("id") or ""))


def fetch_pipeline_media(
    svc,
    deployment_id: str,
    steps: list[PipelineStepType],
    *,
    only_unannotated: bool = True,
    force: bool = False,
    media_ids: list[str] | None = None,
    sequence_tag: bool = False,
    resume: bool = False,
) -> list[dict]:
    """The media a run of ``steps`` on ``deployment_id`` would touch, with the guards applied.

    ``sequence_tag`` adds ``trigger_id`` and ``frame_index`` from ``exif_metadata``, which
    ``burst_evidence.group_bursts`` reads, for the batch lease's part edges (#531).

    Shared by :func:`run_pipeline` and the REANNZ batch lease (``domain/batch_lease.py``), so
    the cluster is sent exactly the photos the run will write rows for. Blocking (PostgREST).

    - **Idempotency (always, unless force):** skip media already annotated by *this run's
      model versions*, so a repeated trigger, a re-upload or even a manual
      ``only_unannotated=False`` re-run is a no-op on identical content and model, the key
      defence against running AI on the same images continuously. ``force=True``
      (privileged) is the only true reprocess.
    - **Incremental (only_unannotated, the default):** additionally skip any AI-annotated
      media, so a normal run only touches NEW images.
    - **Human verdicts (always, unless force):** skip media a person has ruled on. Each step
      checks again just before it writes (without_human_verdicts).
    - **Resume (a later try of a REANNZ results part's ingest, #531):** only the human-verdict
      guard applies. The run chose ``media_ids`` already, and the try it resumes stopped after
      writing some of their rows (Gemini verdicts as they answer, say), which the other two
      guards would read as done. Each step skips (Gemini presence) or replaces (SpeciesNet,
      BioCLIP, evidence fusion) its own rows on a photo, so the photos are finished and no row
      is written twice.

    Every read pages past PostgREST's 1,000-row cap. The photos come back in capture order,
    id breaking ties.
    """
    step_versions = {
        PipelineStepType.SPECIESNET: SPECIESNET_VERSION,
        PipelineStepType.BIOCLIP: BIOCLIP_VERSION,
    }
    run_versions = [step_versions[s] for s in steps if s in step_versions]
    if resume and not media_ids:
        raise ValueError("resume needs the media_ids of the run it resumes")

    def _media_query():
        columns = "id, deployment_id, file_path, file_name, file_mediatype, timestamp"
        if sequence_tag:
            columns += ", trigger_id:exif_metadata->>trigger_id, frame_index:exif_metadata->>frame_index"
        if PipelineStepType.MEDIA_PREP in steps:
            # MediaPreparationStep keeps the renditions a photo already has (#641).
            columns += ", media_assets(thumbnail_url, preview_url)"
        q = svc.table("media").select(columns).eq("deployment_id", deployment_id)
        # Scope to specific media when given (e.g. a CamtrapDP import runs AI only on the
        # image-backed rows, not the fileless CSV references that would choke media_prep).
        if media_ids:
            q = q.in_("id", media_ids)
        return q

    # By id, a page after the last one read, then put in capture order here: paging in capture
    # order by offset read the deployment's photos again for every page, 26 times over for a
    # deployment of 25,000, on each of the cluster's lease requests (Dec 2026).
    rows = sorted(read_all_by_key(_media_query), key=_capture_order)
    if force or not rows:
        return rows
    if resume:
        held = human_verdict_media_ids(svc, deployment_id=deployment_id)
        return [m for m in rows if m["id"] not in held]

    skip: set[str] = set()
    if run_versions:
        done = read_all(
            lambda: (
                svc.table("observations")
                .select("media_id")
                .eq("deployment_id", deployment_id)
                .in_("source_model_version", run_versions)
                .not_.is_("media_id", "null")
                .order("id")
            )
        )
        skip |= {o["media_id"] for o in done}
    if only_unannotated:
        ai = read_all(
            lambda: (
                svc.table("observations")
                .select("media_id, ai_origin")
                .eq("deployment_id", deployment_id)
                .eq("source_type", "ai")
                .not_.is_("media_id", "null")
                .order("id")
            )
        )
        skip |= cloud_annotated_media_ids(ai)
    skip |= human_verdict_media_ids(svc, deployment_id=deployment_id)
    return [m for m in rows if m["id"] not in skip]


def run_config(config: dict[str, Any] | None, confidence_threshold: float, force: bool) -> dict[str, Any]:
    """The config every step of a run reads: ``config``, with the run's settings set on it.

    Shared by :func:`run_pipeline` and the Gemini follow-up (``domain/gemini_followup.py``), so a
    step run on its own reads what it would read in a run.
    """
    config = config if config is not None else {}
    config["confidence_threshold"] = confidence_threshold
    # The effective SpeciesNet box cutoffs (#285): every step reads the same values,
    # and the annotation_runs row records them.
    config.update(DetectionCutoffs.from_config(config).as_config())
    # BioCLIP's own floor (#433), recorded the same way.
    config["bioclip_min_score"] = bioclip_min_score(config)
    # Set here, never taken from the caller's config: it decides whether a step may
    # write beside a human verdict (without_human_verdicts).
    config["force"] = force
    return config


async def run_pipeline(
    deployment_id: str,
    steps: list[PipelineStepType],
    confidence_threshold: float = 0.2,
    config: dict[str, Any] | None = None,
    user_id: str | None = None,
    only_unannotated: bool = True,
    force: bool = False,
    media_ids: list[str] | None = None,
    on_step: Optional[Callable[[str, int, int], Awaitable[None]]] = None,
    on_progress: Optional[Callable[[str, int, int], Awaitable[None]]] = None,
    on_start: Optional[Callable[[], Awaitable[None]]] = None,
    wait: bool = True,
    resume: bool = False,
    gpu_seconds: Optional[float] = None,
    annotation_run_id: Optional[str] = None,
) -> PipelineRunResult:
    """Execute a sequence of pipeline steps on a deployment.

    1. Takes the deployment's run lock, so two runs on one deployment never overlap.
    2. Fetches the media for the deployment.
    3. Runs each step sequentially, passing the full media set.
    4. Records an annotation_run for provenance.
    5. Returns aggregate results.

    Args:
        deployment_id: UUID of the target deployment.
        steps: Ordered list of pipeline step types to execute.
        confidence_threshold: Minimum confidence to keep detections.
        config: Step-specific overrides.
        user_id: Authenticated user triggering the pipeline.
        on_progress: ``(step, done, total)`` within a step, for the steps that report it
            (media preparation).
        on_start: Awaited once the run holds the deployment, before it reads the media.
        wait: Wait for a run already on this deployment (default), or raise
            ``PipelineBusyError`` at once.
        resume: Finish ``media_ids`` for a run whose earlier try stopped part way: only the
            human-verdict guard applies (:func:`fetch_pipeline_media`).
        gpu_seconds: The cluster's GPU time for these photos, recorded on the run's
            ``annotation_runs`` row (#585, ``domain/gpu_usage.py``); None off the cluster.
        annotation_run_id: The row's id, given by ingest so a part ingested twice records one
            row; a new one when None.

    The lock (``services.locks.exclusive``) spans every process that shares the database; its
    docstring has the exact guarantee. Once the run lets it go, it sends the Gemini follow-up
    parked on the deployment, if any (``domain/gemini_followup.py``, #721).

    Returns:
        PipelineRunResult with per-step and aggregate metrics.
    """
    # Guard: a non-UUID deployment_id can never match a real deployment — e.g. an
    # unresolved SD-card folder prefix like "00000000" from an unconfigured camera.
    # Passing it to Postgres raises 'invalid input syntax for type uuid', failing the
    # whole AI phase. Skip cleanly instead.
    try:
        uuid.UUID(str(deployment_id))
    except (ValueError, TypeError, AttributeError):
        logger.warning("pipeline_skipped_invalid_deployment_id", deployment_id=deployment_id)
        return PipelineRunResult(deployment_id=str(deployment_id))

    from app.services.locks import LockBusy, exclusive

    held = False
    try:
        async with exclusive(deployment_lock_name(deployment_id), wait=wait):
            held = True
            if on_start is not None:
                await on_start()
            return await _run_pipeline_held(
                deployment_id,
                steps,
                confidence_threshold,
                config,
                user_id,
                only_unannotated,
                force,
                media_ids,
                on_step,
                on_progress,
                resume,
                gpu_seconds,
                annotation_run_id,
            )
    except LockBusy as exc:
        raise PipelineBusyError(deployment_id) from exc
    finally:
        if held:
            # Once it lets the deployment go, the run sends the Gemini follow-up parked on it (#721).
            from app.domain.gemini_followup import send_parked

            await send_parked(deployment_id)


async def _run_pipeline_held(
    deployment_id: str,
    steps: list[PipelineStepType],
    confidence_threshold: float,
    config: dict[str, Any] | None,
    user_id: str | None,
    only_unannotated: bool,
    force: bool,
    media_ids: list[str] | None,
    on_step: Optional[Callable[[str, int, int], Awaitable[None]]],
    on_progress: Optional[Callable[[str, int, int], Awaitable[None]]],
    resume: bool = False,
    gpu_seconds: Optional[float] = None,
    annotation_run_id: Optional[str] = None,
) -> PipelineRunResult:
    """The body of :func:`run_pipeline`, run while it holds the deployment."""
    overall_start = time.monotonic()
    # Wall-clock start for the annotation_runs row. Must be set explicitly: if we let
    # started_at fall back to the DB default now(), it is evaluated at INSERT time —
    # after the Python-computed completed_at below — violating the table's
    # CHECK (completed_at >= started_at) constraint.
    run_started_at = datetime.now(timezone.utc)
    config = run_config(config, confidence_threshold, force)
    svc = create_service_client()

    # 1. Fetch media for the deployment, applying the guards (fetch_pipeline_media says which).
    media = await asyncio.to_thread(
        fetch_pipeline_media, svc, deployment_id, steps, only_unannotated=only_unannotated, force=force, media_ids=media_ids, resume=resume
    )

    if not media:
        logger.warning("pipeline_no_media", deployment_id=deployment_id)
        return PipelineRunResult(deployment_id=deployment_id)

    # 2. Run each step
    step_results: list[PipelineStepResult] = []
    total_observations = 0

    for _idx, step_type in enumerate(steps):
        step = get_step(step_type)
        logger.info("pipeline_step_start", step=step_type.value, deployment_id=deployment_id)
        if on_step is not None:
            # Report step start so callers (e.g. the upload job) can surface granular
            # AI-pipeline progress + logs instead of a frozen bar.
            await on_step(step_type.value, _idx, len(steps))
        if on_progress is not None:
            step.on_progress = functools.partial(on_progress, step_type.value)
        result = await step.run(media, deployment_id, config)
        step_results.append(result)
        total_observations += result.observations_created
        # One line per step with its time per frame, for the cost per photo (#171).
        logger.info(
            "pipeline_step_timing",
            step=step_type.value,
            deployment_id=deployment_id,
            media_processed=result.media_processed,
            duration_seconds=result.duration_seconds,
            seconds_per_frame=result.seconds_per_frame,
            gpu_model=step_type in GPU_MODEL_STEPS,
        )

    overall_duration = time.monotonic() - overall_start

    # 3. Record annotation run (best-effort provenance).
    # The observations are already committed by the steps above; a failure to write
    # this bookkeeping row must NOT mark the whole inference run as failed. model_id
    # (required by annotation_runs.chk_annotation_run_provenance for ai_inference) is
    # resolved from the steps via CLOUD_MODEL_IDS, whose rows are seeded in ww-backend
    # supabase/seeds/dev/data.sql. The try/except is a safety net for envs missing
    # those rows (or any other transient write failure).
    annotation_run_id = annotation_run_id or str(uuid.uuid4())
    run_model_id = _resolve_run_model_id(steps)
    run_row: dict[str, Any] = {
        "id": annotation_run_id,
        "deployment_id": deployment_id,
        "run_type": "ai_inference",
        "model_id": run_model_id,
        "config": {
            "steps": [s.value for s in steps],
            "confidence_threshold": confidence_threshold,
            **config,
        },
        "observation_count": total_observations,
        "started_at": run_started_at.isoformat(),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "created_by": user_id,
    }
    if gpu_seconds is not None:
        run_row["gpu_seconds"] = gpu_seconds

    try:
        if await asyncio.to_thread(insert_run, svc, run_row) == "exists":
            # A try of the same results part recorded it already (domain/gpu_usage.run_id).
            logger.info("annotation_run_already_recorded", deployment_id=deployment_id, annotation_run_id=annotation_run_id)
    except Exception as exc:  # noqa: BLE001 — provenance is non-critical
        logger.warning(
            "annotation_run_record_failed",
            deployment_id=deployment_id,
            observations=total_observations,
            error=str(exc),
        )

    logger.info(
        "pipeline_complete",
        deployment_id=deployment_id,
        steps=[s.value for s in steps],
        total_media=len(media),
        total_observations=total_observations,
        duration_seconds=round(overall_duration, 2),
        # What the GPU job bills per frame: the whole run, every step, divided by its frames.
        seconds_per_frame=round(overall_duration / len(media), 3),
    )

    return PipelineRunResult(
        deployment_id=deployment_id,
        annotation_run_id=annotation_run_id,
        steps=step_results,
        total_media=len(media),
        total_observations=total_observations,
        duration_seconds=round(overall_duration, 2),
    )
