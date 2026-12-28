# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""The upload job, ``upload_images_job``: what ``POST /api/exif/parse`` buffered, archived and registered.

``domain/upload_intake.py`` buffers each photo in the object store and queues the job;
``definitions.upload_images_job`` runs it here (:func:`run_upload`). One function per phase, in order:
DOWNLOAD the buffered photos, PREPROCESS (name them by capture time), write the deployment's point
into their EXIF GPS where the project records it (#582), ARCHIVE the originals to S3, register their
``media`` rows, CLEANUP the buffer, then the AI (inline on a single-container
image, or queued for the REANNZ batch), the batch's own thumbnails when the AI does not run soon,
and the final status. Each phase emits structured ``ProgressEvent``\\s so the upload dock shows
deterministic progress; the bar runs download 0.05 to 0.20, archive to 0.45, register and cleanup
to 0.50, AI to 1.0.

A failure is written to the job, never raised; there is no automatic retry.
"""

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from postgrest.exceptions import APIError

from app.jobs.definitions import _is_uuid, auto_embed_deployment, build_pipeline_steps
from app.jobs.store import (
    batch_wait_phrase,
    complete_phase,
    create_job,
    emit_event,
    find_active_ai_jobs,
    flush_pending_syncs,
    get_job,
    set_job_deployments,
    start_phase,
    update_job,
    update_summary,
    usual_batch_wait_minutes,
)
from app.schemas.job import EventType, JobStatus, ProgressEvent, ProgressPhase
from app.services.notifications_service import emit_detection_notifications
from app.services.object_store import archived_path

logger = structlog.get_logger()

# Delay before an offloaded AI job runs, so the many per-chunk uploads of one upload collapse
# into a single run (the job stays 'queued' during this window, letting later chunks coalesce
# onto it, and every image is registered before it starts). See _queue_ai.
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

# Keys per `.in_()` lookup. 50 hashes of 64 hex chars keep the URL near 3.5 KB, the size of
# the 100-UUID chunks used elsewhere, well under the proxy's request-line limit.
_DEDUP_CHUNK = 50


async def run_upload(job_id: str, payload: dict):
    """Archive the uploaded originals to S3 (``S3_BUCKET``) and register their media rows.

    Emits structured ``ProgressEvent``\\s throughout so the frontend can
    render deterministic progress (no string parsing). Cleanup must
    finish before the job is marked complete.

    Payload shape::

        {
            "files": [
                {"blob_id": "...", "filename": "...", "timestamp": "...",
                 "project": {"id": "...", "name": "..."} | None,
                 "deployment": {"id": "...", "date": "YYYY-MM-DD", ...} | None, "exif": {...} | None}
            ],
            "user_id": "...",
            "run_ai": true,
            "test_photos_skipped": 0
        }
    """
    logger.info("job_start", job_type="upload_images", job_id=job_id)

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
        heartbeat = _Heartbeat(job_id)

        files_with_bytes = await _download(job_id, file_entries, heartbeat)
        if not files_with_bytes:
            logger.warning("upload_job_no_files_downloaded", job_id=job_id)
            await update_job(
                job_id,
                status=JobStatus.FAILED,
                error="No files could be downloaded from storage",
                message="Failed: could not download any files from temporary storage.",
            )
            return

        files_with_bytes = await _preprocess(job_id, files_with_bytes)
        await _write_gps(job_id, files_with_bytes)
        archive_total = len(files_with_bytes)
        stats = await _archive(job_id, files_with_bytes, heartbeat)
        registered = await _register_media(job_id, stats, file_entries)
        await _cleanup(job_id, file_entries, heartbeat)

        ai = await _ai_phase(job_id, payload, file_entries)

        # What the AI did, for the final message and the job's result (#432). An upload that did not
        # run it says why in its log as well, which is what Processing history shows.
        ai_result, ai_words = upload_ai_outcome(ai.deployment_ids, ai.steps, ai.run_ai, ai.queued)
        if ai_result["ai"] == "not_run":
            await emit_event(job_id, ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.AI_PIPELINE, message=f"⏭️ {ai_words}"))

        # Thumbnails when the AI does not run soon: they are its first step, so make them here.
        if registered and upload_makes_thumbnails(ai.deployment_ids, ai.steps, ai.run_ai, ai.queued[1] if ai.queued else None):
            await make_batch_thumbnails(job_id, registered)

        await _finish(job_id, archive_total, ai.errors, ai_result, ai_words, stats)

    except Exception as e:
        await update_job(
            job_id,
            status=JobStatus.FAILED,
            error=str(e),
            message=f"❌ Failed to save the images to storage: {str(e)}",
        )
        logger.error(
            "job_failed",
            job_type="upload_images",
            job_id=job_id,
            error=str(e),
        )
        # No automatic retry.
        return


# ── Stall heartbeat ──────────────────────────────────────────


class _Heartbeat:
    """A HEARTBEAT event when a phase has been quiet for 10 s, so the UI never stalls.

    A phase calls :meth:`touch` on each event it emits; :meth:`start` and :meth:`stop` run the
    watcher around the phase's long wait.
    """

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.last_event_ts = time.monotonic()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def touch(self) -> None:
        self.last_event_ts = time.monotonic()

    def start(self, phase: ProgressPhase, get_progress) -> None:
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(phase, get_progress, self._stop))

    async def stop(self) -> None:
        self._stop.set()
        try:
            if self._task:
                await self._task
        except asyncio.CancelledError:
            pass

    async def _loop(self, phase, get_progress, stop_event):
        """Fires if no event for 10 s, so the UI never stalls."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=10)
                break  # stop was set
            except asyncio.TimeoutError:
                if time.monotonic() - self.last_event_ts >= 10:
                    c, t = get_progress()
                    await emit_event(
                        self.job_id,
                        ProgressEvent(
                            type=EventType.HEARTBEAT,
                            phase=phase,
                            current=c,
                            total=t,
                            message=f"Still working… ({c}/{t})",
                        ),
                    )
                    self.last_event_ts = time.monotonic()


# ── Phase 1: DOWNLOAD from temporary storage ─────────────────


async def _download(job_id: str, file_entries: list[dict], heartbeat: _Heartbeat) -> list[dict]:
    """Read each buffered photo back; returns the ones that came back, with their bytes."""
    from app.services.object_store import retrieve_blob

    total_files = len(file_entries)
    await start_phase(job_id, ProgressPhase.DOWNLOAD)

    files_with_bytes = []
    download_completed = 0
    sem = asyncio.Semaphore(5)

    async def fetch(idx, entry):
        nonlocal download_completed
        async with sem:
            content, _ = await retrieve_blob(entry["blob_id"])

            download_completed += 1
            # Budget: download 0.05→0.20, archive 0.20→0.45, register/cleanup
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

            heartbeat.touch()
            return entry, content

    heartbeat.start(ProgressPhase.DOWNLOAD, lambda: (download_completed, total_files))
    results = await asyncio.gather(*[fetch(i, e) for i, e in enumerate(file_entries)])
    await heartbeat.stop()

    for entry, content in results:
        if content:
            files_with_bytes.append(
                {
                    "file_bytes": content,
                    "filename": entry["filename"],
                    "timestamp": entry.get("timestamp"),
                    "project": entry.get("project"),
                    "deployment": entry.get("deployment"),
                    # Parsed EXIF from the upload request, which must be forwarded
                    # through this hop or media.exif_metadata ends up None.
                    "exif": entry.get("exif"),
                }
            )

    await complete_phase(job_id, ProgressPhase.DOWNLOAD)
    return files_with_bytes


# ── Phase 1.5: PREPROCESS (name files by capture time) ───────


async def _preprocess(job_id: str, files_with_bytes: list[dict]) -> list[dict]:
    """Name each deployment's photos by capture time; on a failure, keep the names they came with."""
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
                group = preprocess_file_batch(group, deployment)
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
    return files_with_bytes


# ── Phase 1.6: GPS (the deployment's point into the photos' EXIF, #582) ──


async def _write_gps(job_id: str, files_with_bytes: list[dict]) -> None:
    """Write the deployment's point into each photo whose EXIF GPS is off (``domain/exif_gps.py``).

    Only for a project with ``record_gps_in_images`` on and a deployment with coordinates; a photo
    within a metre of the point is left alone. The camera's bytes stay on the file as
    ``camera_bytes``: the archive hashes them, so a photo keeps one key and one ``media.file_hash``
    whatever its GPS. ``exif``, which becomes ``media.exif_metadata``, keeps the camera's values. A
    photo that cannot take the GPS is archived as it came.
    """
    from app.domain.exif_gps import corrected_photo, deployment_point

    def _run() -> tuple[int, int]:
        written = failed = 0
        for f in files_with_bytes:
            point = deployment_point(f.get("deployment"), f.get("project"))
            if point is None:
                continue
            try:
                corrected = corrected_photo(f["file_bytes"], point)
            except Exception as exc:  # noqa: BLE001 - one bad file never sinks the batch
                failed += 1
                logger.warning("upload_gps_not_written", job_id=job_id, filename=f.get("filename"), error=str(exc))
                continue
            if corrected is not None:
                f["camera_bytes"] = f["file_bytes"]
                f["file_bytes"] = corrected
                written += 1
        return written, failed

    written, failed = await asyncio.to_thread(_run)
    if not written and not failed:
        return
    logger.info("upload_gps_written", job_id=job_id, written=written, failed=failed)
    message = f"📍 Wrote the deployment's location into the GPS of {written} image{'s' if written != 1 else ''}"
    if failed:
        message += f"; {failed} could not take it and keep the camera's"
    await emit_event(job_id, ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.DOWNLOAD, message=message))


# ── Phase 2: ARCHIVE ─────────────────────────────────────────


async def _archive(job_id: str, files_with_bytes: list[dict], heartbeat: _Heartbeat) -> dict:
    """Archive the originals (``object_store.archive_service``); returns the archive's stats."""
    from app.services.object_store import archive_service

    await start_phase(job_id, ProgressPhase.ARCHIVE)

    archive = archive_service()
    archive_total = len(files_with_bytes)
    archive_completed = 0
    heartbeat.touch()

    async def on_archive_file_event(
        action,
        *,
        filename="",
        index=0,
        total=0,
        error="",
    ):
        nonlocal archive_completed
        heartbeat.touch()

        if action == "uploaded":
            archive_completed = index
            await update_summary(job_id, uploaded_inc=1)
            progress = 0.20 + (0.25 * (index / total))
            await update_job(job_id, progress=min(progress, 0.45))
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.FILE_SUCCESS,
                    phase=ProgressPhase.ARCHIVE,
                    current=index,
                    total=total,
                    filename=filename,
                    message=f"☁️ Uploaded {filename} ({index}/{total}) ✓",
                ),
            )
        elif action == "skipped":
            archive_completed = index
            await update_summary(job_id, skipped_inc=1)
            progress = 0.20 + (0.25 * (index / total))
            await update_job(job_id, progress=min(progress, 0.45))
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.FILE_SKIP,
                    phase=ProgressPhase.ARCHIVE,
                    current=index,
                    total=total,
                    filename=filename,
                    message=f"⏭️ {filename} ({index}/{total}) already exists (skipped)",
                ),
            )
        elif action == "failed":
            archive_completed = index
            await update_summary(job_id, failed_inc=1)
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.FILE_FAILURE,
                    phase=ProgressPhase.ARCHIVE,
                    current=index,
                    total=total,
                    filename=filename,
                    message=f"⚠️ Failed to upload {filename} ({index}/{total}): {error}",
                ),
            )

    heartbeat.start(ProgressPhase.ARCHIVE, lambda: (archive_completed, archive_total))
    stats = await archive.upload_analysis_images(
        files=files_with_bytes,
        file_callback=on_archive_file_event,
    )
    await heartbeat.stop()

    await complete_phase(job_id, ProgressPhase.ARCHIVE)
    return stats


# ── Register uploaded images as media rows ───────────────────

# Postgres's unique_violation.
_UNIQUE_VIOLATION = "23505"


def _landed_already(exc: Exception) -> bool:
    """True when a row's insert failed because the row is there, written by this job's chunk insert.

    The id is the uuid4 ``_register_media`` just made, so only this job can have written it: the
    chunk insert landed, and a dropped connection lost its answer (#743).
    """
    return isinstance(exc, APIError) and exc.code == _UNIQUE_VIOLATION and "media_pkey" in (exc.message or "")


async def _register_media(job_id: str, stats: dict, file_entries: list[dict]) -> list[dict]:
    """Insert a ``media`` row for each archived photo that has none yet; returns the rows that landed.

    Without this the images live in the archive but never appear in the
    Annotations grid (which queries the `media` table) and the AI pipeline
    has nothing to run on. One row per newly-uploaded file, pointing at the
    archived original's s3:// path so the media resolver can serve thumbnails.
    """
    import uuid as _uuid

    from app.services.supabase_client import create_service_client

    uploaded = stats.get("files", []) or []
    # The exif-upload path (no media_id) registers media; CamtrapDP (media_id) patches.
    candidates = [uf for uf in uploaded if uf.get("deployment_id") and uf.get("file_id") and not uf.get("media_id")]
    svc = create_service_client()

    # ── Guard 1: dedup. Skip files that already have a media row, by file_hash
    # (the schema's dedup key) OR by archived path (covers rows lacking a hash,
    # e.g. back-filled). The archive returns the files it skipped as already there
    # too, so this also back-fills a media row for an original that is archived but
    # has no row yet: a re-upload heals instead of stranding images.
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
            # settings, NN scores); None is dropped by the chunk filter below.
            "exif_metadata": uf.get("exif"),
        }
        for uf in unregistered_uploads(svc, candidates)
    ]
    # The rows that landed: this batch's thumbnails are made from them (#620).
    registered: list[dict] = []
    if media_rows:
        for i in range(0, len(media_rows), 100):
            chunk = [{k: v for k, v in r.items() if v is not None} for r in media_rows[i : i + 100]]
            try:
                svc.table("media").insert(chunk).execute()
                registered.extend(chunk)
            except Exception as exc:
                # A batch insert is all-or-nothing, so one bad row strands the whole
                # chunk (and silently leaves images with no media → empty Annotations).
                # Fall back to per-row inserts so good rows still land and the
                # offending row is identified. A chunk that landed but lost its answer to a
                # dropped connection finds each row there already: those count as registered.
                logger.warning("media_register_chunk_failed", error=str(exc), job_id=job_id)
                landed = 0
                for row in chunk:
                    try:
                        svc.table("media").insert(row).execute()
                        registered.append(row)
                    except Exception as row_exc:
                        if _landed_already(row_exc):
                            registered.append(row)
                            landed += 1
                            continue
                        logger.warning(
                            "media_register_failed",
                            error=str(row_exc),
                            file_name=row.get("file_name"),
                            timestamp=row.get("timestamp"),
                            job_id=job_id,
                        )
                        await _report_unregistered(job_id, row.get("file_name") or "image.jpg")
                if landed:
                    logger.info("media_register_chunk_landed", count=landed, job_id=job_id)
        media_created = len(registered)
        logger.info("media_registered", count=media_created, job_id=job_id)
        await emit_event(
            job_id,
            ProgressEvent(
                type=EventType.PROGRESS,
                phase=ProgressPhase.ARCHIVE,
                message=f"🗂️ Registered {media_created} image(s) — view them in Annotations",
            ),
        )

        await _reflect_edge_results(job_id, file_entries)

        # NOTE: the AI pipeline is NOT triggered here. It runs once, inline, in the
        # dedicated AI_PIPELINE phase (_ai_phase, after cleanup) so it has proper progress
        # events and the job's final status reflects it. Triggering it here as well
        # caused two concurrent pipelines per deployment (the torch.fx detector race).
    return registered


async def _report_unregistered(job_id: str, file_name: str) -> None:
    """Count a photo archived in S3 whose media row did not land as a failed file, so the job ends
    with issues and its log says to upload the photo again, which registers it (Guard 1 above).

    Before this the warning went only to the server log and the job said done: on 16 Dec 2026, while
    staging ran out of Disk IO (ww-backend #489), 56 of 61 photos archived in half an hour got no
    row, and nobody knew until the project was archived (#768).
    """
    try:
        await update_summary(job_id, failed_inc=1)
        await emit_event(
            job_id,
            ProgressEvent(
                type=EventType.FILE_FAILURE,
                phase=ProgressPhase.ARCHIVE,
                filename=file_name,
                message=f"⚠️ {file_name} is stored but did not reach the database: upload it again to add it",
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the database that refused the row may refuse this too
        logger.warning("media_register_report_failed", error=str(exc), file_name=file_name, job_id=job_id)


async def _reflect_edge_results(job_id: str, file_entries: list[dict]) -> None:
    """Record the camera's own verdict (the EXIF UserComment scores) as Camera AI observations.

    Now that the rows exist: the camera decided in the field, so its result should not wait for
    the cloud pipeline (minutes on CPU) and must not depend on the run_ai opt-out. Idempotent,
    so the call in auto_annotate_deployments stays harmless. Best-effort (never raises).
    """
    from app.domain.edge_reflection import reflect_edge_deployment  # noqa: PLC0415

    reflected = 0
    for dep_id in sorted(_real_deployment_ids(file_entries)):
        reflected += await reflect_edge_deployment(dep_id)
    if reflected:
        await emit_event(
            job_id,
            ProgressEvent(
                type=EventType.PROGRESS,
                phase=ProgressPhase.ARCHIVE,
                message=f"📟 Camera AI results recorded for {reflected} image(s)",
            ),
        )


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
    return ts  # already ISO (or unknown), let the DB validate


def unregistered_uploads(svc, candidates: list[dict]) -> list[dict]:
    """The uploaded files with no media row yet in their deployment, by file_hash or archived path.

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

    Looks up only the candidates' own hashes and archived paths, per deployment and in chunks,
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


# ── Phase 3: CLEANUP ─────────────────────────────────────────


async def _cleanup(job_id: str, file_entries: list[dict], heartbeat: _Heartbeat) -> None:
    """Delete the buffered copies; a delete that fails is left for the buffer's expiry."""
    from app.services.object_store import delete_blob

    await start_phase(job_id, ProgressPhase.CLEANUP)
    await update_job(job_id, progress=0.47)

    blob_ids = [entry["blob_id"] for entry in file_entries]

    async def _cleanup_blobs():
        completed = 0
        for bid in blob_ids:
            try:
                await delete_blob(bid)
            except Exception:
                pass
            completed += 1

            heartbeat.touch()  # keep the stall heartbeat fresh
        return completed

    deleted = await _cleanup_blobs()
    if deleted:
        logger.info("upload_job_intermediate_files_cleaned", count=deleted)
        # One summary line instead of one event per buffer (which flooded the
        # dock log on small batches, where total // 10 rounded to 0 → emit-every).
        await emit_event(
            job_id,
            ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.CLEANUP, message=f"🧹 Cleaned up {deleted} temporary buffer(s)"),
        )
    await update_job(job_id, progress=0.50)
    await complete_phase(job_id, ProgressPhase.CLEANUP)


# ── Phase 4: AI PIPELINE (once per deployment after the archive) ──


@dataclass
class _AiPhase:
    """What the AI phase decided and did, for the outcome, the thumbnails and the final status."""

    deployment_ids: list[str]
    steps: list
    run_ai: bool
    errors: int = 0
    # (AI job id, enqueue_job's route) when another job runs the AI, for the final message.
    queued: tuple[str, str] | None = None


async def _ai_phase(job_id: str, payload: dict, file_entries: list[dict]) -> _AiPhase:
    """Run the AI inline, queue it for the REANNZ batch, or neither (run_ai off, no AI, no deployment)."""
    # Imports deferred to keep the top-level module lightweight.
    from app.config import settings  # noqa: PLC0415

    user_id = payload.get("user_id")
    # Unique, real (UUID) deployment IDs present in this upload batch. Unresolved
    # folder prefixes like "00000000" (unconfigured camera) are dropped: they're
    # not real deployments and would crash the pipeline's Postgres queries.
    dep_ids: list[str] = list(_real_deployment_ids(file_entries))

    # Step set from the enabled flags (same source as auto_annotate_deployments),
    # so this single inline run includes SpeciesNet/BioCLIP/etc. when enabled.
    steps = build_pipeline_steps()
    # User opt-out from the upload UI (run_ai=false) → skip AI/Brain; the upload +
    # archive still complete. Default true preserves the auto-annotate behaviour.
    run_ai = payload.get("run_ai", True)
    ai = _AiPhase(deployment_ids=dep_ids, steps=steps, run_ai=run_ai)
    if dep_ids and steps and not run_ai:
        logger.info("ai_pipeline_skipped_by_request", job_id=job_id, deployments=len(dep_ids))
    # Run the AI inline only on a single-container / dev image (no GPU offload).
    # Under WORKER_BACKEND=lambda the heavy AI is offloaded to the REANNZ batch
    # (_queue_ai) so this CPU process never imports torch/SpeciesNet.
    if dep_ids and steps and run_ai and not settings.gpu_offload_configured:
        ai.errors = await _run_ai_inline(job_id, dep_ids, steps, user_id)
    elif dep_ids and steps and run_ai and settings.gpu_offload_configured:
        ai.queued = await _queue_ai(job_id, dep_ids, user_id)
    return ai


async def _run_ai_inline(job_id: str, dep_ids: list[str], steps: list, user_id: str | None) -> int:
    """Run the pipeline and the Wildlife Brain on each deployment here; returns how many failed."""
    from app.domain.pipeline import run_pipeline  # noqa: PLC0415

    pipeline_errors = 0
    await start_phase(job_id, ProgressPhase.AI_PIPELINE)
    # Record the resolved deployments so the Annotations grid can show a
    # "being processed" banner for them while this inline AI phase runs.
    await set_job_deployments(job_id, dep_ids)
    # The AI phase owns the tail of the progress bar (0.50 → 1.0): it is by far
    # the longest phase, so the bar keeps moving + logs a line per step instead
    # of freezing at the end of the upload.
    ai_total = max(1, len(dep_ids) * len(steps))
    ai_done = 0

    for dep_id in dep_ids:

        async def _on_step(step_name: str, _i: int, _n: int, _dep=dep_id) -> None:
            nonlocal ai_done
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.PROGRESS,
                    phase=ProgressPhase.AI_PIPELINE,
                    message=f"{_STEP_EMOJI.get(step_name, '🔬')} {_STEP_LABEL.get(step_name, step_name)} — {_dep[:8]}…",
                ),
            )
            await update_job(job_id, progress=min(0.50 + 0.48 * (ai_done / ai_total), 0.98))
            ai_done += 1

        try:
            result = await run_pipeline(
                deployment_id=dep_id,
                steps=steps,
                confidence_threshold=0.2,
                user_id=user_id,
                on_step=_on_step,
            )
            await emit_detection_notifications(dep_id)
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.FILE_SUCCESS,
                    phase=ProgressPhase.AI_PIPELINE,
                    message=(f"✅ AI analysis complete — deployment {dep_id[:8]}: {result.total_observations} observation(s) created"),
                ),
            )
            # Wildlife Brain: embed + cluster the new animal crops so the
            # Group → Cluster (embeddings) view populates. Best-effort (never
            # raises) so a missing GPU / vector store can't break the upload.
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.PROGRESS,
                    phase=ProgressPhase.AI_PIPELINE,
                    message=f"🧠 Clustering similar images, {dep_id[:8]}…",
                ),
            )
            await auto_embed_deployment(dep_id, user_id=user_id)
        except Exception as pipeline_err:
            pipeline_errors += 1
            logger.warning(
                "auto_pipeline_failed",
                deployment_id=dep_id,
                error=str(pipeline_err),
                job_id=job_id,
            )
            await emit_event(
                job_id,
                ProgressEvent(
                    type=EventType.FILE_FAILURE,
                    phase=ProgressPhase.AI_PIPELINE,
                    message=f"⚠️ AI analysis failed for deployment {dep_id[:8]}: {pipeline_err}",
                ),
            )
    await complete_phase(job_id, ProgressPhase.AI_PIPELINE)
    return pipeline_errors


async def _queue_ai(job_id: str, dep_ids: list[str], user_id: str | None) -> tuple[str, str]:
    """Hand the AI to its own job, which waits for the REANNZ batch; returns (that job's id, its route).

    Under WORKER_BACKEND=lambda the heavy AI waits for the REANNZ batch instead of running in
    this CPU process. The upload itself is complete; AI is tracked as its own Processing-history
    job.
    """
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
    ai_job_id, new_dep_ids, covered, following = await reserve_ai_job(dep_ids, user_id)
    if ai_job_id:
        route = await enqueue_job(
            "annotate_deployments_job",
            ai_job_id,
            new_dep_ids,
            user_id,
            _defer_by=timedelta(seconds=ANNOTATE_DEBOUNCE_SECONDS),
        )
        queued = (ai_job_id, route)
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
        # Everything is already covered: chain the dock onto the existing job so it
        # still tracks the analysis to completion instead of enqueuing a duplicate.
        existing_id = covered[dep_ids[0]]
        # The job it joins waits for the batch, as this one would have.
        queued = (existing_id, "batch")
        await emit_event(
            job_id,
            ProgressEvent(
                type=EventType.FILE_SUCCESS,
                phase=ProgressPhase.AI_PIPELINE,
                child_job_id=existing_id,
                message=(
                    f"🛰️ AI analysis already queued for {len(dep_ids)} deployment(s) (job {existing_id[:8]}) — new images will be included in that run"
                ),
            ),
        )
    # No complete_phase here: the AI has only been handed on, and an "ai_pipeline complete"
    # line in the log read as if it had run (#432).
    return queued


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
    (``services.locks``, across processes through the database), and the new row is written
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


def upload_ai_outcome(
    deployment_ids: list[str], steps: list, run_ai: bool, queued: tuple[str, str] | None = None
) -> tuple[dict[str, str | int], str]:
    """What an upload's AI did (#432): the job's ``result``, and the words its final message ends with.

    ``queued`` is ``(AI job id, enqueue_job's route)`` when another job runs the AI; without it
    the AI ran in the upload job, unless one of the conditions for running it failed. The
    ``result`` is ``{"ai": "ran"}``, ``{"ai": "queued", "ai_job_id": ...}`` or ``{"ai": "not_run",
    "ai_reason": ...}``; the upload dock reads ``ai_reason``. A job on the GPU batch states the wait
    as the dock does ("Waiting for the next GPU run, in about 4 hours"), and its ``result`` adds
    ``usual_wait_minutes``, as the AI job's ``batch_wait`` gives it, for a dock that follows no AI
    job (#602).
    """
    if not run_ai:
        reason = "turned off for this upload"
    elif not deployment_ids:
        reason = "no photo matched a deployment"
    elif not steps:
        reason = "no AI step enabled"
    elif queued:
        ai_job_id, route = queued
        result: dict[str, str | int] = {"ai": "queued", "ai_job_id": ai_job_id}
        wait = ""
        if route == "batch":
            phrase = batch_wait_phrase()
            wait = f" for the next GPU run, {phrase}" if phrase else " for the next GPU run"
            result["usual_wait_minutes"] = usual_batch_wait_minutes()
        return result, f"AI analysis queued{wait} (job {ai_job_id[:8]})"
    else:
        return {"ai": "ran"}, "AI analysis complete"
    return {"ai": "not_run", "ai_reason": reason}, f"AI not run ({reason})"


def _real_deployment_ids(file_entries: list[dict]) -> set[str]:
    """The batch's deployments that are real (UUID) ids, not an unresolved folder prefix."""
    return {
        entry["deployment"]["id"] for entry in file_entries if isinstance(entry.get("deployment"), dict) and _is_uuid(entry["deployment"].get("id"))
    }


# ── Thumbnails when the AI does not run soon ─────────────────


def upload_makes_thumbnails(deployment_ids: list[str], steps: list, run_ai: bool, ai_route: str | None = None) -> bool:
    """Whether an upload job makes its photos' thumbnails itself instead of leaving them to the AI run.

    They are the AI pipeline's first step (media_prep). An upload whose AI does not run (run_ai
    off, or no AI configured) has nothing else to make them, and one whose AI waits for the next
    GPU run (``ai_route == "batch"``, AWS) would have them hours later. Either way the review grid
    would say "Processing…" with nothing running.
    """
    ai_runs_soon = bool(steps and run_ai) and ai_route != "batch"
    return bool(deployment_ids) and not ai_runs_soon


async def make_batch_thumbnails(job_id: str, rows: list[dict]) -> int:
    """Make the thumbnails of the photos one upload job registered, newest first; returns how many.

    Only this batch's photos, in the review grid's order, in the job that registered them: the
    browser sends an upload's photos newest first in batches of about 10, so the top of the grid
    fills first, with no wait for later batches to join a deployment-wide job (#620). A photo
    whose thumbnail fails here is left to the grid's Retry and automatic retry, which run the
    deployment-wide backfill (``definitions.start_thumbnail_backfill``).
    """
    from app.domain.pipeline import MediaPreparationStep  # noqa: PLC0415

    deployments = ",".join(sorted({r["deployment_id"] for r in rows}))
    result = await MediaPreparationStep().run(rows, deployments, {})
    made = result.media_processed - result.errors
    logger.info("thumbnails_made_by_upload", job_id=job_id, made=made, failed=result.errors, deployments=deployments)
    note = f", {result.errors} failed (Retry on the grid makes them)" if result.errors else ""
    await emit_event(
        job_id,
        ProgressEvent(type=EventType.PROGRESS, phase=ProgressPhase.AI_PIPELINE, message=f"🖼️ Thumbnails made for {made} image(s){note}"),
    )
    return made


# ── Final status (archive + AI pipeline done) ────────────────


async def _finish(job_id: str, archive_total: int, pipeline_errors: int, ai_result: dict, ai_words: str, stats: dict) -> None:
    """Mark the job done, with issues when a photo or an AI run failed, and log the archive's stats."""
    job_data = await get_job(job_id)
    summary = job_data.summary if job_data else None
    failed_count = summary.failed if summary else 0
    uploaded_count = summary.uploaded if summary else 0
    skipped_count = summary.skipped if summary else 0

    final_status = JobStatus.COMPLETED_WITH_ERRORS if (failed_count > 0 or pipeline_errors > 0) else JobStatus.COMPLETED

    if final_status == JobStatus.COMPLETED_WITH_ERRORS:
        issue_parts = []
        if failed_count > 0:
            issue_parts.append(f"{failed_count} storage error(s)")
        if pipeline_errors > 0:
            issue_parts.append(f"{pipeline_errors} AI error(s)")
        final_msg = f"⚠️ Done with issues — {uploaded_count} uploaded, {skipped_count} skipped, {', '.join(issue_parts)}"
    else:
        final_msg = f"✅ Done: {archive_total} images stored, {ai_words}"

    await update_job(
        job_id,
        status=final_status,
        progress=1.0,
        message=final_msg,
        result=ai_result,
    )

    logger.info(
        "job_complete",
        job_type="upload_images",
        job_id=job_id,
        **stats,
    )
