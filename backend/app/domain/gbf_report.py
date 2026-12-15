# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The GBF contribution report (#371): what the selected projects contribute to targets 6, 4, 20,
21, 22, 3 and 2 of the Kunming-Montreal Global Biodiversity Framework over a period.

Site-level evidence from wherever the cameras are, never the GBF's national indicators. The
definitions, which the guide's method section quotes (``gbf-contribution-report.md``):

- **Photo verdict:** the one the grid shows, ``public_api.photo_verdict``. Empty photos and
  deleted rows don't count, and a photo without a timestamp is in no period.
- **Detection:** photos of one species at one deployment, each within 30 minutes of the one
  before, count as one: the 30-minute rule, kept in ``tests/gbf_reference.py``.
- **Camera-nights:** the days a deployment's [start, end or now] overlaps the period. It assumes
  the camera ran throughout.
- **Rate:** detections per 100 camera-nights. **Site:** a deployment.
- **Species flags** come from ``taxa``, through ``observations.taxon_id``, else the scientific
  name: invasive is ``invasive_status`` (New Zealand), threatened is an IUCN
  ``conservation_status`` of Vulnerable or worse. A species can be both.
- **First detection:** a deployment with a detection of the species in the period and no earlier
  photo of it there.
- **Reviewed detections** (Target 21): detections counted from the photos a person reviewed,
  beside what each project's GBIF dataset publishes (``domain/gbif_dataset.py``).
- **Inside an area** (Targets 3 and 2, #374): the same counts with ``p_area``. Target 3 counts
  the deployments whose location a protected area covers (``protected_areas``, DOC's Public
  Conservation Land), Target 2 those of projects their admins mark as restoration sites
  (``projects.restoration_site``, self-reported). The function lists the deployments it counted
  (``deployments``, ww-backend#453), so a camera inside that ran in the period and took no photo
  is a site, with its camera-nights.

The photos are counted in the database (#456): ww-backend's ``gbf_report_counts`` (#362) returns
the photo, AI, review and reviewer counts, each flagged species' detections per deployment and
month with their first detections, the reviewed detections per project, and the effort: the
deployments it counted and their camera-nights, in all and per month (#453). Its header lists the
counting rules; ``tests/gbf_reference.py`` keeps the Python they were ported from, which the
local-stack test compares with it. It counts only what the caller may read, so it is called with
the caller's session: as the service role it counts nothing. Here: rates, sites, cameras, the
taxa's names, the sorting, the rounding and GBIF's figures. ``build_report`` and ``area_figures``
are pure, so the tests pin each figure on fixed counts; the projects, deployments and taxa are
read with the service role, so the router checks access first.

``p_area`` and ``restoration_site`` came in one ww-backend change (#442). Until a database has
it, the call with ``p_area`` answers that no such function exists, and ``target_3`` and
``target_2`` are None. The effort keys came later (#453). Until a database returns one, it is
worked out here as before, key by key (``EFFORT``): camera-nights from the deployments' dates,
and Target 3's deployments as those inside with a photo in the period, which leaves out a camera
there that recorded nothing.

Dates are UTC days, the period's last day included.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from app.domain.gbif_dataset import with_gbif_figures
from app.services.db_utils import read_all, rows_of
from app.services.supabase_client import create_service_client

Row = Dict[str, Any]

METHOD_VERSION = "gbf-1"
THREATENED_STATUSES = ("Vulnerable", "Endangered", "Critically Endangered")
COUNTS_FUNCTION = "gbf_report_counts"
# Its p_area values (ww-backend#442), and what a database whose function has no p_area answers a
# call with it: PostgREST finds no such function (PGRST202), or Postgres (42883).
PROTECTED, RESTORATION = "protected", "restoration"
AREA_MISSING = ("PGRST202", "42883")
# Its effort keys (ww-backend#453): the deployments it counted, and their camera-nights in all and
# per UTC month, unrounded. A database before it leaves them out.
EFFORT = ("deployments", "camera_nights", "camera_nights_by_month")

# Taxon ids in one ``in.(...)`` filter, to keep the URL short.
_CHUNK = 100
_TAXON_COLUMNS = "id, scientific_name, common_name, conservation_status, invasive_status"


@dataclass(frozen=True)
class Period:
    """UTC days ``first`` to ``last``, both included: ``[start, end)``."""

    start: datetime
    end: datetime

    @classmethod
    def of_days(cls, first: date, last: date) -> Period:
        return cls(datetime.combine(first, time(), timezone.utc), datetime.combine(last + timedelta(days=1), time(), timezone.utc))


def _ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def camera_nights(deployment: Row, start: datetime, end: datetime, now: datetime) -> float:
    """Days the deployment's ``[deployment_start, deployment_end or now]`` overlaps ``[start, end)``."""
    began = _ts(deployment.get("deployment_start"))
    if began is None:
        return 0.0
    ended = _ts(deployment.get("deployment_end")) or now
    return max(0.0, (min(ended, end) - max(began, start)).total_seconds() / 86400)


def months(period: Period) -> List[tuple[str, datetime, datetime]]:
    """``(YYYY-MM, start, end)`` of each calendar month in the period, clipped to it."""
    out = []
    cur = datetime(period.start.year, period.start.month, 1, tzinfo=timezone.utc)
    while cur < period.end:
        nxt = datetime(cur.year + cur.month // 12, cur.month % 12 + 1, 1, tzinfo=timezone.utc)
        out.append((cur.strftime("%Y-%m"), max(cur, period.start), min(nxt, period.end)))
        cur = nxt
    return out


def rate(detections: int, nights: float) -> Optional[float]:
    """Detections per 100 camera-nights, or None with no camera-nights."""
    return round(detections / nights * 100, 2) if nights > 0 else None


def _species_figures(
    taxon: Row,
    flagged: List[Row],
    first: List[Row],
    nights: float,
    nights_by_month: Dict[str, float],
    deployment_names: Dict[str, str],
) -> Row:
    """One flagged taxon's figures from its ``flagged`` rows (detections per deployment and month)
    and its ``flagged_first`` rows (first detection per deployment, and whether it was seen there
    before the period)."""
    by_month: Dict[str, int] = defaultdict(int)
    for f in flagged:
        by_month[str(f["month"])] += int(f["detections"])
    found = sum(by_month.values())
    firsts = []
    for f in first:
        when = _ts(f.get("first_detection_at"))
        if f.get("seen_before") or when is None:
            continue
        dep = str(f["deployment_id"])
        firsts.append({"deployment_id": dep, "deployment_name": deployment_names.get(dep), "date": when.date().isoformat()})
    return {
        "taxon_id": taxon["id"],
        "scientific_name": taxon.get("scientific_name"),
        "common_name": taxon.get("common_name"),
        "conservation_status": taxon.get("conservation_status"),
        "invasive": bool(taxon.get("invasive_status")),
        "detections": found,
        "rate": rate(found, nights),
        "sites_with": len({str(f["deployment_id"]) for f in flagged}),
        "monthly": [{"month": m, "detections": by_month.get(m, 0), "rate": rate(by_month.get(m, 0), n)} for m, n in nights_by_month.items()],
        "first_detections": sorted(firsts, key=lambda f: (f["date"], f["deployment_name"] or "")),
    }


def _target(species: List[Row], sites: int) -> Row:
    species.sort(key=lambda s: (s["rate"] is None, -(s["rate"] or 0), -s["detections"], s["scientific_name"] or ""))
    return {"sites_monitored": sites, "species_recorded": len(species), "species": species}


def _by_taxon(rows: Iterable[Row]) -> Dict[str, List[Row]]:
    out: Dict[str, List[Row]] = defaultdict(list)
    for r in rows:
        out[str(r["taxon_id"])].append(r)
    return out


def build_report(
    *,
    projects: List[Row],
    deployments: List[Row],
    counts: Row,
    taxa: List[Row],
    first: date,
    last: date,
    now: datetime,
) -> Row:
    """The report from the database's counts (``gbf_report_counts``), the projects' live
    deployments and the flagged taxa the counts name. Camera-nights, in all and per month, are the
    counts' when they have them (``EFFORT``), else worked out from the deployments."""
    period = Period.of_days(first, last)
    nights = {str(d["id"]): camera_nights(d, period.start, period.end, now) for d in deployments}
    with_photos = {str(d) for d in counts.get("deployments_with_photos") or []}
    monitored = [d for d in deployments if nights[str(d["id"])] > 0 or str(d["id"]) in with_photos]
    # The function's effort (#453), else worked out from the deployments, each key on its own.
    counted = counts.get("camera_nights")
    total_nights = sum(nights.values()) if counted is None else float(counted)
    by_month = counts.get("camera_nights_by_month")
    if by_month is None:
        nights_by_month = {key: sum(camera_nights(d, start, end, now) for d in deployments) for key, start, end in months(period)}
    else:
        nights_by_month = {str(m["month"]): float(m["camera_nights"]) for m in by_month}
    names = {str(d["id"]): d.get("name") or "" for d in deployments}

    by_id = {str(t["id"]): t for t in taxa}
    flagged = _by_taxon(counts.get("flagged") or [])
    firsts = _by_taxon(counts.get("flagged_first") or [])
    figures = [
        _species_figures(by_id.get(taxon_id, {"id": taxon_id}), rows, firsts.get(taxon_id, []), total_nights, nights_by_month, names)
        for taxon_id, rows in flagged.items()
    ]
    reviewed = {str(r["project_id"]): int(r["detections"]) for r in counts.get("reviewed_detections") or []}

    return {
        "method_version": METHOD_VERSION,
        "period": {"from": first.isoformat(), "to": last.isoformat()},
        "projects": [{"id": p["id"], "name": p.get("name")} for p in projects],
        "camera_nights_by_month": [{"month": m, "camera_nights": round(n, 2)} for m, n in nights_by_month.items()],
        "target_6": _target([f for f in figures if f["invasive"]], len(monitored)),
        "target_4": _target([f for f in figures if f["conservation_status"] in THREATENED_STATUSES], len(monitored)),
        "target_20": {
            "cameras": len({d.get("device_id") for d in monitored if d.get("device_id")}),
            "sites": len(monitored),
            "camera_nights": round(total_nights, 2),
            "photos": int(counts.get("photos") or 0),
            "photos_with_ai": int(counts.get("photos_with_ai") or 0),
            "photos_reviewed": int(counts.get("photos_reviewed") or 0),
        },
        # GBIF's own figures are added by gbf_report, which may call out.
        "target_21": {
            "reviewed_detections": sum(reviewed.values()),
            "datasets": [
                {
                    "project_id": p["id"],
                    "project_name": p.get("name"),
                    "dataset_key": p.get("gbif_dataset_key"),
                    "reviewed_detections": reviewed.get(str(p["id"]), 0),
                }
                for p in projects
            ],
        },
        "target_22": {"reviewers": int(counts.get("reviewers") or 0)},
    }


def area_figures(*, deployments: List[Row], counts: Row, taxa: List[Row], first: date, last: date, now: datetime) -> Row:
    """Target 3 or 2: the effort and the flagged species, invasive or threatened, at the
    ``deployments`` inside the area, from the counts with ``p_area``. A species that is both is
    listed once."""
    inside = build_report(projects=[], deployments=deployments, counts=counts, taxa=taxa, first=first, last=last, now=now)
    effort = inside["target_20"]
    species = {s["taxon_id"]: s for s in inside["target_6"]["species"] + inside["target_4"]["species"]}
    return {"camera_nights": effort["camera_nights"], "photos": effort["photos"], **_target(list(species.values()), effort["sites"])}


def deployments_inside(deployments: List[Row], counts: Row, before: Iterable[Any]) -> List[Row]:
    """The ``deployments`` the counts with ``p_area`` counted: those their ``deployments`` key names
    (#453), else those ``before`` names, for a database without that key."""
    counted = counts.get("deployments")
    ids = {str(i) for i in (before if counted is None else counted)}
    return [d for d in deployments if str(d["id"]) in ids]


# ── Reads ───────────────────────────────────────────────────────────


def _chunks(ids: List[str], size: int = _CHUNK) -> Iterable[List[str]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def read_counts(user_client, project_ids: List[str], period: Period, area: Optional[str] = None) -> Row:
    """``gbf_report_counts`` for the projects over the period, called as the caller; with ``area``,
    only the deployments inside it."""
    params: Row = {"p_project_ids": project_ids, "p_from": period.start.isoformat(), "p_to": period.end.isoformat()}
    if area is not None:
        params["p_area"] = area
    data = user_client.rpc(COUNTS_FUNCTION, params).execute().data
    if not isinstance(data, dict):
        raise RuntimeError(f"{COUNTS_FUNCTION} returned {type(data).__name__}, not an object")
    return data


def _protected_counts(user_client, project_ids: List[str], period: Period) -> Optional[Row]:
    """The counts inside protected areas, or None where the function has no ``p_area`` yet."""
    try:
        return read_counts(user_client, project_ids, period, PROTECTED)
    except Exception as exc:
        if getattr(exc, "code", None) in AREA_MISSING:
            return None
        raise


def _restoration_sites(svc, projects: List[Row]) -> List[Row]:
    """The projects their admins mark as restoration sites."""
    ids = [p["id"] for p in projects]
    marked = {r["id"] for r in rows_of(svc.table("projects").select("id").in_("id", ids).eq("restoration_site", True).execute())}
    return [p for p in projects if p["id"] in marked]


def _taxa(svc, taxon_ids: List[str]) -> List[Row]:
    rows: List[Row] = []
    for chunk in _chunks(taxon_ids):
        rows += rows_of(svc.table("taxa").select(_TAXON_COLUMNS).in_("id", chunk).execute())
    return rows


def _read_report(user_client, project_ids: List[str], first: date, last: date) -> Optional[Row]:
    svc = create_service_client()
    projects = rows_of(
        svc.table("projects").select("id, name, gbif_dataset_key").in_("id", project_ids).is_("deleted_at", "null").order("name").execute()
    )
    if len(projects) != len(set(project_ids)):
        return None
    deployments = read_all(
        lambda: (
            svc.table("deployments")
            .select("id, name, project_id, device_id, deployment_start, deployment_end")
            .in_("project_id", project_ids)
            .is_("deleted_at", "null")
            .order("id")
        )
    )
    period = Period.of_days(first, last)
    counts = read_counts(user_client, project_ids, period)
    protected = _protected_counts(user_client, project_ids, period)
    restoring = _restoration_sites(svc, projects) if protected is not None else []  # restoration_site came with p_area
    restoration = read_counts(user_client, project_ids, period, RESTORATION) if restoring else {}

    every = [counts, protected or {}, restoration]
    taxa = _taxa(svc, sorted({str(f["taxon_id"]) for c in every for f in c.get("flagged") or []}))
    now = datetime.now(timezone.utc)
    report = build_report(projects=projects, deployments=deployments, counts=counts, taxa=taxa, first=first, last=last, now=now)
    report["target_3"] = report["target_2"] = None
    if protected is not None:
        report["target_3"] = area_figures(
            deployments=deployments_inside(deployments, protected, protected.get("deployments_with_photos") or []),
            counts=protected,
            taxa=taxa,
            first=first,
            last=last,
            now=now,
        )
        marked = {p["id"] for p in restoring}
        report["target_2"] = {
            "projects": [{"id": p["id"], "name": p.get("name")} for p in restoring],
            **area_figures(
                deployments=deployments_inside(deployments, restoration, [d["id"] for d in deployments if d["project_id"] in marked]),
                counts=restoration,
                taxa=taxa,
                first=first,
                last=last,
                now=now,
            ),
        }
    return report


async def gbf_report(user_client, project_ids: List[str], first: date, last: date) -> Optional[Row]:
    """The report for live projects, or None when one of them is not (deleted or unknown).

    ``user_client`` is the caller's session, for ``gbf_report_counts``. The projects, deployments
    and taxa are read with the service role: the caller's access to every project is checked
    before."""
    report = await asyncio.to_thread(_read_report, user_client, project_ids, first, last)
    if report is not None:
        report["target_21"]["datasets"] = await with_gbif_figures(report["target_21"]["datasets"])
    return report
