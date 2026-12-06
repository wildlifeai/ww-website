# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job function definitions.

``jobs/dispatch.py`` runs each one in this process, on the ``cpu`` function or on the REANNZ
batch. They delegate to domain layer classes for actual business logic.
"""

import asyncio
import hashlib
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import structlog

from app.jobs.gemini_followup import gemini_followup_job
from app.jobs.gps_rewrite import rewrite_gps_job
from app.jobs.inat_sync import sync_inat_job
from app.jobs.rendition_move import move_renditions_job
from app.jobs.store import (
    batch_wait_phrase,
    create_job,
    flush_pending_syncs,
    get_job,
    job_heartbeat,
    update_job,
)
from app.schemas.job import JobStatus, ProgressPhase
from app.services.db_utils import rows_of
from app.services.notifications_service import emit_detection_notifications

logger = structlog.get_logger()


async def convert_model_job(job_id: str, user_id: str, model_id: str):
    """Long-running model conversion. Executed by passing into runner.py.

    Retrieves the uploaded file from the blob store, normalizes/converts it
    to a .TFL binary, uploads to Supabase Storage, and updates the ai_models
    record to 'validated' (or 'failed' on error).

    Idempotency: If the model is already 'validated' or 'deployed', the job
    exits immediately, so a rerun is safe.
    """
    log_ctx: dict[str, Any] = {"job_type": "convert_model", "job_id": job_id, "model_id": model_id}
    logger.info("convert_job_start", **log_ctx)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.1)

    from app.services.supabase_client import create_service_client

    client = create_service_client()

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
        await _append_model_status(client, model_id, job_id, "uploaded")
        logger.info("convert_job_processing", **log_ctx)

        # The convert endpoint stores the upload through blob_store, so read and delete it
        # through blob_store too: store and retrieve on different backends is "file not found".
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

        # 1. Retrieve the uploaded file from the blob store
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
        await _append_model_status(
            client,
            model_id,
            job_id,
            "validated",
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

        # 6. Clean up the blob
        await delete_blob(job_id)

        logger.info("convert_job_complete", file_hash=file_hash, **log_ctx)

    except Exception as e:
        try:
            await _append_model_status(client, model_id, job_id, "failed", error_message=str(e))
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
    """Set ``ai_models.status`` (+ any columns) and append an entry to ``processing_log``.

    A read then a write, not an atomic append, and no entry is lost: a model's log is written
    only by the one job its route enqueued (convert or train), one awaited call at a time, and
    no path runs a job twice (the ``cpu`` function's ``MaximumRetryAttempts: 0``).
    """
    payload = {"status": status, **fields}
    if error_message:
        payload["error_message"] = error_message
    log_entry: dict = {"timestamp": datetime.now(timezone.utc).isoformat(), "status": status, "job_id": job_id}
    if error_message:
        log_entry["error"] = error_message
    if training:
        log_entry["training"] = training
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
    Runs on the ``cpu`` function under ``WORKER_BACKEND=lambda``, in-process otherwise.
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
            # The page downloads from result_url, so a bare storage path would be a dead link:
            # without a signed URL the job fails and says so, as the SD card package does.
            try:
                signed = client.storage.from_("firmware").create_signed_url(path, expires_in=3600)
                result_url = (signed or {}).get("signedURL", "")
            except Exception as exc:
                logger.warning("training_dataset_link_not_signed", job_id=job_id, error=str(exc))
                result_url = ""
            if not result_url:
                raise TrainingError("The dataset ZIP was built, but no download link could be made. Run the export again.")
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
            # The page downloads from result_url, so a bare storage path would be a dead link:
            # without a signed URL the job fails and says so.
            client = create_service_client()
            try:
                signed = client.storage.from_("firmware").create_signed_url(
                    result_path,
                    expires_in=900,  # 15 minutes
                )
                result_url = (signed or {}).get("signedURL", "")
            except Exception as exc:
                logger.warning("manifest_link_not_signed", job_id=job_id, error=str(exc))
                result_url = ""

            if result_url:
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
                    error="Setup_Package.zip was built, but no download link could be made. Generate it again.",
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
    after it is uploaded to the object store's ``exports/`` (``OBJECT_STORE_BACKEND``).
    """
    import tempfile
    from pathlib import Path

    from app.config import settings
    from app.domain import camtrapdp_export as export

    logger.info("job_start", job_type="export_camtrapdp_originals", job_id=job_id)
    if not settings.object_store_configured:
        # Refuse before reading every original from the archive, not at the end.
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
                url = await export.store_export(zip_path, job_id, filename, link_base)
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


def build_pipeline_steps() -> list:
    """Build the ordered pipeline step list from the enabled feature flags.

    Returns an empty list when no model step is on (media prep alone is thumbnails, not AI), in
    which case callers skip the AI pipeline entirely and an upload makes its thumbnails in their
    own job; otherwise the thumbnails (media_prep) come first. Single source of truth shared by
    the upload job's inline AI phase and the standalone ``auto_annotate_deployments``.
    """
    from app.config import settings
    from app.schemas.pipeline import PipelineStepType

    steps: list = [PipelineStepType.MEDIA_PREP]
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
    # No model, no AI: the upload says "no AI step enabled" and the import queues no AI job.
    if all(s == PipelineStepType.MEDIA_PREP for s in steps):
        return []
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
    from app.schemas.pipeline import PipelineStepType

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
    # so without this the 60-min stale-job reaper could fail it mid-inference. No-op when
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
                # Best-effort (never raises).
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
                # A species for the photos only Gemini's box or the motion ROI localised, which
                # no classifier step saw (#165); on AWS the embed job's finalise does this.
                if PipelineStepType.BIOCLIP in steps:
                    from app.domain.crop_recovery import recover_species

                    await recover_species(dep_id)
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

    No-op when the deployment has no animal crops yet. A process that can't embed (no ML
    stack, HF_TOKEN or GPU) skips it with one info log and writes no run. Failures are
    logged, never raised, so a missing GPU / vector store never breaks the upload flow.
    """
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
    """AI job: annotate + embed a set of deployments.

    This is the offload target for the upload flow's AI phase. Under ``WORKER_BACKEND=lambda``
    the upload job enqueues this and it waits in ``api_jobs`` for the REANNZ batch; otherwise the
    upload runs its AI inline. Either way it reports status to ``job_id`` so it appears in the
    user's Processing history.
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


async def upload_images_job(job_id: str, payload: dict):
    """Archive an upload's photos to S3 and register their media rows: ``jobs/upload.py``."""
    from app.jobs.upload import run_upload

    await run_upload(job_id, payload)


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


async def start_thumbnail_backfill(deployment_id: str, user_id: str | None) -> str:
    """Start ``backfill_thumbnails_job`` for one deployment, for the grid's Retry; returns its job id.

    The job carries its owner and deployment, so it shows in Processing history and the review
    grid's "Processing…" covers that deployment while it runs. It makes the thumbnails still
    missing when it reads the deployment's photos.

    Under ``WORKER_BACKEND=lambda`` the job goes to the ``cpu`` function: a task left running in
    this process stops when the invocation returns, so it would never start.
    """
    from app.config import settings

    job_id = await create_job(
        user_id=user_id,
        kind="media_prep",
        label=f"Thumbnails for deployment {deployment_id[:8]}",
        deployment_ids=[deployment_id],
    )
    if settings.WORKER_BACKEND == "lambda":
        from app.jobs.dispatch import enqueue_job

        await enqueue_job("backfill_thumbnails_job", job_id, deployment_id)
    else:
        from app.jobs.runner import enqueue_local_job

        enqueue_local_job(backfill_thumbnails_job(job_id, deployment_id))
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
    phrase = batch_wait_phrase()
    wait = f", {phrase}" if phrase else ""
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


async def embed_deployments_job(job_id: str, deployment_ids: list[str], model_name: str | None = None):
    """Embed and cluster several deployments' crops: the clustering that follows an annotate batch.

    First, a species for each deployment's photos only Gemini's box or the motion ROI localised
    (#165): on AWS from the labels the embed lease computed for them, best-effort."""
    logger.info("job_start", job_type="embed_deployments", job_id=job_id, deployments=len(deployment_ids))
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Starting embedding…")
    try:
        from app.domain.crop_recovery import recover_species
        from app.domain.wildlife_brain import embed_and_cluster_deployment

        images = clusters = 0
        for n, deployment_id in enumerate(deployment_ids):
            await recover_species(deployment_id)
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


async def grouping_fill_in_job(job_id: str):
    """Queue a grouping for the deployments with animal crops and no groups (#652, ``jobs/grouping_fill_in.py``)."""
    from app.jobs.grouping_fill_in import queue_groupings

    logger.info("job_start", job_type="grouping_fill_in", job_id=job_id)
    await update_job(job_id, status=JobStatus.PROCESSING, progress=0.05, message="Finding deployments with no groups…")
    try:
        chosen = await queue_groupings()
        crops = sum(n for _dep, n in chosen)
        logger.info("grouping_fill_in_queued", job_id=job_id, deployments=[dep for dep, _n in chosen], crops=crops)
        message = f"Grouping queued for {len(chosen)} deployment(s), {crops} crops"
        await update_job(job_id, status=JobStatus.COMPLETED, progress=1.0, message=message, result={"deployments": len(chosen)})
    except Exception as e:
        logger.error("job_failed", job_type="grouping_fill_in", job_id=job_id, error=str(e))
        await update_job(job_id, status=JobStatus.FAILED, error=str(e))


JOBS = [
    convert_model_job,
    train_species_brain_job,
    generate_manifest_job,
    export_camtrapdp_originals_job,
    import_camtrapdp_job,
    download_pretrained_job,
    download_github_pretrained_job,
    upload_images_job,
    annotate_deployments_job,
    backfill_thumbnails_job,
    embed_deployment_job,
    reprocess_deployment_job,
    reprocess_project_job,
    reprocess_all_job,
    embed_deployments_job,
    ingest_results_part_job,
    finalize_batch_job,
    sync_inat_job,
    label_checks_job,
    nightly_label_checks_job,
    grouping_fill_in_job,
    move_renditions_job,
    rewrite_gps_job,
    gemini_followup_job,
]
