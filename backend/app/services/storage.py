# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Supabase Storage adapter with retries, and where renditions are written.

Handles download/upload to Supabase Storage buckets with a
two-step fallback strategy (SDK → public URL).

Renditions (thumbnails, previews, crops) go to ``renditions/`` in ``S3_BUCKET``, served by the
environment's CloudFront distribution, once ``RENDITIONS_BASE_URL`` is set (the AWS template sets
it, #688, and scripts/fetch-env writes dev's into a local .env). Without it, in CI and on a local
Supabase stack, they go to the public Supabase bucket ``SUPABASE_MEDIA_BUCKET`` as before, until
ww-backend#428 removes that bucket.
"""

from typing import Any, Optional

import structlog

from app.config import settings
from app.services import object_store
from app.services.http_client import DownloadError, download_url_content
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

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


def supabase_rendition_prefix(bucket: Optional[str] = None) -> str:
    """``<SUPABASE_URL>/storage/v1/object/public/<bucket>/``: the start of a rendition URL in Supabase Storage."""
    return f"{settings.SUPABASE_URL.rstrip('/')}/storage/v1/object/public/{bucket or settings.SUPABASE_MEDIA_BUCKET}/"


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

    With ``RENDITIONS_BASE_URL`` set, writes ``renditions/<path>`` in ``S3_BUCKET`` (boto3 retries
    on its own) and returns ``RENDITIONS_BASE_URL/<path>``. Without it, writes ``path`` in the
    public Supabase bucket and returns the URL its CDN serves. Either way a re-run (backfill,
    reprocess, a box moved) overwrites the object at the same path.

    A dropped connection to Supabase is sent once more on a fresh service client (#641): the shared
    client's connection stays closed, so a retry on it fails the same way (``jobs/store.py`` does the same).
    """
    import asyncio

    if renditions_in_s3():
        try:
            await object_store.put_s3_checked(rendition_key(path), content, content_type, cache_control=RENDITION_CACHE_CONTROL)
        except Exception as e:
            logger.error("rendition_upload_failed", bucket=settings.S3_BUCKET, path=path, error=str(e))
            return None
        return rendition_url(path)

    bucket = settings.SUPABASE_MEDIA_BUCKET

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

    return f"{supabase_rendition_prefix(bucket)}{path}"


def remove_renditions(svc: Any, paths: list[str]) -> None:
    """Delete the renditions at ``paths``, best effort: from S3 when renditions go there, and from the
    Supabase bucket, which still holds those written before (#688). A failure is logged, never raised."""
    if not paths:
        return
    if renditions_in_s3():
        try:
            keys = [{"Key": rendition_key(p)} for p in paths]
            for i in range(0, len(keys), 1000):  # DeleteObjects takes at most 1,000 keys
                object_store.s3_client().delete_objects(Bucket=settings.S3_BUCKET, Delete={"Objects": keys[i : i + 1000], "Quiet": True})
        except Exception as exc:  # noqa: BLE001 - best effort
            logger.warning("rendition_remove_failed", store="s3", count=len(paths), error=str(exc))
    try:
        svc.storage.from_(settings.SUPABASE_MEDIA_BUCKET).remove(paths)
    except Exception as exc:  # noqa: BLE001 - best effort
        logger.warning("rendition_remove_failed", store="supabase", count=len(paths), error=str(exc))


class SupabaseRenditions:
    """The renditions in the public Supabase bucket, read over their public URLs (the rendition move, #688).

    ``size`` and ``read`` answer None when the bucket has no such object (Storage answers 404, or
    400 with ``not_found``) and raise on any other answer, so an outage is a failure, not a gap.
    Use it as ``async with SupabaseRenditions() as source:``, which keeps one connection pool.
    """

    def __init__(self, bucket: Optional[str] = None, timeout: float = 30.0) -> None:
        self.prefix = supabase_rendition_prefix(bucket)
        self._timeout = timeout
        self._client: Any = None

    async def __aenter__(self) -> "SupabaseRenditions":
        import httpx

        self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get(self, method: str, path: str) -> Any:
        if self._client is None:
            raise RuntimeError("SupabaseRenditions is used outside its async with block")
        resp = await self._client.request(method, f"{self.prefix}{path}")
        if resp.status_code == 200:
            return resp
        missing = resp.status_code == 404 or (resp.status_code == 400 and (method == "HEAD" or b"not_found" in resp.content.lower()))
        if missing:
            return None
        raise RuntimeError(f"Supabase Storage answered {resp.status_code} for {path}")

    async def size(self, path: str) -> Optional[int]:
        """The size of the object at ``path``, or None when there is none."""
        resp = await self._get("HEAD", path)
        return None if resp is None else int(resp.headers.get("content-length") or 0)

    async def read(self, path: str) -> Optional[tuple[bytes, str]]:
        """``(bytes, content type)`` of the object at ``path``, or None when there is none."""
        resp = await self._get("GET", path)
        if resp is None:
            return None
        content_type = str(resp.headers.get("content-type") or "")
        return resp.content, content_type if content_type.startswith("image/") else "image/jpeg"
