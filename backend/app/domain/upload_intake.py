# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""The upload intake behind ``POST /api/exif/parse`` (``routers/exif.py``).

The router reads the request; this module parses each photo's EXIF, binds it to a deployment,
buffers the photos to store in the object store and queues ``upload_images_job``, which archives
the originals to S3 (when ``S3_BUCKET`` is set).

Folder uploads: when the page sends ``paths`` (e.g. ``MEDIA/655BC4E5/IMAGES.000/9DB650A0.JPG``),
the 8-character deployment-id prefix in the folder is matched against Supabase deployments.

The photos arrive as FastAPI ``UploadFile`` objects or as ``services/incoming.IncomingFile``;
this module uses only their ``filename`` and ``read()`` (:class:`Upload`).
"""

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, List, Optional, Protocol, Sequence

import structlog

from app.config import settings
from app.domain.exif import deployment_id_prefix_bounds, is_test_photo, parse_exif_from_bytes, resolve_deployment_source
from app.domain.project_archive import ProjectArchived, archived_deployment_ids
from app.jobs.dispatch import enqueue_job
from app.jobs.store import create_job
from app.services.db_utils import rows_of
from app.services.object_store import store_blob
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

logger = structlog.get_logger()

# On Lambda a request has 30 s, and keys are read from S3, parsed and buffered one photo after
# another. 25 photos of up to 5 MB (#457) keep that well inside the limit with a cold start,
# and stay 2.5 times the 10 the frontend sends per call (UploadContext BATCH_SIZE).
LAMBDA_MAX_IMAGES_PER_REQUEST = 25

# Anon: small cap (also drive a login). Authenticated: a generous per-request ceiling
# (settings.MAX_UPLOAD_IMAGES_PER_REQUEST) so one call can't enqueue an unbounded batch; the
# frontend uploads in chunks of ~10, so this only trips on scripted abuse. Cumulative per-org
# storage quota is enforced separately (see the abuse-prevention plan).
MAX_ANON_IMAGES = 50

# Regex to extract the 8-char deployment prefix from the SD card folder path
# e.g.  MEDIA/655BC4E5/IMAGES.000/file.JPG  →  655BC4E5
_FOLDER_DEP_RE = re.compile(r"MEDIA[/\\]([A-Fa-f0-9]{8})[/\\]", re.IGNORECASE)


# The write check on deployments, ``authz.classify_deployment_access``: ``valid``, ``no_access`` or
# ``not_found`` per id. The router passes it in, so this module needs nothing from the HTTP layer.
ClassifyAccess = Callable[[str, List[str]], Awaitable[dict[str, str]]]


class Upload(Protocol):
    """A photo as the request delivers it: ``UploadFile``, or ``IncomingFile`` for an S3 key."""

    @property
    def filename(self) -> Optional[str]: ...

    async def read(self) -> bytes: ...


@dataclass
class ParsedPhotos:
    """What :func:`parse_photos` read from a request's photos, index-aligned with them."""

    results: list  # per photo: filename, relative_path, exif; the response's "images"
    contents: List[bytes]  # each photo's bytes (a BMP's re-compressed JPEG)
    test_photos_skipped: int
    deployment_ids: set[str]  # full deployment ids the photos name
    folder_prefixes: set[str]  # 8-char folder prefixes, lowercase


def image_limit_refusal(sent: int, signed_in: bool) -> Optional[str]:
    """Why a request of ``sent`` photos is over the per-request cap, or None when it is not.

    Counted before any key is read, so an oversized request is refused at once.
    """
    cap = MAX_ANON_IMAGES if not signed_in else settings.MAX_UPLOAD_IMAGES_PER_REQUEST
    if settings.WW_LAMBDA_ROLE:
        cap = min(cap, LAMBDA_MAX_IMAGES_PER_REQUEST)
    if sent <= cap:
        return None
    who = "Unauthenticated users" if not signed_in else "Each upload request"
    suffix = " Please log in to raise this limit." if not signed_in and cap == MAX_ANON_IMAGES else " Split the upload into smaller batches."
    return f"{who} can submit up to {cap} images per request. You sent {sent}.{suffix}"


def _is_bmp(content: bytes) -> bool:
    """True if the bytes are a Windows BMP (magic ``BM``)."""
    return len(content) >= 2 and content[:2] == b"BM"


def _hex_filename_to_timestamp(filename: str) -> Optional[str]:
    """Decode a firmware hex filename (e.g. 9DB650A0.JPG) into an ISO timestamp.

    The firmware encodes timestamps as ``(unix_seconds << 4) + sub_second``
    in an 8-character hex string.  Shifting right by 4 recovers the second.
    """
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    try:
        value = int(stem, 16)
        seconds = value >> 4
        if seconds < 946684800:  # before year 2000, probably not a real timestamp
            return None
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y:%m:%d %H:%M:%S")
    except (ValueError, OSError):
        return None


async def parse_photos(files: Sequence[Upload], paths: Sequence[str]) -> ParsedPhotos:
    """Read each photo, parse its EXIF and work out the deployment it names.

    ``paths`` holds each photo's relative path from a folder upload, where the page sent them.
    """
    results = []
    file_contents: List[bytes] = []
    test_photos_skipped = 0

    for i, upload in enumerate(files):
        content = await upload.read()
        rel_path = paths[i] if i < len(paths) else None
        filename = upload.filename

        # Raw BMP frames carry no EXIF container. When enabled, re-compress them
        # to JPEG in-pipeline (controlled quality, beats the device's) and bind
        # via folder path + hex-filename timestamp like any other frame. When
        # disabled, ignore them (kept in the arrays for index alignment, but with
        # no deployment_id so the archive step skips them).
        if _is_bmp(content):
            if not settings.FF_BMP_INGEST_ENABLED:
                file_contents.append(content)
                results.append({"filename": filename, "relative_path": rel_path, "exif": {"error": "BMP ingest disabled"}})
                continue
            try:
                from app.services.image_processing import to_jpeg

                content = to_jpeg(content, quality=settings.BMP_JPEG_QUALITY)
                filename = re.sub(r"\.bmp$", ".jpg", filename, flags=re.IGNORECASE) if filename else filename
                parsed: dict = {"deployment_id": None, "converted_from": "bmp"}
            except Exception as exc:
                logger.warning("bmp_convert_failed", filename=upload.filename, error=str(exc))
                file_contents.append(content)
                results.append({"filename": filename, "relative_path": rel_path, "exif": {"error": "BMP conversion failed"}})
                continue
        else:
            parsed = parse_exif_from_bytes(content)
            # A WW500 test photo (no deployment set on the camera) is never uploaded,
            # whatever folder it sits in, so another client cannot store one either.
            # Kept in the arrays for index alignment, flagged and with no deployment,
            # so neither the folder nor an assigned_deployment_id binds it. #287.
            if is_test_photo(parsed):
                test_photos_skipped += 1
                parsed["deployment_id"] = None
                parsed["test_photo"] = True
                file_contents.append(content)
                results.append({"filename": filename, "relative_path": rel_path, "exif": parsed})
                continue

        file_contents.append(content)

        # The card folder holds only an 8-hex prefix of the deployment id; the EXIF
        # tag holds the whole thing and is what the device was actually configured
        # with. EXIF wins; the folder fills in only when there is no tag (a BMP
        # frame, or an image from something other than a WW500). ww-website#140.
        folder_dep_id = None
        if rel_path:
            m = _FOLDER_DEP_RE.search(rel_path)
            if m:
                folder_dep_id = m.group(1).upper()

        dep_id, source = resolve_deployment_source(parsed.get("deployment_id"), folder_dep_id)
        if dep_id:
            parsed["deployment_id"] = dep_id
            parsed["deployment_id_source"] = source

        # Decode hex filename to timestamp if EXIF datetime is missing (the BMP's
        # original .bmp stem still decodes, the extension is irrelevant).
        if not parsed.get("date") and upload.filename:
            hex_ts = _hex_filename_to_timestamp(upload.filename)
            if hex_ts:
                parsed["date"] = hex_ts
                parsed["date_source"] = "hex_filename"

        # The name the browser sent, which the stored photo loses to the capture-time rename: the
        # grid finds the browser's own copy by it until the thumbnail exists (#620).
        if upload.filename:
            parsed["original_file_name"] = upload.filename

        results.append(
            {
                "filename": filename,
                "relative_path": rel_path,
                "exif": parsed,
            }
        )

    # Collect both full UUIDs and 8-char prefixes from folder paths
    deployment_ids: set[str] = set()
    folder_prefixes: set[str] = set()
    for res in results:
        dep_id = res.get("exif", {}).get("deployment_id")
        if dep_id:
            if len(dep_id) == 8:  # 8-char folder prefix
                folder_prefixes.add(dep_id.lower())
            else:
                deployment_ids.add(dep_id)

    return ParsedPhotos(
        results=results,
        contents=file_contents,
        test_photos_skipped=test_photos_skipped,
        deployment_ids=deployment_ids,
        folder_prefixes=folder_prefixes,
    )


async def create_missing_deployments(deployment_ids: List[str], project_id: str, user_id: str) -> List[str]:
    """Create any of ``deployment_ids`` that don't exist yet, REUSING the stamped
    UUID, inside ``project_id``. Returns the ids actually created.

    This backs the frontend "create the SD-card deployment" action: the device
    stamps a Deployment_ID that has no matching row, so binding silently drops the
    frames. Reusing the same UUID means every future upload from that device binds
    automatically. The caller checks write access first, like POST /api/deployments
    (the router's ``assert_write``). A placeholder device is created
    because deployments need a non-null device_id + a unique (start, device_id);
    like every camera it belongs to no organisation (ww-backend#346).
    """
    from app.domain.photo_preprocessing import resolve_timezone  # noqa: F401 (parity w/ create_deployment)

    def _work() -> List[str]:
        svc = create_service_client()
        existing = svc.table("deployments").select("id").in_("id", deployment_ids).execute()
        have = {r["id"] for r in rows_of(existing)}
        to_create = [d for d in deployment_ids if d not in have]
        if not to_create:
            return []

        created: List[str] = []
        for dep_id in to_create:
            device_id = str(uuid.uuid4())
            svc.table("devices").insert(
                {
                    "id": device_id,
                    "bluetooth_id": str(uuid.uuid4()),
                    "name": f"[SD card] {dep_id[:8]}",
                    "modified_by": user_id,
                }
            ).execute()
            svc.table("deployments").insert(
                {
                    "id": dep_id,
                    "project_id": project_id,
                    "device_id": device_id,
                    "setup_by": user_id,
                    "name": f"SD card {dep_id[:8]}",
                    "location_name": f"SD card {dep_id[:8]}",
                    "deployment_start": datetime.now(timezone.utc).isoformat(),
                }
            ).execute()
            created.append(dep_id)
        return created

    return await asyncio.to_thread(_work)


async def start_upload_job(
    *,
    files: Sequence[Upload],
    photos: ParsedPhotos,
    archive: bool,
    user_id: Optional[str],
    assigned_deployment_id: Optional[str],
    run_ai: bool,
    classify_access: ClassifyAccess,
) -> dict:
    """Store the photos and queue the upload job when the request asks for it and can have it.

    Returns the response's ``upload_job``: why nothing was queued, or the queued job. Raises
    :class:`ProjectArchived` when a photo would go into an archived project, and stores nothing.
    """
    if not settings.archive_enabled:
        return {"enabled": False, "reason": "server_disabled"}
    if not archive:
        return {"enabled": False, "reason": "not_requested"}
    if not user_id:
        return {"enabled": True, "status": "error", "error": "Authentication required to archive uploaded photos. Please log in."}
    if not photos.deployment_ids and not photos.folder_prefixes and not assigned_deployment_id:
        return {"enabled": True, "status": "skipped", "reason": "no_deployment_id"}

    try:
        return await _enqueue_upload_job_with_retry(
            files=files,
            file_contents=photos.contents,
            results=photos.results,
            deployment_ids=list(photos.deployment_ids),
            folder_prefixes=list(photos.folder_prefixes),
            user_id=user_id,
            assigned_deployment_id=assigned_deployment_id,
            run_ai=run_ai,
            test_photos_skipped=photos.test_photos_skipped,
            classify_access=classify_access,
        )
    except ProjectArchived:
        raise
    except Exception as exc:
        logger.error("upload_intake_failed", error=str(exc))
        return {
            "enabled": True,
            "status": "error",
            "error": str(exc),
        }


async def _enqueue_upload_job_with_retry(**kwargs) -> dict:
    """Enqueue the upload job, retrying once with a fresh Supabase client after a
    transient transport error. Re-running is safe: a second buffer copy is
    an orphan object at worst, and the job is only created on success."""
    try:
        return await _enqueue_upload_job(**kwargs)
    except Exception as exc:
        if not is_dropped_connection(exc):
            raise
        logger.warning("upload_enqueue_retry", error=str(exc))
        reset_service_client()
        return await _enqueue_upload_job(**kwargs)


async def _enqueue_upload_job(
    *,
    files: Sequence[Upload],
    file_contents: List[bytes],
    results: list,
    deployment_ids: List[str],
    folder_prefixes: Optional[List[str]] = None,
    user_id: Optional[str] = None,
    assigned_deployment_id: Optional[str] = None,
    run_ai: bool = True,
    test_photos_skipped: int = 0,
    classify_access: ClassifyAccess,
) -> dict:
    """Buffer the photos in the object store and enqueue the upload job.

    Returns a dict describing the enqueued job for the API response.
    """

    client = create_service_client()
    context_map = {}
    prefix_to_full_id = {}  # maps 8-char prefix → full UUID

    # ── Look up project names from Supabase ───────────────────────
    # 1. Exact ID lookup for full UUIDs
    if deployment_ids:
        try:
            dep_resp = (
                client.table("deployments")
                .select("id, deployment_start, deployment_end, location_name, latitude, longitude, project_id, projects(id, name)")
                .in_("id", deployment_ids)
                .execute()
            )
            for dep_row in rows_of(dep_resp):
                dep_id = dep_row["id"]
                dep_start = dep_row.get("deployment_start")
                dep_date = dep_start[:10] if dep_start else datetime.now(timezone.utc).strftime("%Y-%m-%d")
                deployment_info = {
                    "id": dep_id,
                    "date": dep_date,
                    "deployment_start": dep_start,
                    "deployment_end": dep_row.get("deployment_end"),
                    "location_name": dep_row.get("location_name", ""),
                    "latitude": dep_row.get("latitude"),
                    "longitude": dep_row.get("longitude"),
                }
                project_info = None
                proj = dep_row.get("projects")
                if proj:
                    project_info = {"id": proj["id"], "name": proj["name"]}

                context_map[dep_id] = {
                    "deployment": deployment_info,
                    "project": project_info,
                }
        except Exception as exc:
            logger.warning("deployment_batch_lookup_failed", error=str(exc))

    # 2. Prefix lookup for 8-char folder-derived IDs. deployments.id is a uuid
    # column, so match a uuid range, not `ilike` (which raises 42883; that error
    # was swallowed below and silently dropped every BMP frame, which binds by
    # folder prefix rather than EXIF). See deployment_id_prefix_bounds.
    if folder_prefixes:
        for prefix in folder_prefixes:
            bounds = deployment_id_prefix_bounds(prefix)
            if not bounds:
                logger.warning("folder_prefix_invalid", prefix=prefix)
                continue
            lo, hi = bounds
            try:
                prefix_resp = (
                    client.table("deployments")
                    .select("id, deployment_start, deployment_end, location_name, latitude, longitude, project_id, projects(id, name)")
                    .gte("id", lo)
                    .lte("id", hi)
                    .limit(1)
                    .execute()
                )
                if prefix_resp.data:
                    dep_row = rows_of(prefix_resp)[0]
                    dep_id = dep_row["id"]
                    dep_start = dep_row.get("deployment_start")
                    dep_date = dep_start[:10] if dep_start else datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    deployment_info = {
                        "id": dep_id,
                        "date": dep_date,
                        "deployment_start": dep_start,
                        "deployment_end": dep_row.get("deployment_end"),
                        "location_name": dep_row.get("location_name", ""),
                        "latitude": dep_row.get("latitude"),
                        "longitude": dep_row.get("longitude"),
                    }
                    project_info = None
                    proj = dep_row.get("projects")
                    if proj:
                        project_info = {"id": proj["id"], "name": proj["name"]}
                    context_map[dep_id] = {
                        "deployment": deployment_info,
                        "project": project_info,
                    }
                    prefix_to_full_id[prefix.upper()] = dep_id
                    logger.info("folder_prefix_resolved", prefix=prefix, full_id=dep_id)
                else:
                    logger.warning("folder_prefix_not_found", prefix=prefix)
            except Exception as exc:
                logger.warning("folder_prefix_lookup_failed", prefix=prefix, error=str(exc))

    # ── Access enforcement + manual assignment ───────────────────
    # Resolution above uses the service client (bypasses RLS), so enforce access here: images
    # must never attach to a deployment the caller can't reach. Classify every resolved
    # deployment; block the no-access ones, and for unresolved/not-found images fall back to the
    # user's explicit assignment (a deployment they picked or just created in the upload flow).
    blocked_ids: set[str] = set()
    if user_id and context_map:
        access = await classify_access(user_id, list(context_map.keys()))
        blocked_ids = {dep_id for dep_id, status in access.items() if status == "no_access"}

    valid_assigned_id: Optional[str] = None
    if assigned_deployment_id and user_id:
        assign_status = await classify_access(user_id, [assigned_deployment_id])
        if assign_status.get(assigned_deployment_id) == "valid":
            valid_assigned_id = assigned_deployment_id
            if assigned_deployment_id not in context_map:
                # Load the assigned deployment's context, as for the deployments above.
                try:
                    a_resp = (
                        client.table("deployments")
                        .select("id, deployment_start, deployment_end, location_name, latitude, longitude, project_id, projects(id, name)")
                        .eq("id", assigned_deployment_id)
                        .limit(1)
                        .execute()
                    )
                    if a_resp.data:
                        dep_row = rows_of(a_resp)[0]
                        dep_start = dep_row.get("deployment_start")
                        dep_date = dep_start[:10] if dep_start else datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        proj = dep_row.get("projects")
                        context_map[assigned_deployment_id] = {
                            "deployment": {
                                "id": assigned_deployment_id,
                                "date": dep_date,
                                "deployment_start": dep_start,
                                "deployment_end": dep_row.get("deployment_end"),
                                "location_name": dep_row.get("location_name", ""),
                                "latitude": dep_row.get("latitude"),
                                "longitude": dep_row.get("longitude"),
                            },
                            "project": {"id": proj["id"], "name": proj["name"]} if proj else None,
                        }
                except Exception as exc:
                    logger.warning("assigned_deployment_lookup_failed", error=str(exc))
        else:
            logger.warning("assigned_deployment_not_accessible", deployment_id=assigned_deployment_id)

    blocked_list = sorted(blocked_ids)

    # An archived project takes no new photos (#657): refuse the whole request before anything is
    # buffered. The deployments the caller cannot reach are left out, as they get no photos.
    targets = [dep_id for dep_id in context_map if dep_id not in blocked_ids]
    if targets and await asyncio.to_thread(archived_deployment_ids, client, targets):
        raise ProjectArchived()

    # ── Buffer the photos in the object store ────────────────────
    max_size = settings.UPLOAD_MAX_FILE_SIZE_MB * 1024 * 1024
    storage_entries = []

    sem = asyncio.Semaphore(10)

    async def _process_file(i: int, upload: Upload, content: bytes):
        if len(content) > max_size:
            logger.warning(
                "file_too_large_to_archive",
                filename=upload.filename,
                size_bytes=len(content),
            )
            return None

        exif_data = results[i].get("exif", {}) if i < len(results) else {}
        # Test photos were flagged by parse_photos; never store one, not even under an assignment.
        if exif_data.get("test_photo"):
            return None
        # Prefer the post-conversion filename (BMP→.jpg) recorded in results.
        out_filename = (results[i].get("filename") if i < len(results) else None) or upload.filename
        file_dep_id = exif_data.get("deployment_id")

        # Resolve 8-char folder prefix to full UUID (None if it matched no real deployment).
        if file_dep_id and len(file_dep_id) == 8:
            file_dep_id = prefix_to_full_id.get(file_dep_id.upper())

        # Block: the resolved deployment exists but the caller has no access, never attach.
        if file_dep_id and file_dep_id in blocked_ids:
            logger.info("file_blocked_no_access", filename=upload.filename, deployment_id=file_dep_id)
            return None

        # Unresolved (no id, unknown prefix, or not in the DB) → use the caller's explicit
        # assignment when they provided one; otherwise skip (unchanged behaviour).
        if not file_dep_id or file_dep_id not in context_map:
            if valid_assigned_id:
                file_dep_id = valid_assigned_id
            else:
                logger.info("file_skipped_no_deployment_id", filename=upload.filename)
                return None

        file_context = context_map.get(file_dep_id)
        if not file_context:
            return None

        blob_id = str(uuid.uuid4())

        async with sem:
            await store_blob(blob_id, content, metadata={})
            uploaded = True

        return {
            "blob_id": blob_id,
            "filename": out_filename,
            "timestamp": exif_data.get("date"),
            "project": file_context["project"],
            "deployment": file_context["deployment"],
            "newly_uploaded": uploaded,
            # Full parsed EXIF (already JSON-safe), threaded through the upload
            # job onto media.exif_metadata so camera variant, capture settings
            # and on-device NN scores survive past this request.
            "exif": exif_data or None,
        }

    tasks = [_process_file(i, upload, content) for i, (upload, content) in enumerate(zip(files, file_contents))]
    results_list = await asyncio.gather(*tasks)

    for res in results_list:
        if res:
            storage_entries.append(res)

    if not storage_entries:
        return {
            "enabled": True,
            "status": "skipped",
            "reason": "no_access" if blocked_list else "no_files_stored",
            "blocked_deployments": blocked_list,
        }

    # ── Enqueue the job ──────────────────────────────────────────
    job_id = await create_job(
        user_id=user_id,
        kind="upload",
        label=f"Upload — {len(storage_entries)} file{'s' if len(storage_entries) != 1 else ''}",
    )

    payload = {
        "files": storage_entries,
        "user_id": user_id,
        # Gate the post-upload AI/Brain phase (upload_images_job reads this).
        "run_ai": run_ai,
        # Counted into the job summary; the files themselves never reach the job.
        "test_photos_skipped": test_photos_skipped,
    }

    try:
        await enqueue_job("upload_images_job", job_id, payload)
    except Exception as exc:
        logger.error("upload_enqueue_failed", job_id=job_id, error=str(exc))
        return {
            "enabled": True,
            "status": "error",
            "error": "Failed to queue asynchronous upload job",
        }

    dup_count = sum(1 for e in storage_entries if not e.get("newly_uploaded"))

    return {
        "enabled": True,
        "job_id": job_id,
        "status": "queued",
        "file_count": len(storage_entries),
        "duplicates_skipped": dup_count,
        "blocked_deployments": blocked_list,
    }
