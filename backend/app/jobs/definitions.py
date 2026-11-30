# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""ARQ job function definitions.

Each function here is executed by the worker process, not the API server.
They delegate to domain layer classes for actual business logic.
"""

import asyncio
import hashlib
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import structlog

from app.jobs.inat_sync import sync_inat_job
from app.jobs.store import (
    complete_phase,
    create_job,
    emit_event,
    find_active_ai_jobs,
    flush_pending_syncs,
    get_job,
    job_heartbeat,
    set_job_deployments,
    start_phase,
    update_job,
    update_summary,
    usual_batch_wait_minutes,
    wait_in_words,
)
from app.schemas.job import EventType, JobStatus, ProgressEvent, ProgressPhase
from app.services.db_utils import rows_of
from app.services.notifications_service import emit_detection_notifications
from app.services.object_store import archived_path

logger = structlog.get_logger()

# Delay before an offloaded AI job runs, so the many per-chunk uploads of one upload collapse
# into a single run (the job stays 'queued' during this window, letting later chunks coalesce
# onto it, and every image is registered before it starts). See upload_drive_images_job.
ANNOTATE_DEBOUNCE_SECONDS = 60

# Human-readable labels for AI pipeline steps, surfaced in the upload progress log.
_STEP_LABEL = {
    "media_prep": "Generating thumbnails",
    "gemini_presence": "Checking frames for animals (Gemini)",
    "speciesnet": "Detecting & classifying species",
    "animal_crop": "Cropping animals",
    "bioclip": "Running BioCLIP classifier",
    "evidence_fusion": "Combining the evidence per frame",
}
_STEP_EMOJI = {
    "media_prep": "🖼️",
    "gemini_presence": "👁️",
    "speciesnet": "🦊",
    "animal_crop": "✂️",
    "bioclip": "🧬",
    "evidence_fusion": "⚖️",
}


def _normalize_exif_timestamp(ts):
    """Convert an EXIF datetime (``YYYY:MM:DD HH:MM:SS``, colons in the date) to ISO.

    Postgres rejects the raw EXIF form ("date/time field value out of range", 22008),
    which silently fails the whole media insert. Returns the value unchanged if it's
    None or already ISO/parseable by the DB.
    """
    if not isinstance(ts, str):
        return ts
    ts = ts.strip()
    if not ts:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y:%m:%d %H:%M:%S%z"):
        try:
            return datetime.strptime(ts, fmt).isoformat()
        except ValueError:
            continue
    return ts  # already ISO (or unknown) — let the DB validate


async def convert_model_job(job_id: str, user_id: str, model_id: str):
    """Long-running model conversion. Executed by passing into runner.py.

    Retrieves the uploaded file from Redis blob store, normalizes/converts it
    to a .TFL binary, uploads to Supabase Storage, and updates the ai_models
    record to 'validated' (or 'failed' on error).

    Idempotency: If the model is already 'validated' or 'deployed', the job
    exits immediately. This handles ARQ retries and worker restarts safely.
    """
    log_ctx: dict[str, Any] = {"job_type": "convert_model", "job_id": job_id, "model_id": model_id}
    logger.info("convert_job_start", **log_ctx)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1)

    from app.services.supabase_client import create_service_client

    client = create_service_client()

    async def update_model_status(status: str, error_message: str | None = None, **kwargs):
        payload = {"status": status, **kwargs}
        if error_message:
            payload["error_message"] = error_message
        # Append to processing_log

        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "job_id": job_id,
        }
        if error_message:
            log_entry["error"] = error_message

        # TODO(schema): Use a JSONB append RPC to prevent race conditions on processing_log
        try:
            existing_query = client.table("ai_models").select("processing_log").eq("id", model_id)
            existing = await asyncio.to_thread(existing_query.execute)
            current_log = rows_of(existing)[0].get("processing_log") or [] if existing.data else []
            current_log.append(log_entry)
            payload["processing_log"] = current_log
        except Exception:
            payload["processing_log"] = [log_entry]
        update_query = client.table("ai_models").update(payload).eq("id", model_id)
        await asyncio.to_thread(update_query.execute)

    try:
        # ── Idempotency guard ────────────────────────────────────
        check_query = client.table("ai_models").select("status").eq("id", model_id)
        model_check = await asyncio.to_thread(check_query.execute)
        if model_check.data and rows_of(model_check)[0]["status"] in ("validated", "deployed"):
            logger.info("convert_job_skipped_already_complete", **log_ctx)
            await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0)
            return

        # ── Mark in-progress: binary is in the blob store, conversion/validation
        # underway. 'uploaded' is the enum's "in storage, not yet validated" state
        # (ai_model_status has no separate 'validating' value — writing one fails
        # with a 22P02 enum error and kills the job at ~10%).
        await update_model_status("uploaded")
        logger.info("convert_job_processing", **log_ctx)

        # The convert endpoint stores the upload via blob_store (local, in-process —
        # jobs run in this same container via enqueue_local_job), so retrieve/delete
        # from the same backend. (Previously imported from azure_storage, a leftover
        # from the ARQ/Redis era → "file not found" because store and retrieve used
        # different backends.)
        from app.domain.model import convert_uploaded_model
        from app.services.blob_store import delete_blob, retrieve_blob

        # Fetch model row to get org_id, family_id, version
        res_query = client.table("ai_models").select("*, ai_model_families(firmware_model_id)").eq("id", model_id)
        model_res = await asyncio.to_thread(res_query.execute)
        if not model_res.data:
            raise RuntimeError(f"Model record {model_id} not found")

        model_row = rows_of(model_res)[0]
        org_id = model_row.get("organisation_id")
        version_num = model_row.get("version", "1.0.0")
        family = model_row.get("ai_model_families") or {}
        firmware_id = family.get("firmware_model_id", "UNKNOWN")
        log_ctx.update({"org_id": org_id, "family_id": model_row.get("model_family_id"), "version": version_num, "firmware_id": firmware_id})

        # 1. Retrieve uploaded file from Redis
        file_content, metadata = await retrieve_blob(job_id)
        if not file_content:
            raise RuntimeError("Uploaded file not found in blob store (expired?)")

        filename = metadata.get("filename", "model.zip") if metadata else "model.zip"
        await update_job(job_id, progress=0.2)
        logger.info("convert_job_blob_retrieved", blob_size=len(file_content), **log_ctx)

        # 2. Convert through Vela / Normalize to .TFL
        start_time = time.time()
        tfl_bytes, txt_bytes, labels = await convert_uploaded_model(file_content, filename)
        conversion_ms = int((time.time() - start_time) * 1000)
        await update_job(job_id, progress=0.7)
        logger.info(
            "convert_job_conversion_complete",
            duration_ms=conversion_ms,
            tfl_bytes=len(tfl_bytes),
            txt_bytes=len(txt_bytes),
            labels=labels,
            **log_ctx,
        )

        # Hash the .TFL (this is what the mobile app transfers)
        file_hash = hashlib.sha256(tfl_bytes).hexdigest()

        # 3. Build 8.3 filenames
        name_stem = f"{firmware_id}V{version_num}"
        if len(name_stem) > 8:
            name_stem = name_stem[:8]

        # 4. Upload result to structured storage path
        result_path_tfl = f"{org_id}/{firmware_id}/{version_num}/{name_stem}.TFL"
        result_path_txt = f"{org_id}/{firmware_id}/{version_num}/{name_stem}.TXT"

        # Offload blocking upload to thread. upsert must be the STRING "true": the
        # storage client passes file_options as HTTP headers, and a bool raises
        # "Header value must be str or bytes, not <class 'bool'>".
        await asyncio.to_thread(
            client.storage.from_("ai-models").upload,
            path=result_path_tfl,
            file=tfl_bytes,
            file_options={"content-type": "application/octet-stream", "upsert": "true"},
        )
        await asyncio.to_thread(
            client.storage.from_("ai-models").upload,
            path=result_path_txt,
            file=txt_bytes,
            file_options={"content-type": "text/plain", "upsert": "true"},
        )
        logger.info("convert_job_upload_complete", path_tfl=result_path_tfl, path_txt=result_path_txt, **log_ctx)

        # 4. Storage upload is verified by Supabase SDK not raising an exception
        logger.info("convert_job_storage_verified", file_hash=file_hash, **log_ctx)

        # 5. Derive integer version_number from semantic version
        major_version = version_num.split(".")[0] if "." in version_num else version_num
        int_version = int(major_version) if major_version.isdigit() else 1

        # 6. Update the ai_models row to 'validated'
        await update_model_status(
            status="validated",
            file_hash=file_hash,
            model_path=result_path_tfl,
            labels_path=result_path_txt,
            file_size_bytes=len(tfl_bytes) + len(txt_bytes),
            detection_capabilities=labels,
            file_type="model",
            version_number=int_version,
        )

        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
        )

        # 6. Clean up blob from Redis
        await delete_blob(job_id)

        logger.info("convert_job_complete", file_hash=file_hash, **log_ctx)

    except Exception as e:
        try:
            await update_model_status("failed", error_message=str(e))
        except Exception as status_err:
            logger.warning("failed_to_update_model_status_on_error", error=str(status_err))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.error("convert_job_failed", error=str(e), **log_ctx)
        # Clean up blob even on failure (same backend the endpoint stored it in)
        try:
            from app.services.blob_store import delete_blob

            await delete_blob(job_id)
        except Exception:
            pass
        raise


async def _append_model_status(
    client, model_id: str, job_id: str, status: str, error_message: str | None = None, training: dict | None = None, **fields
):
    """Set ``ai_models.status`` (+ any columns) and append an entry to ``processing_log``."""
    payload = {"status": status, **fields}
    if error_message:
        payload["error_message"] = error_message
    log_entry: dict = {"timestamp": datetime.now(timezone.utc).isoformat(), "status": status, "job_id": job_id}
    if error_message:
        log_entry["error"] = error_message
    if training:
        log_entry["training"] = training
    # TODO(schema): Use a JSONB append RPC to prevent race conditions on processing_log
    try:
        existing = await asyncio.to_thread(client.table("ai_models").select("processing_log").eq("id", model_id).execute)
        current_log = (rows_of(existing)[0].get("processing_log") or []) if existing.data else []
        current_log.append(log_entry)
        payload["processing_log"] = current_log
    except Exception:
        payload["processing_log"] = [log_entry]
    await asyncio.to_thread(client.table("ai_models").update(payload).eq("id", model_id).execute)


async def train_species_brain_job(job_id: str, user_id: str, model_id: str | None, org_id: str, params: dict):
    """Train a Species Brain from an Annotations selection (``POST /api/models/train``).

    Dataset → Edge Impulse (upload, impulse, features, train, int8 build) → Vela →
    ``ai_models`` row validated with ``label_map`` filled from the classes the user
    chose. When no trainer is configured (or no model row was created) the dataset
    is packaged as an Edge-Impulse-ready ZIP instead and offered for download.
    With ``training_mode() == "gcp"`` the trainer half is ``jobs/native_training.py``.
    Runs on the GPU worker when Redis is configured, in-process otherwise.
    """
    from app.config import settings
    from app.domain.training import (
        TrainingError,
        build_dataset_zip,
        build_label_map,
        build_training_dataset,
        firmware_target_warning,
        label_slug,
        training_mode,
    )
    from app.schemas.model import TrainModelRequest
    from app.services.storage import upload_to_storage
    from app.services.supabase_client import create_service_client

    log_ctx = {"job_type": "train_species_brain", "job_id": job_id, "model_id": model_id, "org_id": org_id}
    logger.info("train_job_start", **log_ctx)
    req = TrainModelRequest(**params)
    client = create_service_client()
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Building the training dataset…")

    async def progress(pct: float, msg: str) -> None:
        await update_job(job_id, progress=pct, message=msg)

    async def tick(msg: str) -> None:
        await update_job(job_id, message=msg)

    async def model_status(status: str, error_message: str | None = None, training: dict | None = None, **fields) -> None:
        if model_id:
            await _append_model_status(client, model_id, job_id, status, error_message=error_message, training=training, **fields)

    try:
        train, test, summary = await build_training_dataset(client, req, progress)
        total = len(train) + len(test)

        if training_mode() == "export_only" or model_id is None:
            zip_bytes = build_dataset_zip(train, test, summary, model_name=req.model_name, request=params)
            path = f"temp/training/{job_id}/{label_slug(req.model_name)}-dataset.zip"
            if not await upload_to_storage("firmware", path, zip_bytes, "application/zip"):
                raise TrainingError("Could not store the dataset ZIP")
            try:
                signed = client.storage.from_("firmware").create_signed_url(path, expires_in=3600)
                result_url = signed.get("signedURL", "") or path
            except Exception:
                result_url = path
            await update_job(
                job_id,
                status=JobStatus.COMPLETED,
                progress=1.0,
                result_url=result_url,
                message=(
                    f"📦 Dataset ready: {total} images across {len(summary.labels)} classes. Edge Impulse is not connected on "
                    "this server, so train it there by hand (README.txt inside the ZIP) and upload the int8 export on the Toolkit page."
                ),
            )
            logger.info("train_job_exported_dataset", images=total, **log_ctx)
            return

        from app.domain.model import convert_uploaded_model, store_model_artifacts

        # 'uploaded' = "in flight, not yet validated" (the status enum has no 'training').
        await model_status("uploaded", training={"stage": "dataset", "dataset": summary.as_dict()})

        if training_mode() == "gcp":
            from app.jobs.native_training import train_on_gcp

            async with job_heartbeat(job_id):
                zip_bytes, trained = await train_on_gcp(model_id, req, train, test, summary.labels, progress=progress, tick=tick)
        else:
            from app.services.edge_impulse import EdgeImpulseClient

            ei = EdgeImpulseClient(
                settings.EDGE_IMPULSE_API_KEY,
                settings.EDGE_IMPULSE_PROJECT_ID,
                studio_url=settings.EDGE_IMPULSE_STUDIO_URL,
                ingestion_url=settings.EDGE_IMPULSE_INGESTION_URL,
            )
            timeout_s = settings.EDGE_IMPULSE_JOB_TIMEOUT_S

            async with job_heartbeat(job_id):
                await progress(0.2, "Clearing the Edge Impulse training project…")
                await ei.delete_all_samples()

                await progress(0.25, f"Uploading {total} images to Edge Impulse…")
                for category, rows in (("training", train), ("testing", test)):
                    by_label: dict[str, list] = {}
                    for sample, data in rows:
                        by_label.setdefault(sample.label, []).append((f"{label_slug(sample.label)}.{sample.sample_id[:8]}.jpg", data))
                    for label, files in by_label.items():
                        await ei.upload_samples(category, label, files)

                await progress(0.4, f"Setting up the impulse ({req.image_size}×{req.image_size} {req.colour}, transfer learning)…")
                await ei.set_impulse(req.image_size)
                await ei.set_dsp_config(req.colour)
                feat_job = await ei.start_generate_features()
                await ei.wait_for_job(feat_job, what="Generating features", timeout_s=timeout_s, on_tick=tick)

                await progress(0.5, f"Training ({req.epochs} epochs at {req.learning_rate})…")
                train_job = await ei.start_training(
                    transfer_type=settings.EDGE_IMPULSE_TRANSFER_MODEL, epochs=req.epochs, learning_rate=req.learning_rate
                )
                await ei.wait_for_job(train_job, what="Training", timeout_s=timeout_s, on_tick=tick)
                metrics = await ei.get_training_metrics()

                await progress(0.8, "Building the int8 model…")
                fmt = settings.EDGE_IMPULSE_DEPLOY_FORMAT
                formats = await ei.list_deployment_formats()
                if formats and fmt not in formats:
                    raise TrainingError(f"Edge Impulse deployment format '{fmt}' is not available; available: {', '.join(formats[:20])}")
                build_job = await ei.start_build(fmt)
                await ei.wait_for_job(build_job, what="Building the model", timeout_s=timeout_s, on_tick=tick)
                zip_bytes = await ei.download_build(fmt)
            trained = {
                "recipe": {
                    "image_size": req.image_size,
                    "colour": req.colour,
                    "epochs": req.epochs,
                    "learning_rate": req.learning_rate,
                    "transfer_model": settings.EDGE_IMPULSE_TRANSFER_MODEL,
                },
                "metrics": metrics,
                "edge_impulse": {"project_id": settings.EDGE_IMPULSE_PROJECT_ID, "jobs": [feat_job, train_job, build_job]},
            }

        await progress(0.88, "Compiling for the camera (Vela)…")
        # Fetch the row for its family / version (the filename only names a temp dir).
        model_res = await asyncio.to_thread(client.table("ai_models").select("*, ai_model_families(firmware_model_id)").eq("id", model_id).execute)
        if not model_res.data:
            raise RuntimeError(f"Model record {model_id} not found")
        model_row = rows_of(model_res)[0]
        version_str = model_row.get("version", "1.0.0")
        version_num = version_str.split(".")[0] if "." in version_str else version_str
        firmware_id = (model_row.get("ai_model_families") or {}).get("firmware_model_id", 9999)
        tfl_bytes, txt_bytes, labels = await convert_uploaded_model(zip_bytes, f"{label_slug(req.model_name)}-custom-v{version_num}.zip")

        classes = [c.model_dump() for c in req.classes]
        label_map = build_label_map(classes, labels, summary.labels[0] if req.include_background else "")
        warning = firmware_target_warning(labels, label_map)

        await progress(0.95, "Registering the Species Brain…")
        stored = await store_model_artifacts(
            client, org_id=org_id, firmware_id=firmware_id, version_num=version_num, tfl_bytes=tfl_bytes, txt_bytes=txt_bytes
        )
        training_info = {
            "stage": "complete",
            "dataset": summary.as_dict(),
            **trained,
            "labels": labels,
            "warning": warning,
        }
        await model_status(
            "validated",
            training=training_info,
            file_hash=stored["file_hash"],
            model_path=stored["model_path"],
            labels_path=stored["labels_path"],
            file_size_bytes=stored["file_size_bytes"],
            detection_capabilities=labels,
            label_map=label_map,
            file_type="model",
            version_number=int(version_num) if str(version_num).isdigit() else 1,
        )
        acc = trained["metrics"].get("accuracy")
        acc_txt = f" {round(float(acc) * 100)}% accuracy on held-out images." if isinstance(acc, (int, float)) else ""
        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
            message=f"✅ {req.model_name} is ready ({', '.join(labels)}).{acc_txt}" + (f" ⚠ {warning}" if warning else ""),
        )
        logger.info("train_job_complete", labels=labels, accuracy=acc, **log_ctx)

    except Exception as e:
        try:
            await model_status("failed", error_message=str(e))
        except Exception as status_err:
            logger.warning("failed_to_update_model_status_on_error", error=str(status_err))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.error("train_job_failed", error=str(e), **log_ctx)
        raise


async def generate_manifest_job(job_id: str, params: dict):
    """Assemble MANIFEST.zip. May take 10-30s depending on downloads."""
    logger.info("job_start", job_type="generate_manifest", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1)

    try:
        from app.domain.manifest import generate_manifest
        from app.services.storage import upload_to_storage
        from app.services.supabase_client import create_service_client

        async def _on_progress(msg: str) -> None:
            await update_job(job_id, message=msg)

        manifest_bytes = await generate_manifest(
            model_source=params.get("model_source", "default"),
            model_type=params.get("model_type"),
            model_name=params.get("model_name"),
            model_id=params.get("model_id"),
            model_version=params.get("model_version"),
            resolution=params.get("resolution"),
            sscma_model_id=params.get("sscma_model_id"),
            org_model_id=params.get("org_model_id"),
            camera_type=params.get("camera_type", "Raspberry Pi"),
            project_id=params.get("project_id"),
            github_branch=params.get("github_branch", "main"),
            himax_firmware_id=params.get("himax_firmware_id"),
            on_progress=_on_progress,
        )

        await update_job(job_id, progress=0.8, message="Uploading Setup_Package.zip…")

        # 5. Upload final ZIP
        result_path = f"temp/manifests/{job_id}/Setup_Package.zip"
        uploaded = await upload_to_storage("firmware", result_path, manifest_bytes, "application/zip")

        if uploaded:
            client = create_service_client()
            try:
                signed = client.storage.from_("firmware").create_signed_url(
                    result_path,
                    expires_in=900,  # 15 minutes
                )
                result_url = signed.get("signedURL", "")
            except Exception:
                result_url = result_path

            await update_job(
                job_id,
                status=JobStatus.COMPLETED,
                progress=1.0,
                result_url=result_url,
                message="✅ Setup_Package.zip ready for download",
            )
        else:
            await update_job(
                job_id,
                status=JobStatus.FAILED,
                error="Failed to upload manifest to storage",
            )

        logger.info(
            "job_complete",
            job_type="generate_manifest",
            job_id=job_id,
            size_bytes=len(manifest_bytes),
        )

    except Exception as e:
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.error("job_failed", job_type="generate_manifest", job_id=job_id, error=str(e))
        raise


async def export_camtrapdp_originals_job(job_id: str, selection: dict, caller: dict, link_base: str = ""):
    """CamtrapDP package with the original photos (#328), saved privately behind a signed link.

    ``selection`` is an ``ExportSelection`` and ``caller`` an ``ExportCaller`` as dicts: a user's
    token for the Download buttons, or an organisation id for an API key (#327). ``link_base`` is
    the address the export was started on, for the API's signed download route (#462). The work is in
    ``domain/camtrapdp_export.py``. The ZIP is built in a temporary directory removed at the end,
    after it is uploaded to the object store (``OBJECT_STORE_BACKEND``: the Azure Blob container
    ``CAMTRAPDP_EXPORT_CONTAINER`` today, or ``exports/`` in S3).
    """
    import tempfile
    from pathlib import Path

    from app.config import settings
    from app.domain import camtrapdp_export as export

    logger.info("job_start", job_type="export_camtrapdp_originals", job_id=job_id)
    if not settings.object_store_configured:
        # Refuse before reading every original from Drive, not at the end.
        await update_job(job_id, status=JobStatus.FAILED, error="This server has no storage for exports. Try again later.")
        logger.error(
            "job_failed",
            job_type="export_camtrapdp_originals",
            job_id=job_id,
            error=f"no {settings.OBJECT_STORE_BACKEND} object store configured",
        )
        return
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.02, message="Reading the project's records…")
    sel = export.ExportSelection(**selection)
    last_write = 0.0

    async def on_message(msg: str, progress: float) -> None:
        await update_job(job_id, progress=progress, message=msg)

    async def on_progress(done: int, total: int, failed: int) -> None:
        nonlocal last_write
        if done < total and time.monotonic() - last_write < 2.0:
            return
        last_write = time.monotonic()
        tail = f", {failed} could not be read" if failed else ""
        await update_job(job_id, progress=0.1 + 0.8 * done / max(total, 1), message=f"Added {done - failed} of {total} photos{tail}…")

    try:
        async with job_heartbeat(job_id):
            with tempfile.TemporaryDirectory(prefix="camtrapdp-") as tmp:
                zip_path, result = await export.build_export(
                    sel,
                    export.ExportCaller(**caller),
                    Path(tmp),
                    max_bytes=settings.CAMTRAPDP_EXPORT_MAX_BYTES,
                    on_message=on_message,
                    on_progress=on_progress,
                )
                await update_job(job_id, progress=0.92, message="Saving the export…")
                filename = export.export_filename(sel.project_id)
                url = await export.store_export(zip_path, job_id, filename, settings.CAMTRAPDP_EXPORT_CONTAINER, link_base)
    except export.ExportError as e:
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.warning("job_failed", job_type="export_camtrapdp_originals", job_id=job_id, error=str(e))
        return
    except Exception as e:
        await update_job(job_id, status=JobStatus.FAILED, error="The export failed. Try again later.")
        logger.error("job_failed", job_type="export_camtrapdp_originals", job_id=job_id, error=str(e))
        return

    missing = len(result.missing)
    msg = f"{result.written} of {result.photos} photos in the package"
    if missing:
        msg += f". {missing} could not be read and are named in its description"
    await update_job(
        job_id,
        status=JobStatus.COMPLETED_WITH_ERRORS if missing else JobStatus.COMPLETED,
        progress=1.0,
        result_url=url,
        message=msg + ". The link works for 24 hours.",
    )
    logger.info("job_complete", job_type="export_camtrapdp_originals", job_id=job_id, photos=result.photos, missing=missing, bytes=result.photo_bytes)
    await _notify_export_ready(job_id, sel.project_id, msg)


async def import_camtrapdp_job(
    job_id: str, package_key: str, filename: str, user_id: str, org_id: str, annotation_mode: str = "final", run_ai: bool = False
):
    """Import an uploaded CamtrapDP package into a new project (#454): ``jobs/camtrapdp_import.py``."""
    from app.jobs.camtrapdp_import import run_import

    await run_import(job_id, package_key, filename, user_id, org_id, annotation_mode, run_ai)


async def _notify_export_ready(job_id: str, project_id: str, body: str) -> None:
    """In-app notification for the export's owner, pointing at Processing history (best-effort)."""
    job = await get_job(job_id)
    if not job or not job.user_id:
        return  # an organisation API key's export has no user to tell
    from app.services.supabase_client import create_service_client

    row = {
        "user_id": job.user_id,
        "project_id": project_id,
        "type": "system",
        "title": "Your CamtrapDP export is ready",
        "body": body + ". Download it from Processing history within 24 hours.",
        "data": {"job_id": job_id, "link": "/processing"},
    }
    try:
        await asyncio.to_thread(lambda: create_service_client().table("notifications").insert(row).execute())
    except Exception as exc:  # noqa: BLE001 - the link is on the job either way
        logger.warning("export_notification_skipped", job_id=job_id, error=str(exc))


async def download_pretrained_job(job_id: str, user_id: str, sscma_uuid: str, org_id: str, custom_name: str = "", custom_desc: str = ""):
    """Download, convert, and register an SSCMA pretrained model."""
    logger.info("job_start", job_type="download_pretrained", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1)

    try:
        from app.domain.model import convert_pretrained_model, upload_and_register

        # 1. Download, optionally compile with Vela, package labels
        # Could take 30-60s if Vela is invoked
        tfl_bytes, txt_bytes, labels, metadata = await convert_pretrained_model(sscma_uuid)
        await update_job(job_id, progress=0.6)

        final_name = custom_name if custom_name else metadata.get("name", "Unknown SSCMA Model")
        final_desc = custom_desc if custom_desc else metadata.get("description", "Imported from Seeed Studio Model Zoo")

        # 2. Upload to storage and register in DB
        db_model = await upload_and_register(
            tfl_bytes=tfl_bytes,
            txt_bytes=txt_bytes,
            model_name=final_name,
            model_version=metadata.get("version", "1.0.0"),
            description=final_desc,
            labels=labels,
            org_id=org_id,
            user_id=user_id,
            firmware_model_id=metadata.get("firmware_model_id"),
        )

        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0)
        logger.info("job_complete", job_type="download_pretrained", job_id=job_id, model_id=db_model["id"])

    except Exception as e:
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.error("job_failed", job_type="download_pretrained", job_id=job_id, error=str(e))
        raise


async def download_github_pretrained_job(job_id: str, user_id: str, org_id: str, architecture: str, resolution: str, custom_desc: str = ""):
    """Download, package, and register a GitHub pretrained model."""
    logger.info("job_start", job_type="download_github_pretrained", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1)

    try:
        from app.domain.model import convert_github_pretrained_model, upload_and_register

        tfl_bytes, txt_bytes, labels, metadata = await convert_github_pretrained_model(architecture, resolution)
        await update_job(job_id, progress=0.6)

        final_name = metadata.get("name", f"{architecture} ({resolution})")
        final_desc = custom_desc if custom_desc else metadata.get("description", "Imported from GitHub Model Zoo")

        db_model = await upload_and_register(
            tfl_bytes=tfl_bytes,
            txt_bytes=txt_bytes,
            model_name=final_name,
            model_version=metadata.get("version", "1.0.0"),
            description=final_desc,
            labels=labels,
            org_id=org_id,
            user_id=user_id,
            firmware_model_id=metadata.get("firmware_model_id"),
        )

        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0)
        logger.info("job_complete", job_type="download_github_pretrained", job_id=job_id, model_id=db_model["id"])

    except Exception as e:
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))
        logger.error("job_failed", job_type="download_github_pretrained", job_id=job_id, error=str(e))
        raise


def _is_uuid(value: object) -> bool:
    """True when *value* is a valid UUID string.

    Used to drop unresolved SD-card folder prefixes (e.g. "00000000" from an
    unconfigured camera) before they reach the AI pipeline, where a non-UUID
    deployment_id raises a Postgres 'invalid input syntax for type uuid' error.
    """
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


# Keys per `.in_()` lookup. 50 hashes of 64 hex chars keep the URL near 3.5 KB, the size of
# the 100-UUID chunks used elsewhere, well under the proxy's request-line limit.
_DEDUP_CHUNK = 50


def unregistered_uploads(svc, candidates: list[dict]) -> list[dict]:
    """The uploaded files with no media row yet in their deployment, by file_hash or gdrive:// path.

    A photo that appears twice in the batch is kept once, at its first occurrence.
    """
    keys = existing_media_keys(svc, candidates)
    seen: set[tuple[str, str, str]] = set()
    fresh: list[dict] = []
    for uf in candidates:
        own = [("path", archived_path(uf))]
        if uf.get("file_hash"):
            own.append(("hash", uf["file_hash"]))
        batch_keys = [(uf["deployment_id"], *k) for k in own]
        if any(k in keys for k in own) or any(k in seen for k in batch_keys):
            continue
        seen.update(batch_keys)
        fresh.append(uf)
    return fresh


def existing_media_keys(svc, candidates: list[dict]) -> set[tuple[str, str]]:
    """Return the ("hash", file_hash) and ("path", file_path) keys the candidates already have.

    Looks up only the candidates' own hashes and gdrive:// paths, per deployment and in chunks,
    so the read stays small however many photos the deployment holds. A full read of the
    deployment stopped at PostgREST's 1,000-row cap and let re-uploads duplicate (#317).
    Soft-deleted rows count, as they always have. A failed lookup skips that chunk's dedup.
    """
    by_dep: dict[str, tuple[set[str], set[str]]] = {}
    for uf in candidates:
        hashes, paths = by_dep.setdefault(uf["deployment_id"], (set(), set()))
        if uf.get("file_hash"):
            hashes.add(uf["file_hash"])
        paths.add(archived_path(uf))

    keys: set[tuple[str, str]] = set()
    for dep in sorted(by_dep):
        for column, values in zip(("file_hash", "file_path"), by_dep[dep]):
            ordered = sorted(values)
            for i in range(0, len(ordered), _DEDUP_CHUNK):
                try:
                    rows = (
                        svc.table("media")
                        .select("file_hash, file_path")
                        .eq("deployment_id", dep)
                        .in_(column, ordered[i : i + _DEDUP_CHUNK])
                        .execute()
                        .data
                        or []
                    )
                except Exception as exc:
                    logger.warning("media_dedup_lookup_failed", deployment_id=dep, column=column, error=str(exc))
                    rows = []
                for r in rows:
                    if r.get("file_hash"):
                        keys.add(("hash", r["file_hash"]))
                    if r.get("file_path"):
                        keys.add(("path", r["file_path"]))
    return keys


def plan_ai_coalescing(dep_ids: list[str], active_jobs: list[dict]) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """Split an upload's deployments by the AI jobs already on them (#284).

    ``active_jobs`` is :func:`app.jobs.store.find_active_ai_jobs`. Returns the deployments
    that need a new job, ``{deployment: queued job it joins}``, and ``{deployment:
    processing job}`` for the new job's deployments that one is already running on, so
    the new job is that run's follow-up. A processing job may already have read its media,
    so it never covers a deployment on its own; a queued one has not.
    """
    queued: dict[str, str] = {}
    processing: dict[str, str] = {}
    for job in active_jobs:
        into = queued if job.get("status") == JobStatus.QUEUED.value else processing
        for d in job.get("deployment_ids") or []:
            into.setdefault(d, job["job_id"])
    new = [d for d in dep_ids if d not in queued]
    covered = {d: queued[d] for d in dep_ids if d in queued}
    following = {d: processing[d] for d in new if d in processing}
    return new, covered, following


async def reserve_ai_job(dep_ids: list[str], user_id: str | None) -> tuple[str | None, list[str], dict[str, str], dict[str, str]]:
    """Create the ``ai_pipeline`` job an upload chunk needs, or find the queued one it joins.

    Returns ``(new job id or None, its deployments, covered, following)`` as in
    :func:`plan_ai_coalescing`. The check and the create run under one lock
    (``services.locks``, across processes through Redis or the database), and the new row is written
    through to Supabase before the lock is let go, so two chunks that arrive together
    cannot both create a job for one deployment (#284).
    """
    from app.services.locks import exclusive  # noqa: PLC0415

    async with exclusive("ai-coalesce", ttl_seconds=60):
        new_dep_ids, covered, following = plan_ai_coalescing(dep_ids, await find_active_ai_jobs())
        if not new_dep_ids:
            return None, new_dep_ids, covered, following
        ai_job_id = await create_job(
            user_id=user_id,
            kind="ai_pipeline",
            label=f"AI analysis — {len(new_dep_ids)} deployment(s)",
            deployment_ids=new_dep_ids,
        )
        await flush_pending_syncs(ai_job_id)
        return ai_job_id, new_dep_ids, covered, following


def build_pipeline_steps() -> list:
    """Build the ordered pipeline step list from the enabled feature flags.

    Returns an empty list when ML/pipeline are disabled (or no per-step flags are on),
    in which case callers skip the AI pipeline entirely. Single source of truth shared by
    the upload job's inline AI phase and the standalone ``auto_annotate_deployments``.
    """
    from app.config import settings
    from app.schemas.pipeline import PipelineStepType

    if not (settings.FF_ML_ENABLED and settings.FF_PIPELINE_ENABLED):
        return []

    steps: list = []
    if settings.FF_MEDIA_REGISTRY_ENABLED:
        steps.append(PipelineStepType.MEDIA_PREP)
    # Gemini presence runs before SpeciesNet and writes its own rows without
    # altering SpeciesNet's, so the two can be compared on the same frames.
    if settings.FF_GEMINI_PRESENCE_ENABLED:
        steps.append(PipelineStepType.GEMINI_PRESENCE)
    if settings.FF_SPECIESNET_ENABLED:
        steps.append(PipelineStepType.SPECIESNET)
        steps.append(PipelineStepType.ANIMAL_CROP)
    if settings.FF_BIOCLIP_ENABLED:
        steps.append(PipelineStepType.BIOCLIP)
    # Evidence fusion reads what every step above wrote, so it always goes last.
    if settings.FF_EVIDENCE_FUSION_ENABLED:
        steps.append(PipelineStepType.EVIDENCE_FUSION)
    return steps


async def auto_annotate_deployments(
    deployment_ids: list[str],
    user_id: str | None = None,
    job_id: str | None = None,
    force: bool = False,
    media_ids: list[str] | None = None,
    pipeline: dict | None = None,
) -> dict[str, str]:
    """Run the AI annotation pipeline on freshly-uploaded deployments (best-effort).

    Enqueued (fire-and-forget) by the upload job after media is registered, so species
    observations populate the Annotations grid without a manual trigger. Step set is
    built from the enabled feature flags, or is ``pipeline``'s (``POST /api/pipeline/run``,
    ``jobs/pipeline_run.py``); failures are logged and returned as ``{deployment: error}``,
    never raised.

    ``run_pipeline`` scopes itself to unannotated media (idempotency guard), so re-runs
    on an already-annotated deployment are cheap no-ops. When ``job_id`` is given, progress is
    reported **per pipeline step** (media-prep → detect → crop → identify) *within* each
    deployment, so the dock/banner climb smoothly instead of sitting at 0% until a whole
    deployment finishes (and the stale-job reaper sees a heartbeat).
    """
    from app.domain.pipeline import run_pipeline
    from app.jobs.pipeline_run import AnnotateRun

    run = AnnotateRun.of(pipeline)
    steps = run.steps
    failed: dict[str, str] = {}
    if not steps:
        return failed

    # Drop unresolved folder prefixes (e.g. "00000000") — they're not real deployments.
    deployment_ids = [d for d in deployment_ids if _is_uuid(d)]

    total = len(deployment_ids)
    # Friendlier labels for the per-step progress messages the dock surfaces.
    step_labels = {
        "media_prep": "Preparing thumbnails",
        "gemini_presence": "Checking frames for animals (Gemini)",
        "speciesnet": "Detecting animals",
        "animal_crop": "Cropping detections",
        "bioclip": "Identifying species",
        "evidence_fusion": "Combining the evidence per frame",
    }
    step_names = [s.value for s in steps]

    started = False

    async def _on_start() -> None:
        # The job turns 'processing' only once it holds its first deployment: until then
        # (deferred, or waiting for a run already on the deployment) later upload chunks
        # still see it 'queued' and join it (#284). Awaited to Supabase, so a chunk that
        # read 'queued' had registered its photos before this run reads the media.
        nonlocal started
        if started or not job_id:
            return
        started = True
        await update_job(job_id, status=JobStatus.PROCESSING, current_phase=ProgressPhase.AI_PIPELINE)
        await flush_pending_syncs(job_id)

    # Heartbeat api_jobs.updated_at across the whole run: a single long step (e.g.
    # SpeciesNet over thousands of images) writes no progress between on_step calls,
    # so without this the KEDA window could elapse mid-inference and scale the GPU
    # worker to 0, killing the job (and the 60-min reaper could fail it). No-op when
    # job_id is None. See app.jobs.store.job_heartbeat.
    async with job_heartbeat(job_id):
        for i, dep_id in enumerate(deployment_ids):
            # Fine-grained progress: overall = (deployments_done + step_fraction) / total. on_step
            # fires at the START of each step, so this advances the bar several times per deployment.
            async def _on_step(step_name: str, step_idx: int, step_total: int, _i: int = i) -> None:
                if not job_id or not step_total or not total:
                    return
                frac = (_i + step_idx / step_total) / total
                label = step_labels.get(step_name, step_name)
                await update_job(job_id, progress=min(0.99, frac), message=f"🔬 {label} — deployment {_i + 1}/{total}")

            # Within a step that reports it (media preparation), so the bar moves during the
            # thumbnails instead of sitting at the step's start (#286).
            async def _on_progress(step_name: str, done: int, step_media: int, _i: int = i) -> None:
                if not job_id or not step_media or not total:
                    return
                step_idx = step_names.index(step_name)
                frac = (_i + (step_idx + done / step_media) / len(steps)) / total
                label = step_labels.get(step_name, step_name)
                await update_job(job_id, progress=min(0.99, frac), message=f"🔬 {label}, {done} of {step_media}, deployment {_i + 1}/{total}")

            try:
                logger.info("auto_annotate_start", deployment_id=dep_id, steps=[s.value for s in steps])
                # Reflect the camera's own EXIF scores as edge observations before the
                # pipeline, as the upload job does, so the Camera AI result exists when
                # the cloud steps run and feeds the detection notifications below (#161).
                # Self-gated on FF_EDGE_REFLECT_ENABLED; best-effort (never raises).
                from app.domain.edge_reflection import reflect_edge_deployment

                await reflect_edge_deployment(dep_id)
                await run_pipeline(
                    deployment_id=dep_id,
                    user_id=user_id,
                    on_step=_on_step if job_id else None,
                    on_progress=_on_progress if job_id else None,
                    on_start=_on_start,
                    force=force,
                    media_ids=media_ids,
                    **run.run_kwargs(),
                )
                await emit_detection_notifications(dep_id)
                # Chain DINOv3 embedding + clustering so "Group by Cluster" has data
                # without a manual per-deployment trigger. Needs the animal crops the
                # pipeline just wrote (ANIMAL_CROP step). Best-effort + gated.
                await auto_embed_deployment(dep_id, user_id=user_id)
                logger.info("auto_annotate_complete", deployment_id=dep_id)
            except Exception as exc:
                logger.warning("auto_annotate_failed", deployment_id=dep_id, error=str(exc))
                failed[dep_id] = str(exc)
            if job_id:
                await update_job(job_id, progress=(i + 1) / total if total else 1.0)
    return failed


async def auto_embed_deployment(deployment_id: str, user_id: str | None = None) -> None:
    """Embed + cluster a deployment's animal crops after annotation (best-effort).

    Gated on ``FF_WILDLIFE_BRAIN_ENABLED``; no-op when the Brain is disabled or
    the deployment has no animal crops yet. A process that can't embed (no ML stack,
    HF_TOKEN or GPU) skips it with one info log and writes no run. Failures are
    logged, never raised, so a missing GPU / vector store never breaks the upload flow.
    """
    from app.config import settings

    if not settings.FF_WILDLIFE_BRAIN_ENABLED:
        return
    from app.domain.wildlife_brain import EmbeddingUnavailableError, embed_and_cluster_deployment

    try:
        t0 = time.monotonic()
        result = await embed_and_cluster_deployment(deployment_id, created_by=user_id)
        duration = time.monotonic() - t0
        images = result.get("image_count") or 0
        logger.info(
            "auto_embed_complete",
            deployment_id=deployment_id,
            images=images,
            clusters=result.get("clusters"),
            # DINOv3 runs on the GPU outside the pipeline steps; its time per frame too (#171).
            duration_seconds=round(duration, 2),
            seconds_per_frame=round(duration / images, 3) if images else None,
        )
    except EmbeddingUnavailableError as exc:
        logger.info("auto_embed_skipped", deployment_id=deployment_id, reason=str(exc))
    except Exception as exc:
        logger.warning("auto_embed_failed", deployment_id=deployment_id, error=str(exc))


async def annotate_deployments_job(
    job_id: str,
    deployment_ids: list[str],
    user_id: str | None = None,
    force: bool = False,
    media_ids: list[str] | None = None,
    pipeline: dict | None = None,
) -> None:
    """Registered (ARQ-routable) AI job: annotate + embed a set of deployments.

    This is the offload target for the upload flow's AI phase. When ``REDIS_URL`` is
    set the upload job enqueues this and it runs on the GPU ``embedding-worker`` (the
    heavy ML image); with no Redis it falls back to running in-process. Either way it
    reports status to ``job_id`` so it appears in the user's Processing history.
    ``POST /api/pipeline/run`` enqueues it too, with its own steps and settings as the
    ``pipeline`` keyword (``jobs/pipeline_run.py``).

    The actual work (``run_pipeline`` per deployment + detection notifications + DINOv3
    embed/cluster) lives in :func:`auto_annotate_deployments`; this is the thin
    job-status wrapper around it. The job stays 'queued' until ``run_pipeline`` holds
    its first deployment, which then marks it 'processing'. A deployment whose run
    failed ends the job ``completed_with_errors`` with that error.
    """
    try:
        failed = await auto_annotate_deployments(deployment_ids, user_id=user_id, job_id=job_id, force=force, media_ids=media_ids, pipeline=pipeline)
        if failed:
            await update_job(
                job_id,
                status=JobStatus.COMPLETED_WITH_ERRORS,
                progress=1.0,
                message=f"AI analysis failed on {len(failed)} deployment(s)",
                error=next(iter(failed.values())),
            )
        else:
            await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message="AI analysis complete")
    except Exception as exc:
        logger.warning("annotate_deployments_job_failed", job_id=job_id, error=str(exc))
        await update_job(job_id, status=JobStatus.FAILED, error=str(exc))


async def upload_drive_images_job(job_id: str, payload: dict):
    """Archive the uploaded originals: to S3 on AWS, to Google Drive on a local backend or the Azure rollback.

    Emits structured ``ProgressEvent``\\s throughout so the frontend can
    render deterministic progress (no string parsing).  Runs through
    three phases: DOWNLOAD → DRIVE_UPLOAD → CLEANUP.  Cleanup must
    finish before the job is marked complete.

    Payload shape::

        {
            "files": [
                {"blob_id": "...", "filename": "...", "timestamp": "..."}
            ],
            "project": {"id": "...", "name": "..."} | None,
            "deployment": {"id": "...", "date": "YYYY-MM-DD"} | None
        }
    """
    import asyncio

    logger.info("job_start", job_type="upload_drive_images", job_id=job_id)

    file_entries = payload.get("files", [])
    total_files = len(file_entries)

    if not file_entries:
        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
            message="No files to process.",
        )
        return

    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05)
    await update_summary(
        job_id,
        total=total_files,
        started_at=datetime.now(timezone.utc),
        test_photos_skipped=int(payload.get("test_photos_skipped") or 0),
    )
    await emit_event(
        job_id,
        ProgressEvent(
            type=EventType.JOB_STARTED,
            phase=ProgressPhase.DOWNLOAD,
            total=total_files,
            message=f"🚀 Starting pipeline for {total_files} images",
        ),
    )

    try:
        from app.services.object_store import archive_service, delete_blob, retrieve_blob

        # Shared mutable state for heartbeat visibility
        last_event_ts = time.monotonic()

        # ── Heartbeat helper (separate async task) ───────────
        async def _heartbeat_loop(phase, get_progress, stop_event):
            """Fires if no event for 10 s — guarantees the UI never stalls."""
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=10)
                    break  # stop was set
                except asyncio.TimeoutError:
                    nonlocal last_event_ts
                    if time.monotonic() - last_event_ts >= 10:
                        c, t = get_progress()
                        await emit_event(
                            job_id,
                            ProgressEvent(
                                type=EventType.HEARTBEAT,
                                phase=phase,
                                current=c,
                                total=t,
                                message=f"Still working… ({c}/{t})",
                            ),
                        )
                        last_event_ts = time.monotonic()

        # ── Phase 1: DOWNLOAD from temporary storage ─────────────
        await start_phase(job_id, ProgressPhase.DOWNLOAD)

        files_with_bytes = []
        download_completed = 0
        sem = asyncio.Semaphore(5)

        async def fetch(idx, entry):
            nonlocal download_completed, last_event_ts
            async with sem:
                content, _ = await retrieve_blob(entry["blob_id"])

                download_completed += 1
                # Budget: download 0.05→0.20, drive-upload 0.20→0.45, register/cleanup
                # →0.50, AI pipeline 0.50→1.0 (the AI phase is the longest, so it owns
                # the bulk of the bar instead of the bar freezing at ~99%).
                progress = 0.05 + (0.15 * (download_completed / total_files))
                await update_job(job_id, progress=min(progress, 0.20))

                if content:
                    await update_summary(job_id, downloaded_inc=1)
                    await emit_event(
                        job_id,
                        ProgressEvent(
                            type=EventType.FILE_SUCCESS,
                            phase=ProgressPhase.DOWNLOAD,
                            current=download_completed,
                            total=total_files,
                            file_index=idx + 1,
                            filename=entry["filename"],
                            message=f"📥 Loaded image {download_completed}/{total_files} from temporary storage ✓",
                        ),
                    )
                else:
                    await update_summary(job_id, failed_inc=1)
                    await emit_event(
                        job_id,
                        ProgressEvent(
                            type=EventType.FILE_FAILURE,
                            phase=ProgressPhase.DOWNLOAD,
                            current=download_completed,
                            total=total_files,
                            file_index=idx + 1,
                            filename=entry["filename"],
                            message=f"⚠️ Image {download_completed}/{total_files} ({entry['filename']}) failed to download",
                        ),
                    )

                last_event_ts = time.monotonic()
                return entry, content

        hb_stop = asyncio.Event()
        hb_task = asyncio.create_task(
            _heartbeat_loop(
                ProgressPhase.DOWNLOAD,
                lambda: (download_completed, total_files),
                hb_stop,
            )
        )

        results = await asyncio.gather(*[fetch(i, e) for i, e in enumerate(file_entries)])

        hb_stop.set()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass

        for entry, content in results:
            if content:
                files_with_bytes.append(
                    {
                        "file_bytes": content,
                        "filename": entry["filename"],
                        "timestamp": entry.get("timestamp"),
                        "project": entry.get("project"),
                        "deployment": entry.get("deployment"),
                        # Parsed EXIF from the upload request — must be forwarded
                        # through this hop or media.exif_metadata ends up None.
                        "exif": entry.get("exif"),
                    }
                )

        await complete_phase(job_id, ProgressPhase.DOWNLOAD)

        if not files_with_bytes:
            logger.warning("drive_upload_no_files_downloaded", job_id=job_id)
            await update_job(
                job_id,
                status=JobStatus.FAILED,
                error="No files could be downloaded from storage",
                message="Failed: could not download any files from temporary storage.",
            )
            return

        # ── Phase 1.5: PREPROCESS (rename files, build folder names) ──
        try:
            from app.domain.photo_preprocessing import preprocess_file_batch

            # Group files by deployment ID
            dep_groups: dict[str, list] = {}
            for f in files_with_bytes:
                dep_id = f.get("deployment", {}).get("id", "unknown")
                dep_groups.setdefault(dep_id, []).append(f)

            # Preprocess each deployment group
            preprocessed_files = []
            for dep_id, group in dep_groups.items():
                deployment = group[0].get("deployment", {})
                project = group[0].get("project", {})
                if project and deployment:
                    dep_folder, proj_folder, group = preprocess_file_batch(group, deployment, project)
                    # Stamp folder names onto every file in this group
                    for f in group:
                        f["_deployment_folder"] = dep_folder
                        f["_project_folder"] = proj_folder
                preprocessed_files.extend(group)

            files_with_bytes = preprocessed_files

            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.PROGRESS,
                    phase=ProgressPhase.DOWNLOAD,
                    message=f"📝 Preprocessed {len(files_with_bytes)} images (renamed & sorted)",
                ),
            )
        except Exception as preprocess_err:
            # Non-fatal: if preprocessing fails, continue with original names
            logger.warning(
                "photo_preprocessing_failed",
                error=str(preprocess_err),
                job_id=job_id,
            )
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.PROGRESS,
                    phase=ProgressPhase.DOWNLOAD,
                    message=f"⚠️ Photo preprocessing skipped: {preprocess_err}",
                ),
            )

        # ── Phase 2: DRIVE UPLOAD ────────────────────────────
        await start_phase(job_id, ProgressPhase.DRIVE_UPLOAD)

        drive = archive_service()
        drive_total = len(files_with_bytes)
        drive_completed = 0
        last_event_ts = time.monotonic()

        async def on_drive_file_event(
            action,
            *,
            filename="",
            folder_name="",
            index=0,
            total=0,
            error="",
        ):
            nonlocal drive_completed, last_event_ts
            last_event_ts = time.monotonic()

            if action == "folder_created":
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FOLDER_CREATED,
                        phase=ProgressPhase.DRIVE_UPLOAD,
                        message=f'📁 Created folder "{folder_name}" in Google Drive',
                    ),
                )
            elif action == "uploaded":
                drive_completed = index
                await update_summary(job_id, uploaded_inc=1)
                progress = 0.20 + (0.25 * (index / total))
                await update_job(job_id, progress=min(progress, 0.45))
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FILE_SUCCESS,
                        phase=ProgressPhase.DRIVE_UPLOAD,
                        current=index,
                        total=total,
                        filename=filename,
                        message=f"☁️ Uploaded {filename} ({index}/{total}) ✓",
                    ),
                )
            elif action == "skipped":
                drive_completed = index
                await update_summary(job_id, skipped_inc=1)
                progress = 0.20 + (0.25 * (index / total))
                await update_job(job_id, progress=min(progress, 0.45))
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FILE_SKIP,
                        phase=ProgressPhase.DRIVE_UPLOAD,
                        current=index,
                        total=total,
                        filename=filename,
                        message=f"⏭️ {filename} ({index}/{total}) already exists (skipped)",
                    ),
                )
            elif action == "failed":
                drive_completed = index
                await update_summary(job_id, failed_inc=1)
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FILE_FAILURE,
                        phase=ProgressPhase.DRIVE_UPLOAD,
                        current=index,
                        total=total,
                        filename=filename,
                        message=f"⚠️ Failed to upload {filename} ({index}/{total}): {error}",
                    ),
                )

        hb_stop2 = asyncio.Event()
        hb_task2 = asyncio.create_task(
            _heartbeat_loop(
                ProgressPhase.DRIVE_UPLOAD,
                lambda: (drive_completed, drive_total),
                hb_stop2,
            )
        )

        stats = await drive.upload_analysis_images(
            files=files_with_bytes,
            file_callback=on_drive_file_event,
        )

        hb_stop2.set()
        try:
            await hb_task2
        except asyncio.CancelledError:
            pass

        await complete_phase(job_id, ProgressPhase.DRIVE_UPLOAD)

        # ── Register uploaded images as media rows ───────────
        # Without this the images live in Google Drive but never appear in the
        # Annotations grid (which queries the `media` table) and the AI pipeline
        # has nothing to run on. One row per newly-uploaded file, pointing at the
        # Drive object via gdrive:// so the media resolver can serve thumbnails.
        import uuid as _uuid

        from app.services.supabase_client import create_service_client

        uploaded = stats.get("files", []) or []
        # The exif-upload path (no media_id) registers media; CamtrapDP (media_id) patches.
        candidates = [uf for uf in uploaded if uf.get("deployment_id") and uf.get("file_id") and not uf.get("media_id")]
        svc = create_service_client()

        # ── Guard 1: dedup. Skip files that already have a media row, by file_hash
        # (the schema's dedup key) OR by gdrive:// path (covers rows lacking a hash,
        # e.g. back-filled). Because upload_file now returns Drive-skipped duplicates
        # too, this also *back-fills* a media row for an image that's in Drive but has
        # no DB row yet — so re-upload is self-healing instead of stranding images.
        media_rows = [
            {
                "id": str(_uuid.uuid4()),
                "deployment_id": uf["deployment_id"],
                "file_path": archived_path(uf),
                "file_name": uf.get("filename") or "image.jpg",
                "file_mediatype": "image/jpeg",
                "timestamp": _normalize_exif_timestamp(uf.get("timestamp")),
                "file_public": False,
                "file_hash": uf.get("file_hash"),
                # Full parsed EXIF from upload time (camera variant, capture
                # settings, NN scores) — None is dropped by the chunk filter below.
                "exif_metadata": uf.get("exif"),
            }
            for uf in unregistered_uploads(svc, candidates)
        ]
        media_created = 0
        if media_rows:
            for i in range(0, len(media_rows), 100):
                chunk = [{k: v for k, v in r.items() if v is not None} for r in media_rows[i : i + 100]]
                try:
                    svc.table("media").insert(chunk).execute()
                    media_created += len(chunk)
                except Exception as exc:
                    # A batch insert is all-or-nothing, so one bad row strands the whole
                    # chunk (and silently leaves images with no media → empty Annotations).
                    # Fall back to per-row inserts so good rows still land and the
                    # offending row is identified.
                    logger.warning("media_register_chunk_failed", error=str(exc), job_id=job_id)
                    for row in chunk:
                        try:
                            svc.table("media").insert(row).execute()
                            media_created += 1
                        except Exception as row_exc:
                            logger.warning(
                                "media_register_failed",
                                error=str(row_exc),
                                file_name=row.get("file_name"),
                                timestamp=row.get("timestamp"),
                                job_id=job_id,
                            )
            logger.info("media_registered", count=media_created, job_id=job_id)
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.PROGRESS,
                    phase=ProgressPhase.DRIVE_UPLOAD,
                    message=f"🗂️ Registered {media_created} image(s) — view them in Annotations",
                ),
            )

            # Reflect the camera's own verdict (the EXIF UserComment scores) as Camera AI
            # observations now that the rows exist: the camera decided in the field, so
            # its result should not wait for the cloud pipeline (minutes on CPU) and must
            # not depend on the run_ai opt-out. Idempotent, so the call in
            # auto_annotate_deployments stays harmless. Best-effort (never raises).
            from app.domain.edge_reflection import reflect_edge_deployment  # noqa: PLC0415

            reflected = 0
            for dep_id in sorted(
                {
                    entry["deployment"]["id"]
                    for entry in file_entries
                    if isinstance(entry.get("deployment"), dict) and _is_uuid(entry["deployment"].get("id"))
                }
            ):
                reflected += await reflect_edge_deployment(dep_id)
            if reflected:
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.PROGRESS,
                        phase=ProgressPhase.DRIVE_UPLOAD,
                        message=f"📟 Camera AI results recorded for {reflected} image(s)",
                    ),
                )

            # NOTE: the AI pipeline is NOT triggered here. It runs once, inline, in the
            # dedicated AI_PIPELINE phase below (after cleanup) so it has proper progress
            # events and the job's final status reflects it. Triggering it here as well
            # caused two concurrent pipelines per deployment (the torch.fx detector race).

        # ── Phase 3: CLEANUP ─────────────────────────────────
        await start_phase(job_id, ProgressPhase.CLEANUP)
        await update_job(job_id, progress=0.47)

        blob_ids = [entry["blob_id"] for entry in file_entries]

        async def _cleanup_blobs():
            nonlocal last_event_ts
            completed = 0
            for bid in blob_ids:
                try:
                    await delete_blob(bid)
                except Exception:
                    pass
                completed += 1

                last_event_ts = time.monotonic()  # keep the stall heartbeat fresh
            return completed

        deleted = await _cleanup_blobs()
        if deleted:
            logger.info("drive_upload_intermediate_files_cleaned", count=deleted)
            # One summary line instead of one event per buffer (which flooded the
            # dock log on small batches, where total // 10 rounded to 0 → emit-every).
            await emit_event(
                job_id,
                ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.CLEANUP, message=f"🧹 Cleaned up {deleted} temporary buffer(s)"),
            )
        await update_job(job_id, progress=0.50)
        await complete_phase(job_id, ProgressPhase.CLEANUP)

        # ── Phase 4: AI PIPELINE (auto-run once per deployment after Drive sync) ─
        # Imports deferred to keep the top-level module lightweight.
        from app.config import settings  # noqa: PLC0415
        from app.domain.pipeline import run_pipeline  # noqa: PLC0415

        _user_id = payload.get("user_id")
        # Unique, real (UUID) deployment IDs present in this upload batch. Unresolved
        # folder prefixes like "00000000" (unconfigured camera) are dropped — they're
        # not real deployments and would crash the pipeline's Postgres queries.
        _dep_ids: list[str] = list(
            {
                entry["deployment"]["id"]
                for entry in file_entries
                if isinstance(entry.get("deployment"), dict) and _is_uuid(entry["deployment"].get("id"))
            }
        )

        # Step set from the enabled flags (same source as auto_annotate_deployments),
        # so this single inline run includes SpeciesNet/BioCLIP/etc. when enabled.
        _steps = build_pipeline_steps()
        # User opt-out from the upload UI (run_ai=false) → skip AI/Brain; the upload +
        # Drive archival still complete. Default true preserves the auto-annotate behaviour.
        _run_ai = payload.get("run_ai", True)
        if _dep_ids and _steps and not _run_ai:
            logger.info("ai_pipeline_skipped_by_request", job_id=job_id, deployments=len(_dep_ids))
        pipeline_errors = 0
        # (AI job id, enqueue_job's route) when another job runs the AI, for the final message.
        ai_queued: tuple[str, str] | None = None
        # Run the AI inline only on a single-container / dev image (no GPU offload).
        # With REDIS_URL set (the ARQ GPU worker) or WORKER_BACKEND=lambda (the REANNZ
        # batch), the heavy AI is offloaded (the `elif` branch below) so this CPU
        # process never imports torch/SpeciesNet.
        if _dep_ids and _steps and _run_ai and not settings.gpu_offload_configured:
            await start_phase(job_id, ProgressPhase.AI_PIPELINE)
            # Record the resolved deployments so the Annotations grid can show a
            # "being processed" banner for them while this inline AI phase runs.
            await set_job_deployments(job_id, _dep_ids)
            # The AI phase owns the tail of the progress bar (0.50 → 1.0): it is by far
            # the longest phase, so the bar keeps moving + logs a line per step instead
            # of freezing at the end of the upload.
            _ai_total = max(1, len(_dep_ids) * len(_steps))
            _ai_done = 0

            for _dep_id in _dep_ids:

                async def _on_step(step_name: str, _i: int, _n: int, _dep=_dep_id) -> None:
                    nonlocal _ai_done
                    await emit_event(
                        job_id,
                        ProgressEvent(
                            type=EventType.PROGRESS,
                            phase=ProgressPhase.AI_PIPELINE,
                            message=f"{_STEP_EMOJI.get(step_name, '🔬')} {_STEP_LABEL.get(step_name, step_name)} — {_dep[:8]}…",
                        ),
                    )
                    await update_job(job_id, progress=min(0.50 + 0.48 * (_ai_done / _ai_total), 0.98))
                    _ai_done += 1

                try:
                    _result = await run_pipeline(
                        deployment_id=_dep_id,
                        steps=_steps,
                        confidence_threshold=0.2,
                        user_id=_user_id,
                        on_step=_on_step,
                    )
                    await emit_detection_notifications(_dep_id)
                    await emit_event(
                        job_id,
                        ProgressEvent(
                            type=EventType.FILE_SUCCESS,
                            phase=ProgressPhase.AI_PIPELINE,
                            message=(f"✅ AI analysis complete — deployment {_dep_id[:8]}: {_result.total_observations} observation(s) created"),
                        ),
                    )
                    # Wildlife Brain: embed + cluster the new animal crops so the
                    # Group → Cluster (embeddings) view populates. No-op unless
                    # FF_WILDLIFE_BRAIN_ENABLED; best-effort (never raises) so a
                    # missing GPU / vector store can't break the upload.
                    if settings.FF_WILDLIFE_BRAIN_ENABLED:
                        await emit_event(
                            job_id,
                            ProgressEvent(
                                type=EventType.PROGRESS,
                                phase=ProgressPhase.AI_PIPELINE,
                                message=f"🧠 Clustering similar images — {_dep_id[:8]}…",
                            ),
                        )
                        await auto_embed_deployment(_dep_id, user_id=_user_id)
                except Exception as _pipeline_err:
                    pipeline_errors += 1
                    logger.warning(
                        "auto_pipeline_failed",
                        deployment_id=_dep_id,
                        error=str(_pipeline_err),
                        job_id=job_id,
                    )
                    await emit_event(
                        job_id,
                        ProgressEvent(
                            type=EventType.FILE_FAILURE,
                            phase=ProgressPhase.AI_PIPELINE,
                            message=f"⚠️ AI analysis failed for deployment {_dep_id[:8]}: {_pipeline_err}",
                        ),
                    )
            await complete_phase(job_id, ProgressPhase.AI_PIPELINE)

        # ── Phase 4 (offloaded): with a Redis-backed GPU worker configured, the
        # heavy AI runs there (the two-container split) instead of in this CPU
        # process. The upload itself is complete; AI is tracked as its own
        # Processing-history job. enqueue_job falls back to in-process if Redis is
        # unreachable, so this never silently drops the analysis. ──
        elif _dep_ids and _steps and _run_ai and settings.gpu_offload_configured:
            from datetime import timedelta  # noqa: PLC0415

            from app.jobs.dispatch import enqueue_job  # noqa: PLC0415

            await start_phase(job_id, ProgressPhase.AI_PIPELINE)

            # Debounced coalescing. A chunked upload sends ~18 requests (10 images each), each
            # firing its own AI job → a queue full of redundant runs. The fix is three parts:
            #   1) Enqueue the AI job **deferred** by ANNOTATE_DEBOUNCE_SECONDS. The api_jobs row
            #      stays 'queued' through that window AND while it waits for a run already on the
            #      deployment (run_pipeline's per-deployment lock); it turns 'processing' only when
            #      it reads its media. So all later chunks (2) find it and reuse it, and when it
            #      runs every image is already registered.
            #   2) Reuse any queued AI job covering the deployment instead of enqueuing again. A
            #      deployment covered only by a 'processing' job gets one follow-up job, which
            #      later chunks join through (2) (#284).
            #   3) reserve_ai_job holds a lock across the check and the create, so concurrent
            #      chunks cannot both create one.
            # Net: one AI run per deployment per upload, plus at most one follow-up for the
            # photos that arrive while it runs.
            ai_job_id, new_dep_ids, covered, following = await reserve_ai_job(_dep_ids, _user_id)
            if ai_job_id:
                route = await enqueue_job(
                    "annotate_deployments_job",
                    ai_job_id,
                    new_dep_ids,
                    _user_id,
                    _defer_by=timedelta(seconds=ANNOTATE_DEBOUNCE_SECONDS),
                )
                ai_queued = (ai_job_id, route)
                follow_note = f", after the run already going (job {next(iter(following.values()))[:8]}) finishes" if following else ""
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FILE_SUCCESS,
                        phase=ProgressPhase.AI_PIPELINE,
                        child_job_id=ai_job_id,
                        message=(
                            f"🛰️ Queued AI analysis for {len(new_dep_ids)} deployment(s) on the AI worker{follow_note} "
                            f"— track it in Processing history (job {ai_job_id[:8]})"
                        ),
                    ),
                )
            else:
                # Everything is already covered — chain the dock onto the existing job so it
                # still tracks the analysis to completion instead of enqueuing a duplicate.
                existing_id = covered[_dep_ids[0]]
                # The job it joins went where enqueue_job sends this one.
                ai_queued = (existing_id, "batch" if settings.WORKER_BACKEND == "lambda" else "arq")
                await emit_event(
                    job_id,
                    ProgressEvent(
                        type=EventType.FILE_SUCCESS,
                        phase=ProgressPhase.AI_PIPELINE,
                        child_job_id=existing_id,
                        message=(
                            f"🛰️ AI analysis already queued for {len(_dep_ids)} deployment(s) "
                            f"(job {existing_id[:8]}) — new images will be included in that run"
                        ),
                    ),
                )
            # No complete_phase here: the AI has only been handed on, and an "ai_pipeline complete"
            # line in the log read as if it had run (#432).

        # What the AI did, for the final message and the job's result (#432). An upload that did not
        # run it says why in its log as well, which is what Processing history shows.
        ai_result, ai_words = upload_ai_outcome(_dep_ids, _steps, _run_ai, ai_queued)
        if ai_result["ai"] == "not_run":
            await emit_event(job_id, ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.AI_PIPELINE, message=f"⏭️ {ai_words}"))

        # ── Thumbnails when the AI does not run soon: they are its first step, so make them here ──
        if thumbnails_need_their_own_job(_dep_ids, _steps, _run_ai, ai_queued[1] if ai_queued else None):
            for _dep_id in _dep_ids:
                await start_thumbnail_backfill(_dep_id, _user_id, delay_s=THUMBNAIL_DEBOUNCE_SECONDS)
            logger.info("thumbnails_queued_by_upload", job_id=job_id, deployments=len(_dep_ids), ai_route=ai_queued[1] if ai_queued else None)

        # ── Final status (Drive sync + AI pipeline done) ──────────────────
        job_data = await get_job(job_id)
        summary = job_data.summary if job_data else None
        failed_count = summary.failed if summary else 0
        uploaded_count = summary.uploaded if summary else 0
        skipped_count = summary.skipped if summary else 0

        final_status = JobStatus.COMPLETED_WITH_ERRORS if (failed_count > 0 or pipeline_errors > 0) else JobStatus.COMPLETED

        if final_status == JobStatus.COMPLETED_WITH_ERRORS:
            issue_parts = []
            if failed_count > 0:
                issue_parts.append(f"{failed_count} Drive error(s)")
            if pipeline_errors > 0:
                issue_parts.append(f"{pipeline_errors} AI error(s)")
            final_msg = f"⚠️ Done with issues — {uploaded_count} uploaded, {skipped_count} skipped, {', '.join(issue_parts)}"
        else:
            final_msg = f"✅ Done: {drive_total} images synced to Drive, {ai_words}"

        await update_job(
            job_id,
            status=final_status,
            progress=1.0,
            message=final_msg,
            result=ai_result,
        )

        logger.info(
            "job_complete",
            job_type="upload_drive_images",
            job_id=job_id,
            **stats,
        )

    except Exception as e:
        await update_job(
            job_id,
            status=JobStatus.FAILED,
            error=str(e),
            message=f"❌ Failed to save the images to storage: {str(e)}",
        )
        logger.error(
            "job_failed",
            job_type="upload_drive_images",
            job_id=job_id,
            error=str(e),
        )
        # Without ARQ, we don't auto-retry.
        return


async def backfill_thumbnails_job(job_id: str, deployment_id: str):
    """Generate thumbnail/preview renditions for a deployment's media (Media Registry)."""
    logger.info("job_start", job_type="backfill_thumbnails", job_id=job_id, deployment_id=deployment_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1, message="Generating thumbnails…")

    async def _progress(done: int, total: int):
        await update_job(job_id, progress=0.1 + 0.9 * done / total, message=f"Generating thumbnails, {done} of {total}")

    try:
        from app.domain.media_registry import backfill_thumbnails

        count = await backfill_thumbnails(deployment_id, progress=_progress)
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Generated {count} thumbnails")
    except Exception as e:
        logger.error("job_failed", job_type="backfill_thumbnails", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


# An upload arrives in chunks of about 10 photos, each its own upload job: its thumbnails job
# waits this long so the later chunks join it instead of starting their own.
THUMBNAIL_DEBOUNCE_SECONDS = 20
# Deployment id -> the thumbnails job waiting to start in this process.
_pending_thumbnails: dict[str, str] = {}


def thumbnails_need_their_own_job(deployment_ids: list[str], steps: list, run_ai: bool, ai_route: str | None = None) -> bool:
    """Whether an upload makes its thumbnails itself instead of leaving them to the AI run.

    They are the AI pipeline's first step (media_prep). An upload whose AI does not run (run_ai
    off, or no AI configured) has nothing else to make them, and one whose AI waits for the next
    GPU run (``ai_route == "batch"``, AWS) would have them hours later. Either way the review grid
    would say "Processing…" with nothing running. The run's media_prep then finds them made.
    """
    from app.config import settings

    ai_runs_soon = bool(steps and run_ai) and ai_route != "batch"
    return bool(deployment_ids) and settings.FF_MEDIA_REGISTRY_ENABLED and not ai_runs_soon


def upload_ai_outcome(deployment_ids: list[str], steps: list, run_ai: bool, queued: tuple[str, str] | None = None) -> tuple[dict[str, str], str]:
    """What an upload's AI did (#432): the job's ``result``, and the words its final message ends with.

    ``queued`` is ``(AI job id, enqueue_job's route)`` when another job runs the AI; without it
    the AI ran in the upload job, unless one of the conditions for running it failed. The
    ``result`` is ``{"ai": "ran"}``, ``{"ai": "queued", "ai_job_id": ...}`` or ``{"ai": "not_run",
    "ai_reason": ...}``; the upload dock reads ``ai_reason``. A job on the GPU batch states the wait
    as the dock does ("Waiting for the next GPU run, usually within 5 hours").
    """
    if not run_ai:
        reason = "turned off for this upload"
    elif not deployment_ids:
        reason = "no photo matched a deployment"
    elif not steps:
        reason = "no AI step enabled"
    elif queued:
        ai_job_id, route = queued
        wait = ""
        if route == "batch":
            usual = usual_batch_wait_minutes()
            wait = f" for the next GPU run, usually within {wait_in_words(usual)}" if usual > 0 else " for the next GPU run"
        return {"ai": "queued", "ai_job_id": ai_job_id}, f"AI analysis queued{wait} (job {ai_job_id[:8]})"
    else:
        return {"ai": "ran"}, "AI analysis complete"
    return {"ai": "not_run", "ai_reason": reason}, f"AI not run ({reason})"


async def start_thumbnail_backfill(deployment_id: str, user_id: str | None, delay_s: float = 0) -> str:
    """Start ``backfill_thumbnails_job`` for one deployment in this process; returns its job id.

    The job carries its owner and deployment, so it shows in Processing history and the review
    grid's "Processing…" covers that deployment while it waits and runs. A job still waiting for
    the deployment is reused; one that has started gets a follow-up, which picks up the photos it
    missed (the backfill only makes the thumbnails that are missing).

    Under ``WORKER_BACKEND=lambda`` the job goes to the ``cpu`` function at once: a task left
    running in this process stops when the invocation returns, so it would never start. Each
    upload chunk then gets its own job, which is harmless for the same reason.
    """
    from app.config import settings
    from app.jobs.runner import enqueue_local_job

    if settings.WORKER_BACKEND == "lambda":
        from app.jobs.dispatch import enqueue_job

        job_id = await create_job(
            user_id=user_id,
            kind="media_prep",
            label=f"Thumbnails for deployment {deployment_id[:8]}",
            deployment_ids=[deployment_id],
        )
        await enqueue_job("backfill_thumbnails_job", job_id, deployment_id)
        return job_id

    waiting = _pending_thumbnails.get(deployment_id)
    if waiting:
        return waiting
    job_id = await create_job(
        user_id=user_id,
        kind="media_prep",
        label=f"Thumbnails for deployment {deployment_id[:8]}",
        deployment_ids=[deployment_id],
    )
    _pending_thumbnails[deployment_id] = job_id

    async def _run() -> None:
        try:
            if delay_s:
                await asyncio.sleep(delay_s)
        finally:
            _pending_thumbnails.pop(deployment_id, None)
        await backfill_thumbnails_job(job_id, deployment_id)

    enqueue_local_job(_run())
    return job_id


async def embed_deployment_job(job_id: str, deployment_id: str, model_name: str | None = None):
    """Embed + cluster a deployment's animal crops (Wildlife Brain / DINOv3)."""
    logger.info("job_start", job_type="embed_deployment", job_id=job_id, deployment_id=deployment_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Starting embedding…")

    async def _progress(pct: float, msg: str):
        await update_job(job_id, progress=pct, message=msg)

    try:
        from app.domain.wildlife_brain import embed_and_cluster_deployment

        result = await embed_and_cluster_deployment(deployment_id, model_name=model_name, progress=_progress)
        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
            message=f"Embedded {result['image_count']} crops → {result['clusters']} clusters",
        )
    except Exception as e:
        logger.error("job_failed", job_type="embed_deployment", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def reprocess_deployment_job(job_id: str, deployment_id: str, model_name: str | None = None):
    """Supersede current runs and re-embed a deployment (Phase 5.5)."""
    logger.info("job_start", job_type="reprocess_deployment", job_id=job_id, deployment_id=deployment_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Reprocessing…")

    async def _progress(pct: float, msg: str):
        await update_job(job_id, progress=pct, message=msg)

    try:
        from app.domain.embedding_lifecycle import reprocess_deployment

        result = await reprocess_deployment(deployment_id, model_name=model_name, progress=_progress)
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Reprocessed {result['image_count']} crops")
    except Exception as e:
        logger.error("job_failed", job_type="reprocess_deployment", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def _queue_reprocess_batches(job_id: str, deployment_ids: list[str], model_name: str | None) -> None:
    """Queue a ``reprocess_deployment_job`` per deployment for the REANNZ batch, then close ``job_id`` (#464).

    The ``cpu`` function cannot run DINOv3, so under ``WORKER_BACKEND=lambda`` each deployment
    waits for the next GPU run as an embed batch of its own, owned by the caller, and supersedes
    its runs at ingest, as a reprocess of that one deployment does.
    """
    from app.jobs.dispatch import enqueue_job

    parent = await get_job(job_id)
    user_id = parent.user_id if parent else None
    job_ids = []
    for deployment_id in deployment_ids:
        label = f"Reprocess deployment {deployment_id[:8]}"
        child = await create_job(user_id=user_id, kind="ai_reprocess", label=label, deployment_ids=[deployment_id])
        await enqueue_job("reprocess_deployment_job", child, deployment_id, model_name)
        job_ids.append(child)
    usual = usual_batch_wait_minutes()
    wait = f", usually within {wait_in_words(usual)}" if usual > 0 else ""
    message = f"Queued {len(job_ids)} deployment(s) for the next GPU run{wait}" if job_ids else "No deployments to reprocess"
    await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=message, result={"job_ids": job_ids})


async def reprocess_project_job(job_id: str, project_id: str, model_name: str | None = None):
    """Reprocess every deployment in a project (Phase 5.5); on AWS, one GPU batch per deployment."""
    from app.config import settings

    logger.info("job_start", job_type="reprocess_project", job_id=job_id, project_id=project_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Reprocessing project…")

    async def _progress(pct: float, msg: str):
        await update_job(job_id, progress=pct, message=msg)

    try:
        from app.domain.embedding_lifecycle import project_deployment_ids, reprocess_project

        if settings.WORKER_BACKEND == "lambda":
            await _queue_reprocess_batches(job_id, await project_deployment_ids(project_id), model_name)
            return
        result = await reprocess_project(project_id, model_name=model_name, progress=_progress)
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Reprocessed {result['deployments']} deployments")
    except Exception as e:
        logger.error("job_failed", job_type="reprocess_project", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def reprocess_all_job(job_id: str, model_name: str | None = None):
    """Platform-wide re-embed (Phase 5.5); on AWS, one GPU batch per deployment. Caller must have confirmed."""
    from app.config import settings

    logger.info("job_start", job_type="reprocess_all", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.02, message="Global re-embed…")

    async def _progress(pct: float, msg: str):
        await update_job(job_id, progress=pct, message=msg)

    try:
        from app.domain.embedding_lifecycle import live_deployment_ids, reprocess_all

        if settings.WORKER_BACKEND == "lambda":
            await _queue_reprocess_batches(job_id, await live_deployment_ids(), model_name)
            return
        result = await reprocess_all(model_name=model_name, dry_run=False, progress=_progress)
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Reprocessed {result['deployments']} deployments")
    except Exception as e:
        logger.error("job_failed", job_type="reprocess_all", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def recompute_al_job(job_id: str, deployment_id: str):
    """Recompute active-learning scores for a deployment (Phase 8)."""
    logger.info("job_start", job_type="recompute_al", job_id=job_id, deployment_id=deployment_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1, message="Scoring media…")

    async def _progress(pct: float, msg: str):
        await update_job(job_id, progress=pct, message=msg)

    try:
        from app.domain.active_learning import recompute_scores

        count = await recompute_scores(deployment_id, progress=_progress)
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Scored {count} media")
    except Exception as e:
        logger.error("job_failed", job_type="recompute_al", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def embeddings_backup_job(job_id: str):
    """Vector-store DR. No-op now that vectors live in Postgres (pgvector) under
    Supabase PITR — there's no separate snapshot to take. Kept so the endpoint +
    job name stay valid; completes immediately.
    """
    logger.info("job_start", job_type="embeddings_backup", job_id=job_id)
    try:
        from app.domain.embedding_lifecycle import backup_embeddings_snapshot

        await backup_embeddings_snapshot()  # no-op (returns None)
        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
            message="No snapshot needed — embeddings live in Postgres (covered by Supabase PITR).",
        )
    except Exception as e:
        logger.error("job_failed", job_type="embeddings_backup", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def embed_deployments_job(job_id: str, deployment_ids: list[str], model_name: str | None = None):
    """Embed and cluster several deployments' crops: the clustering that follows an annotate batch."""
    logger.info("job_start", job_type="embed_deployments", job_id=job_id, deployments=len(deployment_ids))
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Starting embedding…")
    try:
        from app.domain.wildlife_brain import embed_and_cluster_deployment

        images = clusters = 0
        for n, deployment_id in enumerate(deployment_ids):
            result = await embed_and_cluster_deployment(deployment_id, model_name=model_name)
            images += int(result.get("image_count") or 0)
            clusters += int(result.get("clusters") or 0)
            await update_job(job_id, progress=0.05 + 0.9 * (n + 1) / max(len(deployment_ids), 1))
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=f"Embedded {images} crops → {clusters} clusters")
    except Exception as e:
        logger.error("job_failed", job_type="embed_deployments", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def ingest_results_part_job(lease_id: str, job_id: str, part: int):
    """Write one REANNZ results part's rows (``jobs/ingest.py``); the last part finishes the job."""
    from app.jobs.ingest import INGEST_FAILED_MESSAGE, IngestError, ingest_results_part, ingest_stopped
    from app.services.inference_cache import ContractMismatch

    try:
        outcome = await ingest_results_part(lease_id, job_id, int(part))
        logger.info("job_complete", job_type="ingest_results_part", job_id=job_id, part=part, outcome=outcome)
    except Exception as e:
        # The part stays in the object store without its marker. A part that can never be
        # written (missing, or another lease's or contract's) fails the job now; any other
        # error is tried again by the scheduled tick (ingest.released_lease_decision) until
        # BATCH_MAX_ATTEMPTS. Raised either way, so the dead-letter queue still records it.
        logger.error("job_failed", job_type="ingest_results_part", job_id=job_id, part=part, error=str(e))
        if isinstance(e, (IngestError, ContractMismatch)) or await ingest_stopped(lease_id, job_id, int(part), str(e)):
            await update_job(job_id, status=JobStatus.FAILED, error=f"Results part {part} could not be written: {e}", message=INGEST_FAILED_MESSAGE)
        else:
            await update_job(job_id, message=f"Writing results stopped at part {part}; it will be tried again")
        raise


async def finalize_batch_job(lease_id: str, job_id: str):
    """Finish a REANNZ batch job once the cluster has reported and every part is ingested."""
    from app.jobs.ingest import finalize_if_complete

    try:
        await finalize_if_complete(lease_id, job_id)
    except Exception as e:
        logger.error("job_failed", job_type="finalize_batch", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=f"The GPU batch results could not be finished: {e}")
        raise


def _label_check_tuning():
    from app.config import settings
    from app.domain.label_checks import Tuning

    return Tuning(k=settings.LABEL_CHECK_NEIGHBOURS, min_examples=settings.LABEL_CHECK_MIN_EXAMPLES, odd_z=settings.LABEL_CHECK_ODD_Z)


async def label_checks_job(job_id: str, project_id: str):
    """Recompute a project's label checks from its DINOv3 fingerprints (#448); CPU only."""
    from app.domain.label_check_runs import recompute_project
    from app.services.supabase_client import create_service_client

    logger.info("job_start", job_type="label_checks", job_id=job_id, project_id=project_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1, message="Checking labels…")
    try:
        r = await asyncio.to_thread(recompute_project, create_service_client(), project_id, _label_check_tuning())
        await update_job(
            job_id,
            status=JobStatus.COMPLETED,
            progress=1.0,
            message=f"{r.flagged} labels flagged for a second look",
            result={"flagged": r.flagged, "written": r.written, "relabelled": r.relabelled, "deleted": r.deleted},
        )
    except Exception as e:
        logger.error("job_failed", job_type="label_checks", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


async def nightly_label_checks_job(job_id: str, since: str):
    """Recompute the label checks of every project whose labels changed since ``since`` (#448)."""
    from app.domain.label_check_runs import projects_with_changed_labels, recompute_project
    from app.services.supabase_client import create_service_client

    logger.info("job_start", job_type="nightly_label_checks", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Finding changed projects…")
    try:
        svc = create_service_client()
        projects = await asyncio.to_thread(projects_with_changed_labels, svc, since)
        flagged = 0
        for n, project_id in enumerate(projects):
            flagged += (await asyncio.to_thread(recompute_project, svc, project_id, _label_check_tuning())).flagged
            await update_job(job_id, progress=0.05 + 0.9 * (n + 1) / len(projects))
        message = f"{len(projects)} projects checked, {flagged} labels flagged"
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=message, result={"projects": len(projects)})
    except Exception as e:
        logger.error("job_failed", job_type="nightly_label_checks", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


JOBS = [
    convert_model_job,
    train_species_brain_job,
    generate_manifest_job,
    export_camtrapdp_originals_job,
    import_camtrapdp_job,
    download_pretrained_job,
    download_github_pretrained_job,
    upload_drive_images_job,
    annotate_deployments_job,
    backfill_thumbnails_job,
    embed_deployment_job,
    reprocess_deployment_job,
    reprocess_project_job,
    reprocess_all_job,
    recompute_al_job,
    embeddings_backup_job,
    embed_deployments_job,
    ingest_results_part_job,
    finalize_batch_job,
    sync_inat_job,
    label_checks_job,
    nightly_label_checks_job,
]
