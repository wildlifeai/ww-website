# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""AI pipeline router: a thin HTTP layer.

Provides endpoints for:
- Queueing AI inference pipeline runs on deployments, as jobs

All business logic is delegated to domain/ modules.
"""

import structlog
from fastapi import APIRouter, Depends, Request

from app.authz import assert_write
from app.dependencies import get_verified_user
from app.domain.pipeline import PipelineBusyError
from app.domain.project_archive import refuse_if_archived
from app.jobs.pipeline_run import start_pipeline_run
from app.middleware.rate_limit import limiter
from app.schemas.common import ApiError, ApiMeta, ApiResponse
from app.schemas.pipeline import PipelineRunRequest

logger = structlog.get_logger()

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])

# ── Pipeline Execution ───────────────────────────────────────────────


@router.post("/run")
@limiter.limit("10/minute")
async def run_inference_pipeline(
    request: Request,
    body: PipelineRunRequest,
    user=Depends(get_verified_user),
):
    """Queue an AI inference pipeline run on a deployment and answer with its job.

    The job runs the given steps (e.g. media prep, SpeciesNet) on the deployment's media
    and writes observations with source_type='ai'; follow it with ``GET /api/jobs/{id}``.
    On AWS it waits for the next REANNZ GPU batch. ``409 PROJECT_ARCHIVED`` in an archived project.

    Requires authentication.
    """
    req_id = getattr(request.state, "request_id", None)
    # Object-level authz: the pipeline writes with the service role (RLS-bypassing), so the
    # caller must be able to change this deployment's project (project_member or above).
    await assert_write(user.id, deployment_id=body.deployment_id)
    # An archived project takes no new AI work: 409 PROJECT_ARCHIVED (#657).
    await refuse_if_archived(deployment_ids=[body.deployment_id])

    try:
        job_id = await start_pipeline_run(body, user.id)
        return ApiResponse(
            data={"job_id": job_id, "status": "queued", "deployment_id": body.deployment_id},
            meta=ApiMeta(request_id=req_id),
        )
    except PipelineBusyError as e:
        return ApiResponse(
            error=ApiError(code="PIPELINE_BUSY", message=f"{e}. Try again when it finishes.", retryable=True),
            meta=ApiMeta(request_id=req_id),
        )
    except ValueError as e:
        return ApiResponse(
            error=ApiError(code="INVALID_REQUEST", message=str(e)),
            meta=ApiMeta(request_id=req_id),
        )
    except Exception as e:
        logger.error("pipeline_run_error", error=str(e), deployment_id=body.deployment_id)
        return ApiResponse(
            error=ApiError(
                code="PIPELINE_ERROR",
                message=f"Could not queue the pipeline run: {e}",
                retryable=True,
            ),
            meta=ApiMeta(request_id=req_id),
        )
