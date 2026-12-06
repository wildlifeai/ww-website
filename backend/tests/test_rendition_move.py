# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The rendition move from Supabase Storage to S3 (#688): domain/rendition_move.py and jobs/rendition_move.py,
and where renditions are written and read once RENDITIONS_BASE_URL is set (services/storage.py,
the superseded crop cleanup, the batch lease).

Supabase Storage is a dict of paths, S3 a dict of objects behind the boto3 calls the object store
makes, and the database :class:`FakeDB`.
"""

from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace
from typing import Any, Optional

import httpx
import pytest
from botocore.exceptions import ClientError

from app.config import settings
from app.domain import rendition_move
from app.jobs import rendition_move as job
from app.schemas.job import JobStatus
from app.services import object_store, storage
from tests.fake_postgrest import FakeDB

BUCKET = "ww-test-media"
CDN = "https://d111abcdef8.cloudfront.net"
PROJECT = "p0000000-0000-0000-0000-000000000001"
DEP_A = "d0000000-0000-0000-0000-00000000000a"
DEP_B = "d0000000-0000-0000-0000-00000000000b"
OTHER_DEP = "d0000000-0000-0000-0000-0000000000ff"


def _old(path: str) -> str:
    return f"{settings.SUPABASE_URL.rstrip('/')}/storage/v1/object/public/media-renditions/{path}"


def _new(path: str) -> str:
    return f"{CDN}/{path}"


class FakeS3:
    """The S3 client calls the object store makes, over a dict; a PUT checks its Content-MD5 as S3 does."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[str] = []
        self.deleted: list[str] = []

    def _get(self, bucket: str, key: str, op: str) -> dict[str, Any]:
        assert bucket == BUCKET
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, op)
        return self.objects[key]

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3's keyword names
        obj = self._get(Bucket, Key, "HeadObject")
        return {"ContentLength": len(obj["Body"]), "ETag": '"etag"', "Metadata": obj["Metadata"]}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "", ContentMD5: Optional[str] = None, Metadata=None, **extra) -> dict:  # noqa: N803
        assert Bucket == BUCKET
        if ContentMD5 is not None and ContentMD5 != base64.b64encode(hashlib.md5(Body, usedforsecurity=False).digest()).decode():
            raise ClientError({"Error": {"Code": "BadDigest"}}, "PutObject")
        self.objects[Key] = {"Body": Body, "ContentType": ContentType, "Metadata": dict(Metadata or {}), **extra}
        self.puts.append(Key)
        return {}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        assert Bucket == BUCKET
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)
            self.deleted.append(item["Key"])
        return {}


class FakeSource:
    """``SupabaseRenditions.size`` and ``read`` over a dict of path to bytes."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.reads: list[str] = []

    async def size(self, path: str) -> Optional[int]:
        data = self.files.get(path)
        return None if data is None else len(data)

    async def read(self, path: str) -> Optional[tuple[bytes, str]]:
        self.reads.append(path)
        data = self.files.get(path)
        return None if data is None else (data, "image/jpeg")


def _jpeg(name: str) -> bytes:
    return b"\xff\xd8 " + name.encode() * 20


THUMB_1, PREVIEW_1, CROP_1 = f"thumbnails/{DEP_A}/m1.jpg", f"previews/{DEP_A}/m1.jpg", f"crops/{DEP_A}/m1.jpg"
THUMB_2, PREVIEW_2 = f"thumbnails/{DEP_A}/m2.jpg", f"previews/{DEP_A}/m2.jpg"
THUMB_3, PREVIEW_3 = f"thumbnails/{DEP_B}/m3.jpg", f"previews/{DEP_B}/m3.jpg"
OBS_CROP = f"crops/{DEP_A}/m1/o1.jpg"
THUMB_X = f"thumbnails/{OTHER_DEP}/mx.jpg"


@pytest.fixture
def world(monkeypatch):
    """Two deployments of the project (one soft-deleted) and one of another project; four photos on
    Supabase, one already on S3, and an observation crop."""
    s3 = FakeS3()
    monkeypatch.setattr(settings, "S3_BUCKET", BUCKET)
    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", CDN + "/")
    object_store.set_s3_client(s3)
    paths = [THUMB_1, PREVIEW_1, CROP_1, THUMB_2, PREVIEW_2, THUMB_3, PREVIEW_3, OBS_CROP, THUMB_X]
    source = FakeSource({p: _jpeg(p) for p in paths})
    db = FakeDB(
        {
            "deployments": [
                {"id": DEP_A, "project_id": PROJECT},
                {"id": DEP_B, "project_id": PROJECT, "deleted_at": "2026-11-01T00:00:00+00:00"},
                {"id": OTHER_DEP, "project_id": "another-project"},
            ],
            "media": [
                {"id": "m1", "deployment_id": DEP_A},
                {"id": "m2", "deployment_id": DEP_A},
                {"id": "m3", "deployment_id": DEP_B},
                {"id": "m4", "deployment_id": DEP_A},  # uploaded since the switch
                {"id": "m5", "deployment_id": DEP_A},  # no renditions yet
                {"id": "mx", "deployment_id": OTHER_DEP},
            ],
            "media_assets": [
                {"media_id": "m1", "thumbnail_url": _old(THUMB_1), "preview_url": _old(PREVIEW_1), "animal_crop_url": _old(CROP_1)},
                {"media_id": "m2", "thumbnail_url": _old(THUMB_2), "preview_url": _old(PREVIEW_2), "animal_crop_url": None},
                {"media_id": "m3", "thumbnail_url": _old(THUMB_3), "preview_url": _old(PREVIEW_3), "animal_crop_url": None},
                {"media_id": "m4", "thumbnail_url": _new("thumbnails/x/m4.jpg"), "preview_url": _new("previews/x/m4.jpg")},
                {"media_id": "mx", "thumbnail_url": _old(THUMB_X), "preview_url": None},
            ],
            "observations": [
                {"id": "o1", "media_id": "m1", "deployment_id": DEP_A, "crop_url": _old(OBS_CROP)},
                {"id": "o2", "media_id": "m2", "deployment_id": DEP_A, "crop_url": None},
            ],
        }
    )
    monkeypatch.setattr(rendition_move, "create_service_client", db.client)
    yield SimpleNamespace(s3=s3, source=source, db=db)
    object_store.set_s3_client(None)


def _assets(db: FakeDB, media_id: str) -> dict[str, Any]:
    return next(r for r in db.tables["media_assets"] if r["media_id"] == media_id)


def _crop(db: FakeDB, obs_id: str) -> Optional[str]:
    return next(r for r in db.tables["observations"] if r["id"] == obs_id)["crop_url"]


PROJECT_FILES = [THUMB_1, PREVIEW_1, CROP_1, THUMB_2, PREVIEW_2, THUMB_3, PREVIEW_3, OBS_CROP]


async def test_a_dry_run_counts_and_lists_but_writes_nothing(world):
    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=True)

    # m1, m2, m3 and o1; m4 is on S3 already, m5 has none, mx is another project's.
    assert batch.counts == {"copy": 4, "files": 8, "bytes": sum(len(_jpeg(p)) for p in PROJECT_FILES)}
    assert batch.cursor is None and not batch.halted
    assert world.s3.puts == [] and world.source.reads == []
    assert _assets(world.db, "m1")["thumbnail_url"] == _old(THUMB_1)


async def test_a_run_copies_each_file_and_points_the_rows_at_s3(world):
    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["copy"] == 4 and batch.counts["files"] == 8 and not batch.problems
    assert sorted(world.s3.puts) == sorted(f"renditions/{p}" for p in PROJECT_FILES)
    obj = world.s3.objects[f"renditions/{THUMB_1}"]
    assert obj["Body"] == _jpeg(THUMB_1) and obj["ContentType"] == "image/jpeg" and obj["CacheControl"] == "max-age=3600"
    assert _assets(world.db, "m1") == {
        "media_id": "m1",
        "thumbnail_url": _new(THUMB_1),
        "preview_url": _new(PREVIEW_1),
        "animal_crop_url": _new(CROP_1),
    }
    assert _assets(world.db, "m3")["preview_url"] == _new(PREVIEW_3)  # a soft-deleted deployment's too
    assert _crop(world.db, "o1") == _new(OBS_CROP)
    assert _assets(world.db, "m4")["thumbnail_url"] == _new("thumbnails/x/m4.jpg")
    assert _assets(world.db, "mx")["thumbnail_url"] == _old(THUMB_X)  # another project


async def test_without_a_project_every_project_is_moved(world):
    batch = await rendition_move.run(world.source, dry_run=False)

    assert batch.counts["copy"] == 5 and _assets(world.db, "mx")["thumbnail_url"] == _new(THUMB_X)


async def test_a_second_run_finds_nothing_left(world):
    await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)
    world.s3.puts.clear()

    again = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert again.counts == {} and world.s3.puts == []


async def test_a_file_already_in_s3_is_not_read_again(world):
    """A run that stopped after the copy and before the rewrite."""
    world.s3.objects[f"renditions/{THUMB_2}"] = {"Body": _jpeg(THUMB_2), "ContentType": "image/jpeg", "Metadata": {}}
    world.s3.objects[f"renditions/{PREVIEW_2}"] = {"Body": _jpeg(PREVIEW_2), "ContentType": "image/jpeg", "Metadata": {}}

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["rewrite"] == 1 and batch.counts["copy"] == 3
    assert THUMB_2 not in world.source.reads and PREVIEW_2 not in world.source.reads
    assert _assets(world.db, "m2")["thumbnail_url"] == _new(THUMB_2)


async def test_a_missing_file_leaves_its_url_and_moves_the_others(world):
    del world.source.files[CROP_1]

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["missing"] == 1
    assert batch.problems == [{"table": "media", "id": "m1", "outcome": "missing", "detail": "not in media-renditions: animal_crop_url"}]
    m1 = _assets(world.db, "m1")
    assert m1["thumbnail_url"] == _new(THUMB_1) and m1["animal_crop_url"] == _old(CROP_1)


async def test_a_row_that_changed_meanwhile_keeps_its_new_urls(world, monkeypatch):
    original = rendition_move.set_urls

    def changed_under_us(table: str, row_id: str, old: dict, new: dict) -> bool:
        if table == "media" and row_id == "m1":
            _assets(world.db, "m1")["thumbnail_url"] = _new("thumbnails/reprocessed.jpg")
        return original(table, row_id, old, new)

    monkeypatch.setattr(rendition_move, "set_urls", changed_under_us)

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["changed"] == 1 and batch.problems[0]["id"] == "m1"
    m1 = _assets(world.db, "m1")
    assert m1["thumbnail_url"] == _new("thumbnails/reprocessed.jpg") and m1["preview_url"] == _old(PREVIEW_1)


async def test_a_rewrite_whose_answer_was_lost_counts_as_done(world, monkeypatch):
    """The update landed but its answer did not: the row already holds the new URLs."""
    original = rendition_move.set_urls
    monkeypatch.setattr(rendition_move, "set_urls", lambda t, i, old, new: original(t, i, old, new) and original(t, i, old, new))

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["copy"] == 4 and "changed" not in batch.counts


async def test_a_run_stops_at_its_budget_and_the_next_one_carries_on(world):
    ticks = iter([0.0, 0.0, 0.0, 100.0])  # the start, two rows, then out of time

    first = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False, budget_seconds=10, clock=lambda: next(ticks))

    assert first.counts["copy"] == 2 and first.cursor == {"deployment_id": DEP_A, "table": "observations", "after": ""}
    second = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False, cursor=first.cursor)
    assert second.counts["copy"] == 2 and second.cursor is None
    assert _crop(world.db, "o1") == _new(OBS_CROP) and _assets(world.db, "m3")["thumbnail_url"] == _new(THUMB_3)


async def test_the_stop_object_stops_a_run_before_its_next_row(world):
    world.s3.objects[rendition_move.STOP_KEY] = {"Body": b"", "ContentType": "", "Metadata": {}}

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts == {} and batch.halted == f"stopped by s3://{BUCKET}/migration/renditions/STOP"
    assert _assets(world.db, "m1")["thumbnail_url"] == _old(THUMB_1)


async def test_a_run_of_failures_halts_it(world, monkeypatch):
    monkeypatch.setattr(rendition_move, "MAX_FAILURES_IN_A_ROW", 2)

    async def down(path: str):
        raise RuntimeError("Supabase Storage answered 503 for " + path)

    world.source.read = down

    batch = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)

    assert batch.counts["failed"] == 2 and batch.halted.startswith("2 rows in a row failed")
    assert _assets(world.db, "m1")["thumbnail_url"] == _old(THUMB_1)


async def test_a_reverse_run_points_the_urls_back_at_supabase(world):
    await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)
    del world.source.files[THUMB_3]  # gone from Supabase since: that URL stays on S3

    dry = await rendition_move.run(world.source, project_id=PROJECT, reverse=True, dry_run=True)
    # m1, m2 and o1 go back; m3's thumbnail stays on S3, and m4's files were never in Supabase.
    assert dry.counts == {"restore": 3, "missing": 2, "files": 0, "bytes": 0}
    assert _assets(world.db, "m1")["thumbnail_url"] == _new(THUMB_1)

    done = await rendition_move.run(world.source, project_id=PROJECT, reverse=True, dry_run=False)

    assert done.counts["restore"] == 3
    assert _assets(world.db, "m1")["animal_crop_url"] == _old(CROP_1) and _crop(world.db, "o1") == _old(OBS_CROP)
    m3 = _assets(world.db, "m3")
    assert m3["thumbnail_url"] == _new(THUMB_3) and m3["preview_url"] == _old(PREVIEW_3)
    # Nothing in S3 was deleted, so a forward run copies nothing again.
    world.source.files[THUMB_3] = _jpeg(THUMB_3)
    world.s3.puts.clear()
    forward = await rendition_move.run(world.source, project_id=PROJECT, dry_run=False)
    assert forward.counts["rewrite"] == 4 and world.s3.puts == []


def test_the_summary_reads_as_a_sentence():
    counts = {"copy": 1200, "rewrite": 30, "missing": 4, "files": 2400, "bytes": 31_500_000}
    assert rendition_move.summary(counts, dry_run=True) == (
        "Dry run, 1,234 rows: 1,200 to copy (2,400 files, 31.5 MB), 30 already in S3, 4 with a file missing"
    )
    assert rendition_move.summary({}, dry_run=False) == "0 rows"


# ── The job: batches that queue themselves again ─────────────────────


@pytest.fixture
def jobs(monkeypatch):
    """The job store and the dispatch, in memory; a queued batch runs when the test says."""
    state: dict[str, dict[str, Any]] = {}
    queued: list[tuple[tuple, dict]] = []

    async def create_job(**kwargs):
        state["J1"] = {"status": JobStatus.QUEUED, **kwargs}
        return "J1"

    async def update_job(job_id, **kwargs):
        state[job_id].update({k: v for k, v in kwargs.items() if v is not None})

    async def get_job(job_id):
        return SimpleNamespace(status=state[job_id]["status"]) if job_id in state else None

    async def enqueue_job(name, *args, **kwargs):
        assert name == "move_renditions_job"
        assert state[args[0]].pop("next_call_queued", False)  # the write before it recorded it for the reaper (#730)
        queued.append((args, kwargs))
        return "lambda"

    monkeypatch.setattr(job, "create_job", create_job)
    monkeypatch.setattr(job, "update_job", update_job)
    monkeypatch.setattr(job, "get_job", get_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue_job)
    return SimpleNamespace(state=state, queued=queued)


@pytest.fixture
def supabase_source(world, monkeypatch):
    class _Source:
        async def __aenter__(self):
            return world.source

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(storage, "SupabaseRenditions", _Source)


async def test_the_job_queues_itself_until_every_row_is_done(world, jobs, supabase_source, monkeypatch):
    real_run = rendition_move.run

    async def two_rows_a_call(*args, **kwargs):
        ticks = iter([0.0, 0.0, 0.0, 1e6])  # the start, two rows, then out of time
        return await real_run(*args, **{**kwargs, "clock": lambda: next(ticks, 1e6)})

    monkeypatch.setattr(rendition_move, "run", two_rows_a_call)

    await job.move_renditions_job(dry_run=False)
    calls = 1
    while jobs.queued:
        args, kwargs = jobs.queued.pop()
        assert args == ("J1",) and json.loads(json.dumps(kwargs)) == kwargs  # it travels in a Lambda event
        assert jobs.state["J1"]["status"] == JobStatus.PROCESSING
        await job.move_renditions_job(*args, **kwargs)
        calls += 1

    final = jobs.state["J1"]
    assert calls == 3
    assert final["status"] == JobStatus.COMPLETED and final["progress"] == 1.0
    assert final["result"]["counts"]["copy"] == 5
    assert final["message"].startswith("5 rows: 5 copied to S3 (9 files,")
    assert final["label"] == "Renditions moved to S3"
    assert _assets(world.db, "mx")["thumbnail_url"] == _new(THUMB_X)


async def test_the_job_is_a_dry_run_unless_told_otherwise(world, jobs, supabase_source):
    await job.move_renditions_job(project_id=PROJECT)

    assert jobs.state["J1"]["status"] == JobStatus.COMPLETED
    assert jobs.state["J1"]["message"].startswith("Dry run, 4 rows: 4 to copy")
    assert jobs.state["J1"]["label"] == "Renditions moved to S3, project p0000000 (dry run)"
    assert world.s3.puts == []


async def test_dry_run_must_be_true_or_false(world, jobs, supabase_source):
    await job.move_renditions_job(dry_run="false")  # type: ignore[arg-type]

    assert jobs.state == {} and world.s3.puts == []


async def test_problems_finish_the_job_with_errors(world, jobs, supabase_source):
    del world.source.files[THUMB_2]

    await job.move_renditions_job(project_id=PROJECT, dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.COMPLETED_WITH_ERRORS
    assert jobs.state["J1"]["result"]["problems"][0]["id"] == "m2"


async def test_a_stopped_run_fails_the_job_and_says_how_to_carry_on(world, jobs, supabase_source):
    world.s3.objects[rendition_move.STOP_KEY] = {"Body": b"", "ContentType": "", "Metadata": {}}

    await job.move_renditions_job(dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.FAILED
    assert jobs.state["J1"]["error"].endswith("STOP. Run it again to carry on.")


async def test_a_batch_of_a_finished_job_does_nothing(world, jobs, supabase_source):
    jobs.state["J1"] = {"status": JobStatus.FAILED}

    await job.move_renditions_job("J1", dry_run=False, cursor={"deployment_id": DEP_A, "table": "media", "after": ""})

    assert world.s3.puts == [] and jobs.state["J1"] == {"status": JobStatus.FAILED}


@pytest.mark.parametrize("setting", ["RENDITIONS_BASE_URL", "S3_BUCKET"])
async def test_without_a_cdn_or_a_bucket_the_job_fails_before_reading_anything(world, jobs, supabase_source, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, "")

    await job.move_renditions_job(dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.FAILED and setting in jobs.state["J1"]["error"]
    assert world.source.reads == [] and world.s3.puts == []


def test_the_job_is_registered_to_run_on_the_cpu_function():
    from app.jobs import definitions

    assert definitions.move_renditions_job in definitions.JOBS


# ── The Supabase reads ───────────────────────────────────────────────


def _answer(status: int, body: bytes = b"", content_type: str = "image/jpeg") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body if request.method == "GET" else b"", headers={"content-type": content_type})

    return httpx.MockTransport(handler)


async def _with(transport: httpx.MockTransport, call):
    source = storage.SupabaseRenditions()
    source._client = httpx.AsyncClient(transport=transport)
    try:
        return await call(source)
    finally:
        await source.__aexit__(None, None, None)


async def test_supabase_reads_tell_a_missing_object_from_an_outage():
    async def size(s):
        return await s.size("thumbnails/d/m.jpg")

    async def read(s):
        return await s.read("thumbnails/d/m.jpg")

    assert await _with(_answer(200, b"jpeg"), read) == (b"jpeg", "image/jpeg")
    assert await _with(_answer(404), read) is None
    assert await _with(_answer(400, b'{"statusCode":"404","error":"not_found","message":"Object not found"}'), read) is None
    assert await _with(_answer(400), size) is None
    with pytest.raises(RuntimeError, match="answered 503"):
        await _with(_answer(503), read)
    with pytest.raises(RuntimeError, match="answered 400"):
        await _with(_answer(400, b'{"error":"invalid"}'), read)


# ── Where renditions go and how they are read ────────────────────────


async def test_with_a_cdn_a_rendition_is_written_to_s3_and_served_from_it(world, monkeypatch):
    def no_supabase():
        raise AssertionError("Supabase Storage is not written once RENDITIONS_BASE_URL is set")

    monkeypatch.setattr(storage, "create_service_client", no_supabase)

    url = await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg")

    assert url == f"{CDN}/thumbnails/dep1/m1.jpg"
    assert world.s3.objects["renditions/thumbnails/dep1/m1.jpg"]["CacheControl"] == "max-age=3600"


async def test_with_a_cdn_a_failed_write_is_none(world):
    def refused(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

    world.s3.put_object = refused

    assert await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg") is None


async def test_without_a_cdn_a_rendition_goes_to_supabase_as_before(monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", "")
    client = MagicMock()
    monkeypatch.setattr(storage, "create_service_client", lambda: client)

    url = await storage.upload_rendition("thumbnails/dep1/m1.jpg", b"jpeg")

    assert url == _old("thumbnails/dep1/m1.jpg")
    client.storage.from_.assert_called_with("media-renditions")


def test_superseded_crops_are_removed_from_s3_and_from_supabase(world):
    from unittest.mock import MagicMock

    from app.domain.pipeline import delete_superseded_ai_observations

    world.s3.objects["renditions/crops/dep1/m1/o1.jpg"] = {"Body": b"c", "ContentType": "image/jpeg", "Metadata": {}}
    table = MagicMock()
    for method in ("select", "delete", "in_", "eq"):
        getattr(table, method).return_value = table
    table.execute.return_value = MagicMock(data=[{"id": "o1", "media_id": "m1", "deployment_id": "dep1"}])
    svc = MagicMock()
    svc.table.return_value = table
    svc.storage.from_.return_value.remove.side_effect = RuntimeError("Storage is down")  # best effort

    delete_superseded_ai_observations(svc, ["m1"], "speciesnet-v4.0.1a")

    assert world.s3.deleted == ["renditions/crops/dep1/m1/o1.jpg"] and world.s3.objects == {}
    svc.storage.from_.return_value.remove.assert_called_once_with(["crops/dep1/m1/o1.jpg"])
    table.delete.assert_called_once()


def test_the_lease_hands_the_cluster_a_crop_url_on_either_store(monkeypatch):
    from app.domain.batch_lease import _crop_item

    monkeypatch.setattr(settings, "RENDITIONS_BASE_URL", CDN)

    on_s3 = _crop_item("L1", {"id": "m1", "deployment_id": "d1", "crop_url": _new("crops/d1/m1.jpg")})
    on_supabase = _crop_item("L1", {"id": "m2", "deployment_id": "d1", "crop_url": _old("crops/d1/m2.jpg")})
    elsewhere = _crop_item("L1", {"id": "m3", "deployment_id": "d1", "crop_url": "https://example.org/crop.jpg"})

    assert on_s3["url"] == _new("crops/d1/m1.jpg") and on_supabase["url"] == _old("crops/d1/m2.jpg")
    assert elsewhere == {"media_id": "m3", "deployment_id": "d1", "path": "/api/worker/lease/L1/media/m3?crop=1"}
