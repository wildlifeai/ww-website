# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""EXIF parsing endpoint, sync (small payload, fast response).

POST /api/exif/parse accepts uploaded JPEG files and returns their parsed EXIF data.
The frontend uses exifr browser-side by default; this is the server-side fallback
for custom firmware EXIF tags.

When the server has an archive (``S3_BUCKET``), the photos are also buffered in the
object store and an async job is enqueued to archive them to S3. The intake itself
(parsing, binding to deployments, buffering, queueing the job) is ``domain/upload_intake.py``;
this router reads the request, checks who may do what and shapes the response. Photos bound for
an archived project are refused whole, ``409 PROJECT_ARCHIVED`` (#657).
"""

from typing import List, Optional

import structlog
from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from app.authz import assert_write, classify_deployment_access
from app.dependencies import get_optional_user, is_email_confirmed
from app.domain.project_archive import ProjectArchived, refuse_if_archived
from app.domain.upload_intake import create_missing_deployments, image_limit_refusal, parse_photos, start_upload_job
from app.middleware.rate_limit import limiter
from app.schemas.common import ApiMeta, ApiResponse
from app.services.incoming import IncomingError, incoming_files

logger = structlog.get_logger()

router = APIRouter(prefix="/api/exif", tags=["exif"])


@router.post("/parse")
@limiter.limit("30/minute")
async def parse_exif(
    request: Request,
    files: List[UploadFile] = File([]),
    files_key: List[str] = Form([]),
    paths: List[str] = Form([]),
    project_id: Optional[str] = Form(None),
    deployment_id: Optional[str] = Form(None),
    assigned_deployment_id: Optional[str] = Form(None),
    archive: bool = Form(False),
    # The old name of `archive`, for a page still on the previous release: remove in #564's Docs step.
    upload_to_drive: bool = Form(False, deprecated=True),
    run_ai: bool = Form(True),
    auto_create_deployment: bool = Form(False),
    authorization: Optional[str] = Header(None),
):
    """Parse EXIF metadata from one or more uploaded JPEG files.

    Optionally uploads images to Supabase Storage and enqueues the
    async job that archives the originals to S3 (when ``S3_BUCKET`` is set).

    Form fields
    -----------
    files : List[UploadFile]
        JPEG image files to analyse.
    paths : List[str], optional
        Relative paths from folder upload (e.g. ``MEDIA/655BC4E5/IMAGES.000/file.JPG``).
        Used to extract deployment IDs from the SD card folder hierarchy.
    project_id : str, optional
        User-selected project ID the photos belong to.
    deployment_id : str, optional
        User-selected deployment ID the photos belong to.
    archive : bool, optional
        Whether to store the photos: enqueue the upload job, which archives the originals
        (default ``False``). ``upload_to_drive`` is its old name, accepted for one release.
    run_ai : bool, optional
        Whether to run the AI pipeline + Wildlife Brain after upload (default ``True``).
        ``False`` uploads/archives only — no SpeciesNet/embedding.
    """
    archive = archive or upload_to_drive
    user = await get_optional_user(authorization)

    # ── 0. Per-request image cap (anti-abuse), counted before any key is read ──
    refusal = image_limit_refusal(len(files) + len(files_key), signed_in=bool(user))
    if refusal:
        return JSONResponse(
            status_code=403,
            content={"error": {"code": "IMAGE_LIMIT_EXCEEDED", "message": refusal}},
        )

    # Files sent straight to S3 arrive as keys (services/incoming.py), after any in the body.
    try:
        files = await incoming_files(getattr(user, "id", None) if user else None, files, files_key)
    except IncomingError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    if not files:
        raise HTTPException(status_code=422, detail="Send at least one file.")

    # Block storage-consuming uploads for authenticated-but-unverified accounts
    # (anonymous EXIF-only parsing without the archive is still allowed up to the cap).
    if user and archive and not is_email_confirmed(user):
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "code": "EMAIL_NOT_CONFIRMED",
                    "message": "Please confirm your email address before uploading images.",
                }
            },
        )

    # ── 1. Parse EXIF from each file and find its deployment ─────
    photos = await parse_photos(files, paths)

    # ── 2. Auto-create missing deployments (reuse the stamped UUID) ──
    # The device stamps a Deployment_ID that has no row yet, so binding drops the
    # frames. When the user opts in (+ picks a project), create those deployments
    # reusing the same UUID so this and every future upload binds.
    auto_created: list[str] = []
    if auto_create_deployment and project_id and user and photos.deployment_ids:
        try:
            await assert_write(user.id, project_id=project_id)  # 404 unreadable, 403 below member
            await refuse_if_archived(project_ids=[project_id])  # 409 PROJECT_ARCHIVED (#657)
            auto_created = await create_missing_deployments(list(photos.deployment_ids), project_id, user.id)
            if auto_created:
                logger.info("auto_created_deployments", ids=auto_created, project_id=project_id)
        except (HTTPException, ProjectArchived):
            raise
        except Exception as exc:
            logger.error("auto_create_deployments_failed", error=str(exc))
            return JSONResponse(
                status_code=400,
                content={"error": {"code": "AUTO_CREATE_FAILED", "message": str(exc)}},
            )

    # ── 3. Store the photos and queue the upload job ─────────────
    upload_job_info = await start_upload_job(
        files=files,
        photos=photos,
        archive=archive,
        user_id=user.id if user else None,
        assigned_deployment_id=assigned_deployment_id,
        run_ai=run_ai,
        classify_access=classify_deployment_access,
    )

    return ApiResponse(
        data={
            "images": photos.results,
            "upload_job": upload_job_info,
            "auto_created_deployments": auto_created,
            "test_photos_skipped": photos.test_photos_skipped,
        },
        meta=ApiMeta(request_id=getattr(request.state, "request_id", None) if request else None),
    )
