# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Supabase Storage adapter with retries, and where renditions are written.

Handles download/upload to the private Supabase Storage buckets (firmware, AI models) with a
two-step fallback strategy (SDK, then public URL).

Renditions (thumbnails, previews, crops) go to ``renditions/`` in ``S3_BUCKET``, served by the
environment's CloudFront distribution at ``RENDITIONS_BASE_URL`` (the AWS template sets it, #688,
and scripts/fetch-env writes dev's into a local .env). Without it no rendition is written: the
Supabase bucket that took them before went with ww-backend#428.
"""

from typing import Optional

import structlog

from app.config import settings
from app.services import object_store
from app.services.http_client import DownloadError, download_url_content
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

# Supabase Storage's default, so a crop written again (a box moved) shows within the hour, as before.
RENDITION_CACHE_CONTROL = "max-age=3600"


def renditions_in_s3() -> bool:
    """True once renditions are written to S3 and served from ``RENDITIONS_BASE_URL``."""
    return bool(settings.RENDITIONS_BASE_URL.strip())


def rendition_key(path: str) -> str:
    """The S3 key of the rendition at ``path`` (``thumbnails/<deployment>/<media>.jpg`` and the like)."""
    return f"{object_store.RENDITIONS_PREFIX}{path}"


def rendition_url(path: str) -> str:
    """The public URL of the rendition at ``path`` in S3: ``RENDITIONS_BASE_URL/<path>``."""
    return f"{settings.RENDITIONS_BASE_URL.strip().rstrip('/')}/{path}"


async def download_from_storage(bucket: str, path: str, *, silent: bool = False) -> Optional[bytes]:
    """Download a file from Supabase Storage.

    Tries SDK first, falls back to public URL.

    Returns:
        File content as bytes, or None on failure.
    """
    # Defence-in-depth: a NULL/empty path (e.g. an ai_model still converting, whose
    # model_path/labels_path are NULL) is "nothing to download", not an error.
    if not path:
        return None

    client = create_service_client()

    # Step 1: SDK download
    try:
        response = client.storage.from_(bucket).download(path)
        if response:
            return response
    except Exception as sdk_error:
        if not silent:
            logger.warning("sdk_download_failed", bucket=bucket, path=path, error=str(sdk_error))

    # Step 2: Public URL fallback
    try:
        base_url = settings.SUPABASE_URL
        if not base_url.endswith("/"):
            base_url += "/"
        public_url = f"{base_url}storage/v1/object/public/{bucket}/{path}"
        return await download_url_content(public_url)
    except DownloadError as fallback_error:
        if not silent:
            logger.error(
                "storage_download_failed",
                bucket=bucket,
                path=path,
                error=str(fallback_error),
            )
        return None


async def upload_to_storage(bucket: str, path: str, content: bytes, content_type: str = "application/octet-stream") -> bool:
    """Upload a file to Supabase Storage.

    Returns True on success, False on failure.
    """
    import asyncio

    client = create_service_client()
    try:
        await asyncio.to_thread(
            client.storage.from_(bucket).upload,
            path,
            content,
            file_options={"content-type": content_type},
        )
        return True
    except Exception as e:
        logger.error("storage_upload_failed", bucket=bucket, path=path, error=str(e))
        return False


async def upload_rendition(path: str, content: bytes, content_type: str = "image/jpeg") -> Optional[str]:
    """Upload a public rendition (thumbnail, preview or crop) and return its URL, or None on failure.

    Writes ``renditions/<path>`` in ``S3_BUCKET`` (boto3 retries on its own) and returns
    ``RENDITIONS_BASE_URL/<path>``. A re-run (backfill, reprocess, a box moved) overwrites the
    object at the same path. With ``RENDITIONS_BASE_URL`` empty there is nowhere to write, so
    nothing is written and the answer is None.
    """
    if not renditions_in_s3():
        logger.error("rendition_upload_failed", path=path, error="RENDITIONS_BASE_URL is not set")
        return None
    try:
        await object_store.put_s3_checked(rendition_key(path), content, content_type, cache_control=RENDITION_CACHE_CONTROL)
    except Exception as e:
        logger.error("rendition_upload_failed", bucket=settings.S3_BUCKET, path=path, error=str(e))
        return None
    return rendition_url(path)


def remove_renditions(paths: list[str]) -> None:
    """Delete the renditions at ``paths`` from S3, best effort: a failure is logged, never raised.
    Nothing to do while ``RENDITIONS_BASE_URL`` is empty, as nothing was written."""
    if not paths or not renditions_in_s3():
        return
    try:
        keys = [{"Key": rendition_key(p)} for p in paths]
        for i in range(0, len(keys), 1000):  # DeleteObjects takes at most 1,000 keys
            object_store.s3_client().delete_objects(Bucket=settings.S3_BUCKET, Delete={"Objects": keys[i : i + 1000], "Quiet": True})
    except Exception as exc:  # noqa: BLE001 - best effort
        logger.warning("rendition_remove_failed", count=len(paths), error=str(exc))
