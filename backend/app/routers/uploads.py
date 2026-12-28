# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Direct-to-S3 uploads: the browser asks for presigned POSTs, then sends the endpoint keys.

GET /api/uploads/config says how this server takes files: ``s3`` (presign, then send
``<field>_key`` form fields) or ``multipart`` (today's request bodies). POST
/api/uploads/presign returns one presigned POST per file under ``incoming/<user>/<upload>/``,
refused by S3 above the purpose's size cap. ``services/incoming.py`` reads the keys back.
Photos for an assigned deployment name it, and one in an archived project is refused (#657).

POST /api/uploads/already-uploaded says, before an upload starts, which of the photos are already in
their deployment (``domain/upload_precheck.py``, #749).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.authz import assert_access, classify_deployment_access
from app.config import settings
from app.dependencies import get_current_user, get_verified_user, require_not_demo
from app.domain import upload_precheck
from app.domain.project_archive import refuse_if_archived
from app.middleware.rate_limit import limiter
from app.services import object_store
from app.services.incoming import incoming_prefix
from app.services.supabase_client import create_service_client

router = APIRouter(prefix="/api/uploads", tags=["uploads"])

PRESIGN_TTL_SECONDS = 900
MAX_FILES_PER_PRESIGN = 500
Purpose = Literal["photos", "camtrapdp", "model"]


def size_cap(purpose: str) -> int:
    """The largest file each upload endpoint takes, in bytes."""
    if purpose == "photos":
        return settings.UPLOAD_MAX_FILE_SIZE_MB * 1024 * 1024
    return 50 * 1024 * 1024  # CamtrapDP packages (domain/camtrapdp.py MAX_UPLOAD_BYTES) and model files


def safe_name(name: str) -> str:
    """A file name safe as the last segment of a key (the endpoint reads it back as the filename)."""
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip(" .")
    return cleaned[:120] or "file"


class PresignFile(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    size: int = Field(..., ge=1)
    content_type: str = Field("application/octet-stream", max_length=127)


class PresignRequest(BaseModel):
    purpose: Purpose
    files: list[PresignFile] = Field(..., min_length=1, max_length=MAX_FILES_PER_PRESIGN)
    deployment_id: str | None = Field(None, description="The deployment the files are assigned to, if any (`assigned_deployment_id`).")


@router.get("/config")
async def upload_config(user=Depends(get_current_user)):
    """How this server takes uploaded files."""
    mode = "s3" if settings.OBJECT_STORE_BACKEND == "s3" else "multipart"
    return {"mode": mode, "max_bytes": {p: size_cap(p) for p in ("photos", "camtrapdp", "model")}}


@router.post("/presign", dependencies=[Depends(require_not_demo)])
@limiter.limit("120/minute")
async def presign(request: Request, body: PresignRequest, user=Depends(get_verified_user)):
    """One presigned POST per file; send each file to its ``url`` with its ``fields``, then the ``key`` to the endpoint.

    For an account with a confirmed email, as every route that stores files (#794). The website
    presigns once per batch of an upload, so the limit is well above a large upload's rate.

    ``409 PROJECT_ARCHIVED`` when ``deployment_id`` is in an archived project."""
    if settings.OBJECT_STORE_BACKEND != "s3":
        raise HTTPException(status_code=404, detail="This server takes files in the request body.")
    if body.deployment_id:
        await assert_access(user.id, deployment_id=body.deployment_id)  # 404 for one the caller cannot see
        await refuse_if_archived(deployment_ids=[body.deployment_id])
    cap = size_cap(body.purpose)
    too_big = [f.name for f in body.files if f.size > cap]
    if too_big:
        raise HTTPException(status_code=413, detail=f"Over {cap // (1024 * 1024)} MB: {', '.join(too_big[:5])}")
    upload_id = str(uuid.uuid4())
    out = []
    for n, f in enumerate(body.files):
        key = f"{incoming_prefix(user.id)}{upload_id}/{n}-{safe_name(f.name)}"
        post = object_store.presign_post(key, cap, PRESIGN_TTL_SECONDS, f.content_type)
        out.append({"key": key, "url": post["url"], "fields": post["fields"]})
    return {"upload_id": upload_id, "files": out}


class PrecheckDeployment(BaseModel):
    deployment_id: str = Field(..., min_length=36, max_length=36)
    file_hashes: list[str] = Field(..., max_length=upload_precheck.MAX_HASHES)


class PrecheckRequest(BaseModel):
    deployments: list[PrecheckDeployment] = Field(..., min_length=1, max_length=100)


@router.post("/already-uploaded")
async def already_uploaded(body: PrecheckRequest, user=Depends(get_current_user)):
    """The photos' hashes that already have a media row in their deployment, before the upload starts.

    Each hash is ``media.file_hash``: the SHA-256 hex digest of the photo's bytes followed by its
    deployment id. Deployments the caller cannot upload to are left out, as the upload would skip
    them. ``413`` above ``MAX_HASHES`` hashes in one request."""
    total = sum(len(d.file_hashes) for d in body.deployments)
    if total > upload_precheck.MAX_HASHES:
        raise HTTPException(status_code=413, detail=f"At most {upload_precheck.MAX_HASHES} hashes per request.")
    by_deployment: dict[str, list[str]] = {}
    for d in body.deployments:
        by_deployment.setdefault(d.deployment_id.lower(), []).extend(d.file_hashes)
    access = await classify_deployment_access(user.id, list(by_deployment))
    writable = {dep: hashes for dep, hashes in by_deployment.items() if access.get(dep) == "valid"}
    if not writable:
        return {"already_uploaded": []}
    found = await asyncio.to_thread(upload_precheck.already_uploaded, create_service_client(), writable)
    return {"already_uploaded": sorted(found)}
