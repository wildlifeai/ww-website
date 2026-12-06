#!/usr/bin/env python3
# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""
export_fn_dataset.py
====================
The false-negative dataset (#167, architecture report section 15): every photo of the given
projects or deployments that a presence stage called blank and a person called an animal,
appended to ``<out>/index.csv``. Which photos count, and how ``missed_by`` and
``recovered_by`` are worked out: ``app/domain/fn_dataset.py``.

The index only gains rows. A photo already in it keeps its row, so fill in ``taxonomy`` (one or
more of ``ir_low_contrast camouflage partial_body small_subject motion_blur rain vegetation
border other``, separated by semicolons) and ``notes`` by hand, and the next export keeps them;
it lists any taxonomy value outside that list. A photo whose label a person later changes stays
in the index and is counted as no longer a miss.

``--snapshot`` also writes ``<out>/snapshots/<YYYY-MM-DD>/index.csv`` (UTC), the frozen copy a
benchmark run cites, and refuses to replace one that exists.

Reads with the service role (``SUPABASE_URL`` and ``SUPABASE_SERVICE_ROLE_KEY``, from the
repo's ``.env``), so it reads whichever database those name. It writes nothing there.

Usage (from ``backend/``)::

    python scripts/export_fn_dataset.py --project <project id> --out fn-dataset
    python scripts/export_fn_dataset.py --deployment <id> --deployment <id> --out fn-dataset --snapshot
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Allow running as ``python scripts/export_fn_dataset.py`` from backend/ (app.* imports).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain.fn_dataset import bad_taxonomy, find_misses, merge, read_index, write_index  # noqa: E402
from app.services.db_utils import read_all  # noqa: E402


@dataclass
class Summary:
    found: int = 0
    added: int = 0
    total: int = 0
    no_longer_missed: int = 0
    bad_taxonomy: list[tuple[str, str]] = field(default_factory=list)
    snapshot: Optional[Path] = None


def deployments_of(svc: Any, project_ids: list[str]) -> list[str]:
    """The live deployments of the projects."""
    if not project_ids:
        return []
    rows = read_all(lambda: svc.table("deployments").select("id").in_("project_id", project_ids).is_("deleted_at", "null").order("id"))
    return [r["id"] for r in rows]


def export(svc: Any, deployment_ids: list[str], out: Path, snapshot_date: Optional[str] = None) -> Summary:
    """Append the deployments' new misses to ``out/index.csv``, and snapshot it on ``snapshot_date``."""
    index = out / "index.csv"
    snapshot = out / "snapshots" / snapshot_date / "index.csv" if snapshot_date else None
    if snapshot is not None and snapshot.exists():
        raise FileExistsError(f"{snapshot} exists: a snapshot is frozen once written")
    existing = read_index(index.read_text(encoding="utf-8")) if index.exists() else []
    found = find_misses(svc, deployment_ids)
    rows, added = merge(existing, found)
    out.mkdir(parents=True, exist_ok=True)
    text = write_index(rows)
    index.write_text(text, encoding="utf-8", newline="\n")
    if snapshot is not None:
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(text, encoding="utf-8", newline="\n")
    scanned = set(deployment_ids)
    still = {r["media_id"] for r in found}
    return Summary(
        found=len(found),
        added=added,
        total=len(rows),
        no_longer_missed=sum(1 for r in existing if r["deployment_id"] in scanned and r["media_id"] not in still),
        bad_taxonomy=bad_taxonomy(rows),
        snapshot=snapshot,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1] if __doc__ else None)
    parser.add_argument("--project", action="append", default=[], help="a project id; repeat for more")
    parser.add_argument("--deployment", action="append", default=[], help="a deployment id; repeat for more")
    parser.add_argument("--out", type=Path, default=Path("fn-dataset"), help="the dataset folder (default fn-dataset)")
    parser.add_argument("--snapshot", action="store_true", help="also write snapshots/<today, UTC>/index.csv")
    args = parser.parse_args(argv)
    if not args.project and not args.deployment:
        parser.error("give at least one --project or --deployment")

    from app.services.supabase_client import create_service_client

    svc = create_service_client()
    deployment_ids = sorted(set(args.deployment) | set(deployments_of(svc, args.project)))
    date = datetime.now(timezone.utc).date().isoformat() if args.snapshot else None
    try:
        summary = export(svc, deployment_ids, args.out, date)
    except FileExistsError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{len(deployment_ids)} deployments: {summary.found} misses, {summary.added} new. {summary.total} rows in {args.out / 'index.csv'}.")
    if summary.no_longer_missed:
        print(f"{summary.no_longer_missed} rows are no longer a miss (a person changed the label); kept, the index only gains rows.")
    for media_id, value in summary.bad_taxonomy:
        print(f"Unknown taxonomy {value!r} on {media_id}.")
    if summary.snapshot is not None:
        print(f"Snapshot: {summary.snapshot}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
