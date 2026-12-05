# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The move of the renditions from Supabase Storage to S3, and the rewrite of their URLs (#688).

Thumbnails, previews and crops written before ``RENDITIONS_BASE_URL`` was set sit in the public
Supabase bucket ``SUPABASE_MEDIA_BUCKET``, and their URLs in ``media_assets.thumbnail_url``,
``preview_url``, ``animal_crop_url`` and ``observations.crop_url`` point there. This copies each
one to ``renditions/<path>`` in ``S3_BUCKET``, the key ``services/storage.upload_rendition``
writes, so the URL ``RENDITIONS_BASE_URL/<path>`` serves the same file, and then rewrites the
row. A ``media`` row's renditions (its ``media_assets`` row) and an observation's crop are each
one row of the run.

Every step can be repeated, so a run can stop anywhere and the next one carries on: a URL already
on ``RENDITIONS_BASE_URL`` is not read, an object already in S3 is not written again, and a
rewrite applies only while each column still holds the URL it was read with. The object
``migration/renditions/STOP`` stops a run before its next row. A reverse run points the URLs back
at Supabase, for the files still there. Nothing in Supabase or S3 is deleted: the bucket goes
once the rewrite is checked (ww-backend#428).

The job around it, in batches on the ``cpu`` function: ``jobs/rendition_move.py``.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, TypeVar

import structlog

from app.config import settings
from app.services import object_store
from app.services.db_utils import read_all, rows_of
from app.services.storage import RENDITION_CACHE_CONTROL, rendition_key, rendition_url, supabase_rendition_prefix
from app.services.supabase_client import create_service_client, is_dropped_connection, reset_service_client

logger = structlog.get_logger()

MIGRATION_PREFIX = "migration/renditions/"
STOP_KEY = f"{MIGRATION_PREFIX}STOP"
# Rows read from the database at a time.
PAGE_SIZE = 200
# A run stops after this many failures in a row: Supabase or S3 is down, or a setting is wrong.
MAX_FAILURES_IN_A_ROW = 20
# The rows with a problem that the job's result names; the counts cover them all.
PROBLEMS_KEPT = 200

# The URL columns each table holds a rendition in.
MEDIA_ASSET_COLUMNS = ("thumbnail_url", "preview_url", "animal_crop_url")
OBSERVATION_COLUMNS = ("crop_url",)
# A deployment's rows are taken table by table, in this order.
TABLES = ("media", "observations")

# What happened to one row (in a dry run, what would).
COPY = "copy"  # at least one file copied to S3, the URLs rewritten
REWRITE = "rewrite"  # the files already in S3, the URLs rewritten
RESTORE = "restore"  # reverse: the URLs pointed back at Supabase
MISSING = "missing"  # a file is not in the bucket read from; that URL is left, the others moved
CHANGED = "changed"  # the row changed meanwhile; left as it is
FAILED = "failed"  # an error; left as it is, so the next run tries it again
PROBLEMS = (MISSING, CHANGED, FAILED)

_LABELS = {
    COPY: ("copied to S3", "to copy"),
    REWRITE: ("already in S3, URLs rewritten", "already in S3"),
    RESTORE: ("pointed back at Supabase", "to point back at Supabase"),
    MISSING: ("with a file missing", "with a file missing"),
    CHANGED: ("changed meanwhile", "changed meanwhile"),
    FAILED: ("failed", "failed"),
}


class Source(Protocol):
    """Where the move reads from: ``services.storage.SupabaseRenditions``, or a stand-in."""

    async def size(self, path: str) -> Optional[int]: ...

    async def read(self, path: str) -> Optional[tuple[bytes, str]]: ...


@dataclass(frozen=True)
class Outcome:
    """One row's result: its kind, the columns moved (or that would be), why, and what was copied."""

    kind: str
    columns: tuple[str, ...] = ()
    detail: str = ""
    size: int = 0
    files: int = 0


@dataclass
class Batch:
    """One run's work: counts by kind (and ``bytes``, ``files``), the rows with a problem, and where to go on.

    ``cursor`` is ``{"deployment_id", "table", "after"}`` (a row id) when rows are left, else None.
    ``halted`` says why the run stopped early, when it did.
    """

    counts: dict[str, int] = field(default_factory=dict)
    problems: list[dict[str, str]] = field(default_factory=list)
    cursor: Optional[dict[str, str]] = None
    halted: str = ""

    def add(self, table: str, row_id: str, outcome: Outcome) -> None:
        self.counts[outcome.kind] = self.counts.get(outcome.kind, 0) + 1
        self.counts["bytes"] = self.counts.get("bytes", 0) + outcome.size
        self.counts["files"] = self.counts.get("files", 0) + outcome.files
        if outcome.kind in PROBLEMS and len(self.problems) < PROBLEMS_KEPT:
            self.problems.append({"table": table, "id": row_id, "outcome": outcome.kind, "detail": outcome.detail})


def merge(totals: dict[str, Any], batch: Batch) -> dict[str, Any]:
    """``{"counts", "problems"}`` of the runs so far, with ``batch`` added."""
    counts = dict(totals.get("counts") or {})
    for kind, n in batch.counts.items():
        counts[kind] = counts.get(kind, 0) + n
    problems = [*(totals.get("problems") or []), *batch.problems][:PROBLEMS_KEPT]
    return {"counts": counts, "problems": problems}


def summary(counts: dict[str, int], *, dry_run: bool) -> str:
    """One line for the job's message: ``Dry run, 12 rows: 10 to copy (24 files, 1.5 MB), 2 already in S3``."""
    rows = sum(n for kind, n in counts.items() if kind in _LABELS)
    parts = []
    for kind, labels in _LABELS.items():
        if counts.get(kind):
            part = f"{counts[kind]:,} {labels[1] if dry_run else labels[0]}"
            if kind == COPY and counts.get("files"):
                part += f" ({counts['files']:,} files, {counts.get('bytes', 0) / 1_000_000:,.1f} MB)"
            parts.append(part)
    head = f"{'Dry run, ' if dry_run else ''}{rows:,} rows"
    return f"{head}: {', '.join(parts)}" if parts else head


def check_settings() -> str:
    """Why the move cannot run here, or ``""`` when it can."""
    if not settings.RENDITIONS_BASE_URL.strip():
        return "RENDITIONS_BASE_URL is not set, so there is nowhere to move the renditions to"
    if not settings.S3_BUCKET:
        return "S3_BUCKET is not set, so there is no bucket to copy to"
    return ""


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


def deployment_ids(project_id: str = "") -> list[str]:
    """The deployments by id, of ``project_id`` or of every project, soft-deleted ones too: a restore brings their photos back."""

    def _query(svc: Any) -> Any:
        query = svc.table("deployments").select("id")
        return query.eq("project_id", project_id) if project_id else query

    rows = _db(lambda svc: read_all(lambda: _query(svc).order("id")))
    return [str(r["id"]) for r in rows]


def rows_page(table: str, deployment_id: str, after: str) -> list[dict[str, Any]]:
    """Up to :data:`PAGE_SIZE` of the deployment's rows in ``table``, by id after ``after``.

    ``media`` rows come with their ``media_assets``; observations only those with a crop. Rows
    whose URLs need nothing are read too and skipped (:func:`_moves`), so a page is never empty
    while rows are left.
    """

    def _read(svc: Any) -> list[dict[str, Any]]:
        if table == "media":
            query = svc.table("media").select(f"id, deployment_id, media_assets({', '.join(MEDIA_ASSET_COLUMNS)})")
        else:
            query = svc.table("observations").select("id, deployment_id, crop_url").not_.is_("crop_url", "null")
        query = query.eq("deployment_id", deployment_id)
        if after:
            query = query.gt("id", after)
        return rows_of(query.order("id").limit(PAGE_SIZE).execute())

    return _db(_read)


def _urls(table: str, row: dict[str, Any]) -> dict[str, str]:
    """The row's rendition URLs by column, the empty ones left out."""
    if table == "media":
        assets = row.get("media_assets")
        if isinstance(assets, list):  # an embed read as one-to-many
            assets = assets[0] if assets else None
        return {c: str((assets or {}).get(c) or "") for c in MEDIA_ASSET_COLUMNS if (assets or {}).get(c)}
    return {c: str(row.get(c) or "") for c in OBSERVATION_COLUMNS if row.get(c)}


def set_urls(table: str, row_id: str, old: dict[str, str], new: dict[str, str]) -> bool:
    """Point the row's columns at ``new`` if each still holds its ``old``; True when they now hold ``new``."""

    def _update(svc: Any) -> list[dict[str, Any]]:
        if table == "media":
            query = svc.table("media_assets").update(new).eq("media_id", row_id)
        else:
            query = svc.table("observations").update(new).eq("id", row_id)
        for column, value in old.items():
            query = query.eq(column, value)
        return rows_of(query.execute())

    if _db(_update):
        return True
    # Nothing matched: a repeat of a write that landed before its answer was lost, or a row that changed.
    if table == "media":
        now = _db(lambda svc: rows_of(svc.table("media_assets").select(", ".join(new)).eq("media_id", row_id).execute()))
    else:
        now = _db(lambda svc: rows_of(svc.table("observations").select(", ".join(new)).eq("id", row_id).execute()))
    return bool(now) and all(now[0].get(c) == v for c, v in new.items())


# ── One row ──────────────────────────────────────────────────────────


def _moves(urls: dict[str, str], *, reverse: bool) -> dict[str, str]:
    """``{column: path}`` of the URLs this run moves: on the Supabase bucket, or with ``reverse`` on ``RENDITIONS_BASE_URL``."""
    prefix = rendition_url("") if reverse else supabase_rendition_prefix()
    return {c: url[len(prefix) :] for c, url in urls.items() if url.startswith(prefix) and len(url) > len(prefix)}


async def _copy(path: str, source: Source, *, dry_run: bool) -> tuple[str, int]:
    """One file to S3: ``("in_s3", 0)``, ``("copy", bytes)`` or ``("missing", 0)``."""
    key = rendition_key(path)
    if await object_store.head_s3(key) is not None:
        return "in_s3", 0
    if dry_run:
        size = await source.size(path)
        return ("missing", 0) if size is None else ("copy", size)
    found = await source.read(path)
    if found is None:
        return "missing", 0
    data, content_type = found
    await object_store.put_s3_checked(key, data, content_type, cache_control=RENDITION_CACHE_CONTROL)
    head = await object_store.head_s3(key)
    if head is None or head["size"] != len(data):
        raise RuntimeError(f"the S3 copy of {path} does not have the {len(data)} bytes just written")
    return "copy", len(data)


async def move_row(table: str, row: dict[str, Any], source: Source, *, dry_run: bool) -> Optional[Outcome]:
    """Copy one row's Supabase renditions to S3 and rewrite its URLs; None when it has none to move."""
    urls = _urls(table, row)
    moves = _moves(urls, reverse=False)
    if not moves:
        return None
    old, new, missing = {}, {}, []
    size = files = 0
    for column, path in moves.items():
        state, n = await _copy(path, source, dry_run=dry_run)
        if state == "missing":
            missing.append(column)
            continue
        old[column], new[column] = urls[column], rendition_url(path)
        size, files = size + n, files + (state == "copy")
    detail = f"not in {settings.SUPABASE_MEDIA_BUCKET}: {', '.join(missing)}" if missing else ""
    if new and not dry_run and not await asyncio.to_thread(set_urls, table, str(row["id"]), old, new):
        return Outcome(CHANGED, tuple(new), "the row no longer holds the URLs read", size, files)
    kind = MISSING if missing else COPY if files else REWRITE
    return Outcome(kind, tuple(new), detail, size, files)


async def restore_row(table: str, row: dict[str, Any], source: Source, *, dry_run: bool) -> Optional[Outcome]:
    """Point one row's URLs back at Supabase, for the files still there; None when none is on S3."""
    urls = _urls(table, row)
    moves = _moves(urls, reverse=True)
    if not moves:
        return None
    old, new, missing = {}, {}, []
    prefix = supabase_rendition_prefix()
    for column, path in moves.items():
        if await source.size(path) is None:
            missing.append(column)
            continue
        old[column], new[column] = urls[column], f"{prefix}{path}"
    detail = f"not in {settings.SUPABASE_MEDIA_BUCKET}, so left on S3: {', '.join(missing)}" if missing else ""
    if new and not dry_run and not await asyncio.to_thread(set_urls, table, str(row["id"]), old, new):
        return Outcome(CHANGED, tuple(new), "the row no longer holds the URLs read")
    return Outcome(MISSING if missing else RESTORE, tuple(new), detail)


# ── A run ────────────────────────────────────────────────────────────


async def run(
    source: Source,
    *,
    project_id: str = "",
    reverse: bool = False,
    dry_run: bool = True,
    cursor: Optional[dict[str, str]] = None,
    budget_seconds: float = 600.0,
    clock: Callable[[], float] = time.monotonic,
) -> Batch:
    """Move (or with ``reverse``, point back) the renditions one row at a time, from ``cursor``, for at most ``budget_seconds``.

    Deployments are taken in id order, each one's ``media`` rows and then its observations in id
    order, so ``cursor`` (the last row done) is where the next run starts. A row with nothing to
    move costs one database read and nothing else; each other row first checks the time and the
    STOP object, and logs one line, ``rendition_move_row``.
    """
    started = clock()
    batch = Batch()
    start = (cursor or {}).get("deployment_id") or ""
    start_table = (cursor or {}).get("table") or TABLES[0]
    failures = 0
    for dep in await asyncio.to_thread(deployment_ids, project_id):
        if dep < start:
            continue
        for table in TABLES:
            if dep == start and TABLES.index(table) < TABLES.index(start_table):
                continue
            after = ((cursor or {}).get("after") or "") if (dep == start and table == start_table) else ""
            while True:
                page = await asyncio.to_thread(rows_page, table, dep, after)
                for row in page:
                    row_id = str(row["id"])
                    if not _moves(_urls(table, row), reverse=reverse):
                        after = row_id  # nothing to move: no S3 or Storage call, no log line
                        continue
                    if clock() - started >= budget_seconds:
                        batch.cursor = {"deployment_id": dep, "table": table, "after": after}
                        return batch
                    if await object_store.head_s3(STOP_KEY) is not None:
                        batch.cursor = {"deployment_id": dep, "table": table, "after": after}
                        batch.halted = f"stopped by s3://{settings.S3_BUCKET}/{STOP_KEY}"
                        return batch
                    try:
                        if reverse:
                            outcome = await restore_row(table, row, source, dry_run=dry_run)
                        else:
                            outcome = await move_row(table, row, source, dry_run=dry_run)
                    except Exception as exc:  # noqa: BLE001 - one row's error never stops the others
                        outcome = Outcome(FAILED, detail=f"{type(exc).__name__}: {exc}"[:300])
                    after = row_id
                    if outcome is None:  # nothing to move after all (checked above, so not expected)
                        continue
                    batch.add(table, row_id, outcome)
                    logger.info(
                        "rendition_move_row",
                        table=table,
                        id=row_id,
                        outcome=outcome.kind,
                        columns=list(outcome.columns),
                        detail=outcome.detail,
                        dry_run=dry_run,
                        reverse=reverse,
                    )
                    failures = failures + 1 if outcome.kind == FAILED else 0
                    if failures >= MAX_FAILURES_IN_A_ROW:
                        batch.cursor = {"deployment_id": dep, "table": table, "after": after}
                        batch.halted = f"{failures} rows in a row failed, the last with: {outcome.detail}"
                        return batch
                if len(page) < PAGE_SIZE:
                    break
    return batch
