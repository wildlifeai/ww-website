# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The copy of a project's Google Drive originals to S3, and the rewrite of their paths (#465).

Step 7 of the AWS migration. A photo whose ``media.file_path`` is ``gdrive://<file id>`` is
taken one at a time: the Drive file is read and checked against Drive's size and MD5 and the
row's ``file_hash`` (when it has one), written to :func:`object_store.original_key` in
``S3_BUCKET`` (the key an upload uses, so the resolver reads it as the row's own original) and
checked there. Then a record of its Drive path goes to ``migration/drive-archive/<media id>.json``,
and last the row's path is rewritten to the ``s3://`` path. A reverse run reads each record and
puts the ``gdrive://`` path back. Nothing in Drive is changed or deleted, and nothing in S3 is
deleted.

Every step can be repeated, so a run can stop anywhere and the next one carries on: a row
already on ``s3://`` is not read, an object already in S3 with Drive's size and MD5 is not
written again, and a rewrite applies only while the row still holds the path it was read with.
The object ``migration/drive-archive/STOP`` stops a run before its next photo.

The job around it, in batches on the ``cpu`` function: ``jobs/drive_archive.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, TypeVar

import structlog

from app.config import settings
from app.services import object_store
from app.services.db_utils import read_all, rows_of
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

logger = structlog.get_logger()

GDRIVE = "gdrive://"
S3 = "s3://"
MIGRATION_PREFIX = "migration/drive-archive/"
STOP_KEY = f"{MIGRATION_PREFIX}STOP"
# Photos read from the database at a time.
PAGE_SIZE = 200
# A run stops after this many failures in a row: Drive or S3 is down, or the credential is wrong.
MAX_FAILURES_IN_A_ROW = 20
# The photos with a problem that the job's result names; the counts cover them all.
PROBLEMS_KEPT = 200

# What happened to one photo (in a dry run, what would).
COPY = "copy"  # copied to S3, its path rewritten
REWRITE = "rewrite"  # already in S3, its path rewritten
RESTORE = "restore"  # reverse: its gdrive:// path put back
MISSING = "missing"  # the Drive file is not there; the row is left as it is
MISMATCH = "mismatch"  # Drive's bytes do not give the row's file_hash; left as it is
CHANGED = "changed"  # the row's path changed meanwhile; left as it is
NOT_FROM_DRIVE = "not_from_drive"  # reverse: an s3:// photo this copy did not write
FAILED = "failed"  # an error; left as it is, so the next run tries it again
PROBLEMS = (MISSING, MISMATCH, CHANGED, FAILED)

_LABELS = {
    COPY: ("copied to S3", "to copy"),
    REWRITE: ("already in S3, path rewritten", "already in S3"),
    RESTORE: ("restored to Drive", "to restore"),
    NOT_FROM_DRIVE: ("not from Drive", "not from Drive"),
    MISSING: ("missing in Drive", "missing in Drive"),
    MISMATCH: ("file_hash mismatch", "file_hash mismatch"),
    CHANGED: ("changed meanwhile", "changed meanwhile"),
    FAILED: ("failed", "failed"),
}


class Drive(Protocol):
    """What the copy reads from Drive: ``services.google_drive.GoogleDriveService``, or a stand-in."""

    def file_metadata(self, file_id: str) -> Optional[dict[str, Any]]: ...

    def download(self, file_id: str) -> bytes: ...


@dataclass(frozen=True)
class Outcome:
    """One photo's result: its kind, the path it went (or would go) to, why, and the bytes copied."""

    kind: str
    target: str = ""
    detail: str = ""
    size: int = 0


@dataclass
class Batch:
    """One run's work: counts by kind (and ``bytes``), the photos with a problem, and where to go on.

    ``cursor`` is ``{"deployment_id", "after"}`` (a media id) when photos are left, else None.
    ``halted`` says why the run stopped early, when it did.
    """

    counts: dict[str, int] = field(default_factory=dict)
    problems: list[dict[str, str]] = field(default_factory=list)
    cursor: Optional[dict[str, str]] = None
    halted: str = ""

    def add(self, media_id: str, outcome: Outcome) -> None:
        self.counts[outcome.kind] = self.counts.get(outcome.kind, 0) + 1
        self.counts["bytes"] = self.counts.get("bytes", 0) + outcome.size
        if outcome.kind in PROBLEMS and len(self.problems) < PROBLEMS_KEPT:
            self.problems.append({"media_id": media_id, "outcome": outcome.kind, "detail": outcome.detail})


def merge(totals: dict[str, Any], batch: Batch) -> dict[str, Any]:
    """``{"counts", "problems"}`` of the runs so far, with ``batch`` added."""
    counts = dict(totals.get("counts") or {})
    for kind, n in batch.counts.items():
        counts[kind] = counts.get(kind, 0) + n
    problems = [*(totals.get("problems") or []), *batch.problems][:PROBLEMS_KEPT]
    return {"counts": counts, "problems": problems}


def summary(counts: dict[str, int], *, dry_run: bool) -> str:
    """One line for the job's message: ``Dry run, 12 photos: 10 to copy (31.5 MB), 2 missing in Drive``."""
    photos = sum(n for kind, n in counts.items() if kind in _LABELS)
    parts = []
    for kind, labels in _LABELS.items():
        if counts.get(kind):
            part = f"{counts[kind]:,} {labels[1] if dry_run else labels[0]}"
            if kind == COPY and counts.get("bytes"):
                part += f" ({counts['bytes'] / 1_000_000:,.1f} MB)"
            parts.append(part)
    head = f"{'Dry run, ' if dry_run else ''}{photos:,} photos"
    return f"{head}: {', '.join(parts)}" if parts else head


def record_key(media_id: str) -> str:
    """Where the copy keeps a photo's Drive path, so a reverse run can put it back."""
    return f"{MIGRATION_PREFIX}{media_id}.json"


# ── The database, through the service client ─────────────────────────

T = TypeVar("T")


def _db(call: Callable[[Any], T]) -> T:
    """``call(service client)``, once more on a fresh client when the shared connection was dropped."""
    try:
        return call(create_service_client())
    except Exception as exc:
        if not is_dropped_connection(exc):
            raise
        reset_service_client()
        return call(create_service_client())


def deployment_ids(project_id: str) -> list[str]:
    """The project's deployments by id, soft-deleted ones too: a restore brings their photos back."""
    rows = _db(lambda svc: read_all(lambda: svc.table("deployments").select("id").eq("project_id", project_id).order("id")))
    return [str(r["id"]) for r in rows]


def rows_page(deployment_id: str, prefix: str, after: str) -> list[dict[str, Any]]:
    """Up to :data:`PAGE_SIZE` of the deployment's photos whose path starts with ``prefix``, by id after ``after``."""

    def _read(svc: Any) -> list[dict[str, Any]]:
        query = (
            svc.table("media").select("id, deployment_id, file_path, file_hash").eq("deployment_id", deployment_id).like("file_path", f"{prefix}%")
        )
        if after:
            query = query.gt("id", after)
        return rows_of(query.order("id").limit(PAGE_SIZE).execute())

    return _db(_read)


def set_path(media_id: str, old: str, new: str) -> bool:
    """Point the row at ``new`` if it still holds ``old``; True when it now holds ``new``."""
    if _db(lambda svc: rows_of(svc.table("media").update({"file_path": new}).eq("id", media_id).eq("file_path", old).execute())):
        return True
    # Nothing matched: a repeat of a write that landed before its answer was lost, or a row that changed.
    now = _db(lambda svc: rows_of(svc.table("media").select("file_path").eq("id", media_id).execute()))
    return bool(now) and now[0].get("file_path") == new


async def _rewrite(media_id: str, old: str, new: str, outcome: Outcome) -> Outcome:
    if await asyncio.to_thread(set_path, media_id, old, new):
        return outcome
    return Outcome(CHANGED, target=new, detail=f"the row no longer holds {old}")


# ── One photo ────────────────────────────────────────────────────────


def _matches(head: Optional[dict[str, Any]], size: Optional[int], md5: Optional[str]) -> bool:
    """True when the S3 object has this size and MD5 (its ETag); False when either is unknown."""
    return head is not None and size is not None and bool(md5) and head["size"] == size and head["etag"] == md5


async def copy_row(row: dict[str, Any], project_id: str, drive: Drive, *, dry_run: bool) -> Outcome:
    """Copy one ``gdrive://`` photo to S3 and rewrite its path (a dry run only reads Drive's metadata and S3)."""
    media_id, deployment_id, source = str(row["id"]), str(row["deployment_id"]), str(row["file_path"])
    file_id = source[len(GDRIVE) :]
    meta = await asyncio.to_thread(drive.file_metadata, file_id)
    if meta is None:
        return Outcome(MISSING, detail=f"Drive has no file {file_id} for this account")
    size = int(meta["size"]) if meta.get("size") else None
    md5 = str(meta.get("md5Checksum") or "") or None
    mime = str(meta.get("mimeType") or "")
    content_type = mime if mime.startswith("image/") else "image/jpeg"
    known_hash = str(row.get("file_hash") or "") or None

    if known_hash:
        # Already copied (a run that stopped before the rewrite, or a later upload of the same photo)?
        # The object at the row's hash key holds bytes with that hash, as both writers compute the
        # key from the bytes, so Drive's size and MD5 on it prove it is this file without a download.
        key = object_store.original_key(project_id, deployment_id, known_hash)
        if _matches(await object_store.head_s3(key), size, md5):
            target = object_store.s3_uri(key)
            if dry_run:
                return Outcome(REWRITE, target=target)
            await _write_record(media_id, source, target)
            return await _rewrite(media_id, source, target, Outcome(REWRITE, target=target))
        if dry_run:
            return Outcome(COPY, target=object_store.s3_uri(key), size=size or 0)
    elif dry_run:
        return Outcome(COPY, detail="no file_hash on the row, so the key is known after the download", size=size or 0)

    data = await asyncio.to_thread(drive.download, file_id)
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    if size is not None and len(data) != size:
        return Outcome(FAILED, detail=f"read {len(data)} bytes, Drive says {size}")
    if md5 and digest != md5:
        return Outcome(FAILED, detail="the bytes read do not have Drive's MD5")
    from app.services.archive_names import compute_file_hash

    file_hash = compute_file_hash(data, deployment_id)
    if known_hash and file_hash != known_hash:
        return Outcome(MISMATCH, detail=f"the Drive file's hash is {file_hash}, the row's {known_hash}")

    key = object_store.original_key(project_id, deployment_id, file_hash)
    target = object_store.s3_uri(key)
    kind = REWRITE
    if not _matches(await object_store.head_s3(key), len(data), digest):
        await object_store.put_s3_checked(key, data, content_type, metadata={"drive-file-id": file_id})
        if not _matches(await object_store.head_s3(key), len(data), digest):
            return Outcome(FAILED, target=target, detail="the S3 copy does not have the size and MD5 just written")
        kind = COPY
    await _write_record(media_id, source, target)
    return await _rewrite(media_id, source, target, Outcome(kind, target=target, size=len(data) if kind == COPY else 0))


async def _write_record(media_id: str, drive_path: str, s3_path: str) -> None:
    body = json.dumps({"media_id": media_id, "drive_path": drive_path, "s3_path": s3_path}).encode("utf-8")
    await object_store.put_s3_checked(record_key(media_id), body, "application/json")


async def restore_row(row: dict[str, Any], drive: Drive, *, dry_run: bool) -> Outcome:
    """Put one copied photo's ``gdrive://`` path back, while its Drive file is still there."""
    media_id, current = str(row["id"]), str(row["file_path"])
    found = await object_store.get_object(record_key(media_id), bucket=settings.S3_BUCKET)
    if not found:
        return Outcome(NOT_FROM_DRIVE)
    record = json.loads(found[0])
    source = str(record.get("drive_path") or "")
    if record.get("s3_path") != current or not source.startswith(GDRIVE):
        return Outcome(CHANGED, detail=f"the record is for {record.get('s3_path')}, the row holds {current}")
    if await asyncio.to_thread(drive.file_metadata, source[len(GDRIVE) :]) is None:
        return Outcome(MISSING, target=source, detail="the Drive file is gone, so the row stays on S3")
    if dry_run:
        return Outcome(RESTORE, target=source)
    return await _rewrite(media_id, current, source, Outcome(RESTORE, target=source))


# ── A run over a project ─────────────────────────────────────────────


async def run(
    project_id: str,
    drive: Drive,
    *,
    reverse: bool = False,
    dry_run: bool = True,
    cursor: Optional[dict[str, str]] = None,
    budget_seconds: float = 600.0,
    clock: Callable[[], float] = time.monotonic,
) -> Batch:
    """Copy (or with ``reverse``, restore) the project's photos one at a time, from ``cursor``, for at most ``budget_seconds``.

    Deployments are taken in id order and their photos in id order, so ``cursor`` (the last
    photo done) is where the next run starts. One log line per photo, ``drive_archive_row``.
    """
    started = clock()
    batch = Batch()
    prefix = S3 if reverse else GDRIVE
    start = (cursor or {}).get("deployment_id") or ""
    failures = 0
    for dep in await asyncio.to_thread(deployment_ids, project_id):
        if dep < start:
            continue
        after = ((cursor or {}).get("after") or "") if dep == start else ""
        while True:
            page = await asyncio.to_thread(rows_page, dep, prefix, after)
            for row in page:
                if clock() - started >= budget_seconds:
                    batch.cursor = {"deployment_id": dep, "after": after}
                    return batch
                if await object_store.head_s3(STOP_KEY) is not None:
                    batch.cursor = {"deployment_id": dep, "after": after}
                    batch.halted = f"stopped by s3://{settings.S3_BUCKET}/{STOP_KEY}"
                    return batch
                try:
                    if reverse:
                        outcome = await restore_row(row, drive, dry_run=dry_run)
                    else:
                        outcome = await copy_row(row, project_id, drive, dry_run=dry_run)
                except Exception as exc:  # noqa: BLE001 - one photo's error never stops the others
                    outcome = Outcome(FAILED, detail=f"{type(exc).__name__}: {exc}"[:300])
                media_id = str(row["id"])
                batch.add(media_id, outcome)
                logger.info(
                    "drive_archive_row",
                    media_id=media_id,
                    outcome=outcome.kind,
                    source=row["file_path"],
                    target=outcome.target,
                    detail=outcome.detail,
                    dry_run=dry_run,
                )
                after = media_id
                failures = failures + 1 if outcome.kind == FAILED else 0
                if failures >= MAX_FAILURES_IN_A_ROW:
                    batch.cursor = {"deployment_id": dep, "after": after}
                    batch.halted = f"{failures} photos in a row failed, the last with: {outcome.detail}"
                    return batch
            if len(page) < PAGE_SIZE:
                break
    return batch
