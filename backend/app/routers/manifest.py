# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Manifest generation endpoints — async via job queue.

POST /api/manifest/generate → enqueues job, returns {job_id}
"""

from fastapi import APIRouter, Depends, Request

from app.authz import assert_manifest_access
from app.dependencies import get_optional_user
from app.jobs.dispatch import enqueue_job
from app.jobs.store import create_job
from app.middleware.rate_limit import limiter
from app.schemas.common import ApiMeta, ApiResponse
from app.schemas.job import JobCreateResponse
from app.schemas.manifest import ManifestRequest

router = APIRouter(prefix="/api/manifest", tags=["manifest"])


@router.post("/generate")
@limiter.limit("10/minute")
async def generate_manifest(
    body: ManifestRequest,
    request: Request,
    user=Depends(get_optional_user),
):
    """Enqueue a MANIFEST.zip generation job.

    Returns a job_id for polling via GET /api/jobs/{id}. A project's model, or an
    organisation's own model, is packaged only for a caller who may read it
    (``authz.assert_manifest_access``); the job belongs to the signed-in caller.
    """
    await assert_manifest_access(user, body.model_source, project_id=body.project_id, org_model_id=body.org_model_id)
    job_id = await create_job(
        user_id=getattr(user, "id", None),
        kind="manifest",
        label="Generate MANIFEST.zip",
    )

    await enqueue_job("generate_manifest_job", job_id, body.model_dump())

    return ApiResponse(
        data=JobCreateResponse(job_id=job_id).model_dump(),
        meta=ApiMeta(request_id=getattr(request.state, "request_id", None)),
    )
