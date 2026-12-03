# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Supabase Storage adapter with retries.

Handles download/upload to Supabase Storage buckets with a
two-step fallback strategy (SDK → public URL).
"""

from typing import Optional

import structlog

from app.config import settings
from app.services.http_client import DownloadError, download_url_content
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

logger = structlog.get_logger()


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


async def upload_rendition(path: str, content: bytes, content_type: str = "image/jpeg", bucket: Optional[str] = None) -> Optional[str]:
    """Upload a public CDN rendition (thumbnail/preview/animal crop).

    Writes to the public media bucket and returns the stable public URL served by
    Supabase's CDN, or None on failure. Upserts so re-runs (backfill / reprocess)
    overwrite the existing object. Originals stay in the archive (S3, or Google Drive for
    photos uploaded before the move to AWS and for a local backend); only these small
    derivatives live here.

    A dropped connection is sent once more on a fresh service client (#641): the shared client's
    connection stays closed, so a retry on it fails the same way (``jobs/store.py`` does the same).
    """
    import asyncio

    bucket = bucket or settings.SUPABASE_MEDIA_BUCKET

    def _upload() -> None:
        create_service_client().storage.from_(bucket).upload(path, content, file_options={"content-type": content_type, "upsert": "true"})

    try:
        try:
            await asyncio.to_thread(_upload)
        except Exception as exc:
            if not is_dropped_connection(exc):
                raise
            logger.info("rendition_upload_retry", bucket=bucket, path=path, error=str(exc))
            reset_service_client()
            await asyncio.to_thread(_upload)
    except Exception as e:
        logger.error("rendition_upload_failed", bucket=bucket, path=path, error=str(e))
        return None

    base_url = settings.SUPABASE_URL.rstrip("/")
    return f"{base_url}/storage/v1/object/public/{bucket}/{path}"
