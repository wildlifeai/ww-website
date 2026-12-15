# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Where renditions are written, removed and handed out (#688, ww-backend#428): services/storage.py,
the superseded crop cleanup and the batch lease. S3 is a dict of objects behind the boto3 calls the
object store makes."""

from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from app.config import settings
from app.services import object_store, storage

BUCKET = "ww-test-media"
CDN = "https://d111abcdef8.cloudfront.net"


class FakeS3:
    """The S3 client calls the object store makes, over a dict; a PUT checks its Content-MD5 as S3 does."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[str] = []
        self.deleted: list[str] = []

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "", ContentMD5: Optional[str] = None, Metadata=None, **extra) -> dict:  # noqa: N803 - boto3's keyword names
        assert Bucket == BUCKET
        if ContentMD5 is not None and ContentMD5 != base64.b64encode(hashlib.md5(Body, usedforsecurity=False).digest()).decode():
            raise ClientError({"Error": {"Code": "BadDigest"}}, "PutObject")
        self.objects[Key] = {"Body": Body, "ContentType": ContentType, "Metadata": dict(Metadata or {}), **extra}
        self.puts.append(Key)
        return {}

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        obj = self.objects[Key]
        return {"ContentLength": len(obj["Body"]), "ETag": '"etag"', "Metadata": obj["Metadata"]}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        assert Bucket == BUCKET
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)
            self.deleted.append(item["Key"])
        return {}


@pytest.fixture
def world(monkeypatch):
    s3 = FakeS3()
    monkeypatch.setattr(settings, "S3_BUCKET", BUCKET)
    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", CDN + "/")
    object_store.set_s3_client(s3)
    yield SimpleNamespace(s3=s3)
    object_store.set_s3_client(None)


async def test_a_rendition_is_written_to_s3_and_served_from_the_cdn(world):
    url = await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg")

    assert url == f"{CDN}/thumbnails/dep1/m1.jpg"
    assert world.s3.objects["renditions/thumbnails/dep1/m1.jpg"]["CacheControl"] == "max-age=3600"


async def test_a_failed_write_is_none(world):
    def refused(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

    world.s3.put_object = refused

    assert await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg") is None


async def test_without_a_cdn_nothing_is_written(world, monkeypatch):
    def no_supabase():
        raise AssertionError("renditions are never written to Supabase Storage")

    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", "")
    monkeypatch.setattr(storage, "create_service_client", no_supabase)

    assert await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg") is None
    assert world.s3.puts == []


def _superseded(svc_rows: list[dict]) -> tuple[MagicMock, MagicMock]:
    table = MagicMock()
    for method in ("select", "delete", "in_", "eq"):
        getattr(table, method).return_value = table
    table.execute.return_value = MagicMock(data=svc_rows)
    svc = MagicMock()
    svc.table.return_value = table
    return svc, table


def test_superseded_crops_are_removed_from_s3(world):
    from app.domain.pipeline import delete_superseded_ai_observations

    world.s3.objects["renditions/crops/dep1/m1/o1.jpg"] = {"Body": b"c", "ContentType": "image/jpeg", "Metadata": {}}
    svc, table = _superseded([{"id": "o1", "media_id": "m1", "deployment_id": "dep1"}])

    delete_superseded_ai_observations(svc, ["m1"], "speciesnet-v4.0.1a")

    assert world.s3.deleted == ["renditions/crops/dep1/m1/o1.jpg"] and world.s3.objects == {}
    svc.storage.from_.assert_not_called()
    table.delete.assert_called_once()


def test_a_failed_crop_removal_still_deletes_the_rows(world):
    from app.domain.pipeline import delete_superseded_ai_observations

    def down(**kwargs):
        raise ClientError({"Error": {"Code": "InternalError"}}, "DeleteObjects")

    world.s3.delete_objects = down
    svc, table = _superseded([{"id": "o1", "media_id": "m1", "deployment_id": "dep1"}])

    delete_superseded_ai_observations(svc, ["m1"], "speciesnet-v4.0.1a")

    table.delete.assert_called_once()


def test_the_lease_hands_the_cluster_a_cdn_crop_url_and_proxies_the_rest(monkeypatch):
    from app.domain.batch_lease import _crop_item

    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", CDN)
    supabase = f"{settings.SUPABASE_URL.rstrip('/')}/storage/v1/object/public/renditions/crops/d1/m2.jpg"

    on_s3 = _crop_item("L1", {"id": "m1", "deployment_id": "d1", "crop_url": f"{CDN}/crops/d1/m1.jpg"})
    on_supabase = _crop_item("L1", {"id": "m2", "deployment_id": "d1", "crop_url": supabase})
    elsewhere = _crop_item("L1", {"id": "m3", "deployment_id": "d1", "crop_url": "https://example.org/crop.jpg"})

    assert on_s3["url"] == f"{CDN}/crops/d1/m1.jpg"
    assert on_supabase == {"media_id": "m2", "deployment_id": "d1", "path": "/api/worker/lease/L1/media/m2?crop=1"}
    assert elsewhere == {"media_id": "m3", "deployment_id": "d1", "path": "/api/worker/lease/L1/media/m3?crop=1"}
