# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sync community identifications from iNaturalist back into Wildlife Watcher.

Polls the public iNat API for the quality grade and community taxon of the observations
we published (tracked in inat_observations), and updates each mapping row: sync_status,
quality_grade, community_taxon (the name) and community_taxon_id (the local ``taxa`` row of
that name, when there is one), last_synced_at. That drives the thumbnail iNat badge.

Nothing is written to ``observations`` yet (#123). Victor decided on 6 Dec 2026 that a
community identification becomes its own non-human row, shown apart from human labels and
never counted as a human verdict. The ``source_type='consensus'`` row this module used to
write would have been ``consensus_approved`` at research grade, a human verdict, and that
write never ran because the poll read a field v1 does not return. The new row waits on a
ww-backend change (a source_type of its own, kept out of the photo verdict's SQL port).

Reconciliation uses the stored mapping (inat_observation_id -> our row), so no scraping or
original_filename guesswork is needed. Runs with the service role (bypasses RLS), started by
POST /api/inat/sync, which runs it as ``sync_inat_job`` (``jobs/inat_sync.py``).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import structlog

from app.domain.inaturalist import batch_poll_observations
from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

logger = structlog.get_logger()

_OPEN_STATES = ["uploaded", "needs_id", "research", "disagreement"]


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
    }
    if not rows:
        return result

    inat_ids = [r["inat_observation_id"] for r in rows if r.get("inat_observation_id")]
    polled = await batch_poll_observations(inat_ids)
    poll_by_id = {p["id"]: p for p in polled}
    names = sorted({p["community_taxon"] for p in polled if p.get("community_taxon")})
    local_taxa = await asyncio.to_thread(_local_taxa, svc, names) if names else {}
    now = datetime.now(timezone.utc).isoformat()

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
        if community:
            result["community_ids"] += 1
        if new_status == "research":
            result["research"] += 1
        elif new_status == "disagreement":
            result["disagreement"] += 1

    logger.info("inat_sync_complete", user_id=user_id, **result)
    return result


def _local_taxa(svc: Any, names: List[str]) -> Dict[str, str]:
    """The local ``taxa`` id of each scientific name that has one, keyed by the lower-cased name."""
    found: Dict[str, str] = {}
    for name in names:
        rows = rows_of(svc.table("taxa").select("id, scientific_name").ilike("scientific_name", name).limit(1).execute())
        if rows:
            found[name.lower()] = rows[0]["id"]
    return found
