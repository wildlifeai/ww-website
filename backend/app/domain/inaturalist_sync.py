# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sync community identifications from iNaturalist back into Wildlife Watcher.

Polls the public iNat API for the quality grade and community taxon of the observations
we published (tracked in inat_observations), and updates each mapping row: sync_status,
quality_grade, community_taxon (the name) and community_taxon_id (the local ``taxa`` row of
that name, when there is one), last_synced_at. That drives the thumbnail iNat badge.

A research-grade community identification is also written on each photo of the observation
(``inat_observation_media``) as one ``observations`` row (#123, decided by Victor 6 Dec 2026):
``source_type='inaturalist'``, ``review_status='unreviewed'``, no ``classification_method``,
``classified_by='iNaturalist community'``. It is never a verdict: ``public_api.photo_verdict``
and the frontend's ``photoVerdict`` read past it, ww-backend counts it nowhere (#435), and the
photo card shows it apart from the labels. ww-backend's ``uq_observations_inaturalist_media``
allows one live row per photo, so a later sync updates that row, and removes it when the
observation is no longer research grade.

A database without #435 refuses the value with 23514 (its ``source_type`` CHECK). The sync
then logs it once, writes no more rows in that run, and goes on with the rest.

Reconciliation uses the stored mapping (inat_observation_id -> our row), so no scraping or
original_filename guesswork is needed. Runs with the service role (bypasses RLS), started by
POST /api/inat/sync, which runs it as ``sync_inat_job`` (``jobs/inat_sync.py``).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import structlog

from app.domain.inaturalist import batch_poll_observations
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

_OPEN_STATES = ["uploaded", "needs_id", "research", "disagreement"]

# The photo row of a community identification (ww-backend#435).
INATURALIST_SOURCE = "inaturalist"
INAT_CLASSIFIED_BY = "iNaturalist community"
_CHECK_VIOLATION = "23514"  # a database without #435: source_type has no 'inaturalist'
_UNIQUE_VIOLATION = "23505"  # another sync wrote the photo's row first
# Photo ids per read, rows per insert or delete request.
_CHUNK = 100
_WRITE_CHUNK = 50


def _derive_status(quality_grade: Optional[str], community: Optional[str], guess: Optional[str]) -> str:
    """Map iNat quality_grade + community taxon (vs our guess) → badge state."""
    if quality_grade == "research":
        if community and guess and community.strip().lower() != guess.strip().lower():
            return "disagreement"
        return "research"
    if quality_grade == "needs_id":
        return "needs_id"
    return "uploaded"  # casual / unknown — still on iNat, no consensus yet


async def sync_inat_identifications(
    user_id: Optional[str] = None,
    limit: int = 200,
    progress: Optional[Callable[[int, int], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Poll iNat for community IDs and reconcile them into Wildlife Watcher.

    Args:
        user_id: limit to one user's published observations (None = all users).
        limit: max iNat observations to poll in this run (batch cap is 200).
        progress: awaited with (done, total) before each observation, for the job's progress.
    """
    svc = create_service_client()

    def _load_rows():
        q = (
            svc.table("inat_observations")
            .select("id, deployment_id, user_id, inat_observation_id, species_guess, sync_status")
            .not_.is_("inat_observation_id", "null")
            .in_("sync_status", _OPEN_STATES)
        )
        if user_id:
            q = q.eq("user_id", user_id)
        return rows_of(q.limit(limit).execute())

    rows = await asyncio.to_thread(_load_rows)
    result: Dict[str, Any] = {
        "checked": len(rows),
        "updated": 0,
        "research": 0,
        "disagreement": 0,
        "community_ids": 0,
        "photos_written": 0,
        "photos_removed": 0,
        "photos_refused": 0,
    }
    if not rows:
        return result

    inat_ids = [r["inat_observation_id"] for r in rows if r.get("inat_observation_id")]
    polled = await batch_poll_observations(inat_ids)
    poll_by_id = {p["id"]: p for p in polled}
    names = sorted({p["community_taxon"] for p in polled if p.get("community_taxon")})
    local_taxa = await asyncio.to_thread(_local_taxa, svc, names) if names else {}
    now = datetime.now(timezone.utc).isoformat()
    # The polled observations, and each research-grade one's (deployment, name, taxon) for its photos.
    polled_rows: List[str] = []
    research: Dict[str, Tuple[str, str, Optional[str]]] = {}

    for done, r in enumerate(rows):
        if progress:
            await progress(done, len(rows))
        p = poll_by_id.get(r["inat_observation_id"])
        if not p:
            continue
        quality = p.get("quality_grade")
        community = p.get("community_taxon") or None
        new_status = _derive_status(quality, community, r.get("species_guess"))

        def _update(r=r, new_status=new_status, quality=quality, community=community):
            svc.table("inat_observations").update(
                {
                    "sync_status": new_status,
                    "quality_grade": quality,
                    "community_taxon": community,
                    "community_taxon_id": local_taxa.get(community.lower()) if community else None,
                    "last_synced_at": now,
                }
            ).eq("id", r["id"]).execute()

        await asyncio.to_thread(_update)
        result["updated"] += 1
        polled_rows.append(r["id"])
        if quality == "research" and community:
            research[r["id"]] = (r["deployment_id"], community, local_taxa.get(community.lower()))
        if community:
            result["community_ids"] += 1
        if new_status == "research":
            result["research"] += 1
        elif new_status == "disagreement":
            result["disagreement"] += 1

    if polled_rows:
        result.update(await asyncio.to_thread(write_photo_rows, svc, polled_rows, research, now))
    logger.info("inat_sync_complete", user_id=user_id, **result)
    return result


def write_photo_rows(svc: Any, polled_rows: List[str], research: Dict[str, Tuple[str, str, Optional[str]]], now: str) -> Dict[str, int]:
    """Bring the ``inaturalist`` row of each photo of ``polled_rows`` (inat_observations ids) in
    line with the poll: one row on each photo of a research-grade observation (``research``:
    row id to its deployment, community taxon name and local taxon id), none on the others.
    Blocking. Returns the photos written (added or changed), removed and refused."""
    counts = {"photos_written": 0, "photos_removed": 0, "photos_refused": 0}
    want: Dict[str, Tuple[str, str, Optional[str]]] = {}
    photos: List[str] = []
    for part in _chunks(polled_rows, _CHUNK):
        for link in rows_of(svc.table("inat_observation_media").select("media_id, inat_observation_id").in_("inat_observation_id", part).execute()):
            media_id = link.get("media_id")
            if not media_id:
                continue
            photos.append(media_id)
            if link.get("inat_observation_id") in research:
                want[media_id] = research[link["inat_observation_id"]]
    # Deleted rows too: one soft-deleted with its deployment is changed in place, as a new live row
    # beside it would stop the deployment's restore on the one live row per photo.
    have: Dict[str, dict] = {}
    for part in _chunks(sorted(set(photos)), _CHUNK):
        for o in rows_of(
            svc.table("observations")
            .select("id, media_id, scientific_name, taxon_id")
            .eq("source_type", INATURALIST_SOURCE)
            .in_("media_id", part)
            .order("id")
            .execute()
        ):
            have.setdefault(o["media_id"], o)

    gone = [o["id"] for m, o in have.items() if m not in want]
    for part in _chunks(gone, _WRITE_CHUNK):
        svc.table("observations").delete().in_("id", part).execute()
    counts["photos_removed"] = len(gone)

    changed: Dict[Tuple[str, Optional[str]], List[str]] = {}
    for media_id, (_deployment, name, taxon_id) in want.items():
        o = have.get(media_id)
        if o and (o.get("scientific_name"), o.get("taxon_id")) != (name, taxon_id):
            changed.setdefault((name, taxon_id), []).append(o["id"])
    for (name, taxon_id), ids in changed.items():
        patch = {"scientific_name": name, "taxon_id": taxon_id, "classification_timestamp": now}
        for part in _chunks(ids, _WRITE_CHUNK):
            svc.table("observations").update(patch).in_("id", part).execute()
        counts["photos_written"] += len(ids)

    new = [_photo_row(media_id, *want[media_id], now) for media_id in sorted(want) if media_id not in have]
    for i, part in enumerate(_chunks(new, _WRITE_CHUNK)):
        try:
            counts["photos_written"] += _insert(svc, part)
        except Exception as exc:
            if getattr(exc, "code", None) != _CHECK_VIOLATION:
                raise
            counts["photos_refused"] = len(new) - i * _WRITE_CHUNK
            logger.warning(
                "inat_photo_rows_refused",
                reason="this database has no source_type 'inaturalist' yet (ww-backend#435)",
                photos=counts["photos_refused"],
            )
            break
    return counts


def _photo_row(media_id: str, deployment_id: str, name: str, taxon_id: Optional[str], now: str) -> dict:
    return {
        "media_id": media_id,
        "deployment_id": deployment_id,
        "observation_level": "media",
        "observation_type": "animal",
        "scientific_name": name,
        "taxon_id": taxon_id,
        "source_type": INATURALIST_SOURCE,
        "review_status": "unreviewed",
        "classification_method": None,
        "classified_by": INAT_CLASSIFIED_BY,
        "classification_timestamp": now,
    }


def _insert(svc: Any, rows: List[dict]) -> int:
    """Insert ``rows``; when another sync wrote one of the photos' rows first (23505), one at a
    time, leaving that photo to the next sync. Returns the rows inserted."""
    try:
        svc.table("observations").insert(rows).execute()
        return len(rows)
    except Exception as exc:
        if getattr(exc, "code", None) != _UNIQUE_VIOLATION:
            raise
    if len(rows) == 1:
        return 0
    return sum(_insert(svc, [row]) for row in rows)


def _chunks(items: List[Any], size: int) -> List[List[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _local_taxa(svc: Any, names: List[str]) -> Dict[str, str]:
    """The local ``taxa`` id of each scientific name that has one, keyed by the lower-cased name."""
    found: Dict[str, str] = {}
    for name in names:
        rows = rows_of(svc.table("taxa").select("id, scientific_name").ilike("scientific_name", name).limit(1).execute())
        if rows:
            found[name.lower()] = rows[0]["id"]
    return found
