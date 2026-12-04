# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The copy of the Drive originals to S3 (#465): domain/drive_archive.py and jobs/drive_archive.py.

Drive is a dict of files, S3 a dict of objects behind the boto3 calls the object store makes, and
the database :class:`FakeDB`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from botocore.exceptions import ClientError

from app.config import settings
from app.domain import drive_archive, media_resolver
from app.jobs import drive_archive as job
from app.schemas.job import JobStatus
from app.services import object_store
from app.services.archive_names import compute_file_hash
from tests.fake_postgrest import FakeDB

BUCKET = "ww-test-media"
PROJECT = "p0000000-0000-0000-0000-000000000001"
DEP_A = "d0000000-0000-0000-0000-00000000000a"
DEP_B = "d0000000-0000-0000-0000-00000000000b"
OTHER_DEP = "d0000000-0000-0000-0000-0000000000ff"


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class FakeS3:
    """The S3 client calls the object store makes, over a dict; a PUT checks its Content-MD5 as S3 does."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[str] = []

    def _get(self, bucket: str, key: str, op: str) -> dict[str, Any]:
        assert bucket == BUCKET
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, op)
        return self.objects[key]

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        obj = self._get(Bucket, Key, "HeadObject")
        return {"ContentLength": len(obj["Body"]), "ETag": f'"{_md5(obj["Body"])}"', "Metadata": obj["Metadata"]}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        obj = self._get(Bucket, Key, "GetObject")
        return {"Body": io.BytesIO(obj["Body"]), "ContentType": obj["ContentType"]}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "", ContentMD5: Optional[str] = None, Metadata=None) -> dict:
        assert Bucket == BUCKET
        if ContentMD5 is not None and ContentMD5 != base64.b64encode(hashlib.md5(Body, usedforsecurity=False).digest()).decode():
            raise ClientError({"Error": {"Code": "BadDigest"}}, "PutObject")
        self.objects[Key] = {"Body": Body, "ContentType": ContentType, "Metadata": dict(Metadata or {})}
        self.puts.append(Key)
        return {}


class FakeDrive:
    """``GoogleDriveService.file_metadata`` and ``download`` over a dict of file id to bytes."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.downloads: list[str] = []
        self.md5_override: dict[str, str] = {}

    def file_metadata(self, file_id: str) -> Optional[dict[str, Any]]:
        data = self.files.get(file_id)
        if data is None:
            return None
        return {"id": file_id, "size": str(len(data)), "md5Checksum": self.md5_override.get(file_id, _md5(data)), "mimeType": "image/jpeg"}

    def download(self, file_id: str) -> bytes:
        self.downloads.append(file_id)
        return self.files[file_id]


def _photo(n: int) -> bytes:
    return b"\xff\xd8 photo " + str(n).encode() * 50


def _row(media_id: str, dep: str, path: str, file_hash: Optional[str] = None) -> dict[str, Any]:
    return {"id": media_id, "deployment_id": dep, "file_path": path, "file_hash": file_hash}


def _key(dep: str, data: bytes) -> str:
    return f"originals/{PROJECT}/{dep}/{compute_file_hash(data, dep)}.jpg"


@pytest.fixture
def world(monkeypatch):
    """Two deployments of the project, one of another; three Drive photos, one S3 upload, one public URL."""
    s3 = FakeS3()
    monkeypatch.setattr(settings, "S3_BUCKET", BUCKET)
    object_store.set_s3_client(s3)
    files = {"f1": _photo(1), "f2": _photo(2), "f3": _photo(3), "fx": _photo(9)}
    drive = FakeDrive(files)
    db = FakeDB(
        {
            "deployments": [
                {"id": DEP_A, "project_id": PROJECT},
                {"id": DEP_B, "project_id": PROJECT, "deleted_at": "2026-11-01T00:00:00+00:00"},
                {"id": OTHER_DEP, "project_id": "another-project"},
            ],
            "media": [
                _row("m1", DEP_A, "gdrive://f1", compute_file_hash(files["f1"], DEP_A)),
                _row("m2", DEP_A, "gdrive://f2"),  # back-filled: no hash
                _row("m3", DEP_B, "gdrive://f3", compute_file_hash(files["f3"], DEP_B)),
                _row("m4", DEP_A, f"s3://{BUCKET}/originals/{PROJECT}/{DEP_A}/uploaded.jpg", "uploaded"),
                _row("m5", DEP_A, "https://example.org/a.jpg"),
                _row("mx", OTHER_DEP, "gdrive://fx", compute_file_hash(files["fx"], OTHER_DEP)),
            ],
        }
    )
    monkeypatch.setattr(drive_archive, "create_service_client", db.client)
    yield SimpleNamespace(s3=s3, drive=drive, db=db, files=files)
    object_store.set_s3_client(None)


def _path(db: FakeDB, media_id: str) -> str:
    return next(r["file_path"] for r in db.tables["media"] if r["id"] == media_id)


async def test_a_dry_run_counts_and_lists_but_writes_nothing(world):
    batch = await drive_archive.run(PROJECT, world.drive, dry_run=True)

    assert batch.counts == {"copy": 3, "bytes": sum(len(world.files[f]) for f in ("f1", "f2", "f3"))}
    assert batch.cursor is None and not batch.halted
    assert world.s3.puts == [] and world.drive.downloads == []
    assert not [w for w in world.db.writes]
    assert _path(world.db, "m1") == "gdrive://f1"


async def test_a_run_copies_checks_and_points_each_row_at_its_own_original(world):
    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["copy"] == 3 and batch.problems == []
    for media_id, dep, file_id in (("m1", DEP_A, "f1"), ("m2", DEP_A, "f2"), ("m3", DEP_B, "f3")):
        key = _key(dep, world.files[file_id])
        assert _path(world.db, media_id) == f"s3://{BUCKET}/{key}"
        assert world.s3.objects[key]["Body"] == world.files[file_id]
        assert world.s3.objects[key]["ContentType"] == "image/jpeg"
        record = json.loads(world.s3.objects[f"migration/drive-archive/{media_id}.json"]["Body"])
        assert record == {"media_id": media_id, "drive_path": f"gdrive://{file_id}", "s3_path": f"s3://{BUCKET}/{key}"}
        # The resolver reads it as the row's own original.
        assert media_resolver.in_own_folder(_path(world.db, media_id), dep, {PROJECT})
    # Other rows, and other projects, are not touched.
    assert _path(world.db, "m4").startswith("s3://") and _path(world.db, "m5").startswith("https://")
    assert _path(world.db, "mx") == "gdrive://fx"


async def test_a_second_run_finds_nothing_left(world):
    await drive_archive.run(PROJECT, world.drive, dry_run=False)
    world.drive.downloads.clear()

    again = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert again.counts == {} and world.drive.downloads == []


async def test_a_photo_copied_before_a_stop_is_not_read_again(world):
    """Stopped after the S3 write and before the rewrite: the next run checks the object and rewrites only."""
    data = world.files["f1"]
    world.s3.put_object(Bucket=BUCKET, Key=_key(DEP_A, data), Body=data, ContentType="image/jpeg")
    world.s3.puts.clear()

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["rewrite"] == 1 and batch.counts["copy"] == 2
    assert "f1" not in world.drive.downloads
    assert _key(DEP_A, data) not in world.s3.puts
    assert _path(world.db, "m1") == f"s3://{BUCKET}/{_key(DEP_A, data)}"


async def test_an_object_that_differs_from_drive_is_written_again(world):
    data = world.files["f1"]
    world.s3.put_object(Bucket=BUCKET, Key=_key(DEP_A, data), Body=b"truncated", ContentType="image/jpeg")

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["copy"] == 3
    assert world.s3.objects[_key(DEP_A, data)]["Body"] == data


async def test_a_missing_drive_file_is_recorded_and_skipped(world):
    del world.drive.files["f2"]

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["missing"] == 1 and batch.counts["copy"] == 2
    assert batch.problems == [{"media_id": "m2", "outcome": "missing", "detail": "Drive has no file f2 for this account"}]
    assert _path(world.db, "m2") == "gdrive://f2"
    assert _path(world.db, "m3").startswith("s3://")


async def test_bytes_that_do_not_give_the_rows_hash_are_left_alone(world):
    world.db.tables["media"][0]["file_hash"] = "0" * 64

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["mismatch"] == 1
    assert _path(world.db, "m1") == "gdrive://f1"
    assert not any(k.endswith("m1.json") for k in world.s3.objects)


async def test_a_download_without_drives_md5_is_not_copied(world):
    world.drive.md5_override["f2"] = "0" * 32

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["failed"] == 1 and batch.problems[0]["media_id"] == "m2"
    assert _path(world.db, "m2") == "gdrive://f2"
    assert not any("m2" in k for k in world.s3.objects)


async def test_a_row_that_changed_meanwhile_keeps_its_new_path(world, monkeypatch):
    original = drive_archive.set_path

    def changed_under_us(media_id: str, old: str, new: str) -> bool:
        next(r for r in world.db.tables["media"] if r["id"] == media_id)["file_path"] = "gdrive://moved"
        return original(media_id, old, new)

    monkeypatch.setattr(drive_archive, "set_path", changed_under_us)

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["changed"] == 3 and batch.problems[0]["detail"] == "the row no longer holds gdrive://f1"
    assert _path(world.db, "m1") == "gdrive://moved"


async def test_a_rewrite_whose_answer_was_lost_counts_as_done(world, monkeypatch):
    """The update landed but its answer did not: the row already holds the new path."""
    original = drive_archive.set_path
    monkeypatch.setattr(drive_archive, "set_path", lambda media_id, old, new: original(media_id, old, new) and original(media_id, old, new))

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["copy"] == 3 and "changed" not in batch.counts


async def test_a_run_stops_at_its_budget_and_the_next_one_carries_on(world):
    ticks = iter([0.0, 0.0, 0.0, 100.0])  # the start, two photos, then out of time

    first = await drive_archive.run(PROJECT, world.drive, dry_run=False, budget_seconds=10, clock=lambda: next(ticks))

    assert first.counts["copy"] == 2 and first.cursor == {"deployment_id": DEP_B, "after": ""}
    second = await drive_archive.run(PROJECT, world.drive, dry_run=False, cursor=first.cursor)
    assert second.counts == {"copy": 1, "bytes": len(world.files["f3"])} and second.cursor is None
    assert _path(world.db, "m3").startswith("s3://")


async def test_the_stop_object_stops_a_run_before_its_next_photo(world):
    world.s3.objects[drive_archive.STOP_KEY] = {"Body": b"", "ContentType": "", "Metadata": {}}

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts == {} and batch.halted == f"stopped by s3://{BUCKET}/migration/drive-archive/STOP"
    assert _path(world.db, "m1") == "gdrive://f1"


async def test_a_run_of_failures_halts_it(world, monkeypatch):
    monkeypatch.setattr(drive_archive, "MAX_FAILURES_IN_A_ROW", 2)

    def down(file_id: str):
        raise ConnectionError("Drive is down")

    world.drive.file_metadata = down

    batch = await drive_archive.run(PROJECT, world.drive, dry_run=False)

    assert batch.counts["failed"] == 2 and batch.halted.startswith("2 photos in a row failed")


async def test_a_reverse_run_puts_the_drive_paths_back(world):
    await drive_archive.run(PROJECT, world.drive, dry_run=False)
    del world.drive.files["f3"]  # gone from Drive since: that row stays on S3

    dry = await drive_archive.run(PROJECT, world.drive, reverse=True, dry_run=True)
    assert dry.counts == {"restore": 2, "not_from_drive": 1, "missing": 1, "bytes": 0}
    assert _path(world.db, "m1").startswith("s3://")

    done = await drive_archive.run(PROJECT, world.drive, reverse=True, dry_run=False)

    assert done.counts["restore"] == 2
    assert _path(world.db, "m1") == "gdrive://f1" and _path(world.db, "m2") == "gdrive://f2"
    assert _path(world.db, "m3").startswith("s3://")
    assert _path(world.db, "m4") == f"s3://{BUCKET}/originals/{PROJECT}/{DEP_A}/uploaded.jpg"
    # Nothing in S3 was deleted, so a forward run copies nothing again.
    world.drive.files["f3"] = _photo(3)
    world.s3.puts.clear()
    forward = await drive_archive.run(PROJECT, world.drive, dry_run=False)
    assert forward.counts["rewrite"] == 2 and not [k for k in world.s3.puts if k.startswith("originals/")]


def test_the_summary_reads_as_a_sentence():
    counts = {"copy": 1200, "rewrite": 30, "missing": 4, "bytes": 3_400_000_000}
    assert drive_archive.summary(counts, dry_run=True) == "Dry run, 1,234 photos: 1,200 to copy (3,400.0 MB), 30 already in S3, 4 missing in Drive"
    assert drive_archive.summary({}, dry_run=False) == "0 photos"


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
        assert name == "migrate_archive_job"
        queued.append((args, kwargs))
        return "lambda"

    monkeypatch.setattr(job, "create_job", create_job)
    monkeypatch.setattr(job, "update_job", update_job)
    monkeypatch.setattr(job, "get_job", get_job)
    monkeypatch.setattr("app.jobs.dispatch.enqueue_job", enqueue_job)
    return SimpleNamespace(state=state, queued=queued)


@pytest.fixture
def drive_service(world, monkeypatch):
    monkeypatch.setattr("app.services.google_drive.GoogleDriveService", lambda: world.drive)


async def test_the_job_queues_itself_until_the_project_is_done(world, jobs, drive_service, monkeypatch):
    real_run = drive_archive.run

    async def one_photo_a_call(*args, **kwargs):
        ticks = iter([0.0, 0.0, 1e6])  # the start, one photo, then out of time
        return await real_run(*args, **{**kwargs, "clock": lambda: next(ticks, 1e6)})

    monkeypatch.setattr(drive_archive, "run", one_photo_a_call)

    await job.migrate_archive_job(project_id=PROJECT, dry_run=False)
    calls = 1
    while jobs.queued:
        args, kwargs = jobs.queued.pop()
        assert args == ("J1",) and json.loads(json.dumps(kwargs)) == kwargs  # it travels in a Lambda event
        assert jobs.state["J1"]["status"] == JobStatus.PROCESSING
        await job.migrate_archive_job(*args, **kwargs)
        calls += 1

    final = jobs.state["J1"]
    assert calls == 3
    assert final["status"] == JobStatus.COMPLETED and final["progress"] == 1.0
    assert final["result"]["counts"]["copy"] == 3
    assert final["message"].startswith("3 photos: 3 copied to S3")
    assert final["label"] == "Drive archive copy to S3, project p0000000"
    assert all(_path(world.db, m).startswith("s3://") for m in ("m1", "m2", "m3"))


async def test_the_job_is_a_dry_run_unless_told_otherwise(world, jobs, drive_service):
    await job.migrate_archive_job(project_id=PROJECT)

    assert jobs.state["J1"]["status"] == JobStatus.COMPLETED
    assert jobs.state["J1"]["message"].startswith("Dry run, 3 photos: 3 to copy")
    assert world.s3.puts == []


async def test_dry_run_must_be_true_or_false(world, jobs, drive_service):
    await job.migrate_archive_job(project_id=PROJECT, dry_run="false")  # type: ignore[arg-type]

    assert jobs.state == {} and world.s3.puts == []


async def test_problems_finish_the_job_with_errors(world, jobs, drive_service):
    del world.drive.files["f2"]

    await job.migrate_archive_job(project_id=PROJECT, dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.COMPLETED_WITH_ERRORS
    assert jobs.state["J1"]["result"]["problems"][0]["media_id"] == "m2"


async def test_a_stopped_run_fails_the_job_and_says_how_to_carry_on(world, jobs, drive_service):
    world.s3.objects[drive_archive.STOP_KEY] = {"Body": b"", "ContentType": "", "Metadata": {}}

    await job.migrate_archive_job(project_id=PROJECT, dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.FAILED
    assert jobs.state["J1"]["error"].endswith("STOP. Run it again to carry on.")


async def test_a_batch_of_a_finished_job_does_nothing(world, jobs, drive_service):
    jobs.state["J1"] = {"status": JobStatus.FAILED}

    await job.migrate_archive_job("J1", project_id=PROJECT, dry_run=False, cursor={"deployment_id": DEP_A, "after": ""})

    assert world.s3.puts == [] and jobs.state["J1"] == {"status": JobStatus.FAILED}


async def test_without_a_bucket_the_job_fails_before_reading_anything(world, jobs, drive_service, monkeypatch):
    monkeypatch.setattr(settings, "S3_BUCKET", "")

    await job.migrate_archive_job(project_id=PROJECT, dry_run=False)

    assert jobs.state["J1"]["status"] == JobStatus.FAILED and "S3_BUCKET" in jobs.state["J1"]["error"]
    assert world.drive.downloads == []


def test_the_job_is_registered_to_run_on_the_cpu_function():
    from app.jobs import definitions, dispatch

    assert definitions.migrate_archive_job in definitions.JOBS
    assert "migrate_archive_job" not in dispatch.BATCH_JOBS


# ── The Drive reads ──────────────────────────────────────────────────


def test_drive_metadata_of_a_missing_file_is_none():
    import httplib2
    from googleapiclient.errors import HttpError

    from app.services.google_drive import GoogleDriveService

    def not_found():
        raise HttpError(httplib2.Response({"status": 404}), b"")

    svc = GoogleDriveService.__new__(GoogleDriveService)
    svc._service = SimpleNamespace(files=lambda: SimpleNamespace(get=lambda **kw: SimpleNamespace(execute=not_found)))

    assert svc.file_metadata("gone") is None
