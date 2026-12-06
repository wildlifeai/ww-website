# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""iNaturalist domain — observation management and species identification.

Uses the iNaturalist API v1 (api.inaturalist.org) to:
  - Create observations with photos
  - Poll for community identifications (public, no token)
  - Fetch user profile info

All operations require a valid iNat access token (obtained via OAuth).
"""

from typing import Any, Dict, List, Optional

import httpx
import structlog

from app.services.inat_oauth import (
    INAT_API_BASE,
    get_user_token,
    resolve_api_jwt,
)

logger = structlog.get_logger()


class INatDomainError(Exception):
    """Raised on iNaturalist API operation failures."""

    pass


# ── User profile ─────────────────────────────────────────────────────


async def get_inat_user_profile(user_id: str) -> Dict[str, Any]:
    """Fetch the iNat profile for the connected user.

    Args:
        user_id: The Wildlife Watcher user UUID (looks up stored token).

    Returns:
        iNat user profile dict (login, name, icon, etc.).
    """
    token = await get_user_token(user_id)
    if not token:
        raise INatDomainError("Not connected to iNaturalist")

    api_jwt = await resolve_api_jwt(token)

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{INAT_API_BASE}/users/me",
            headers={"Authorization": api_jwt},
        )

    if response.status_code != 200:
        raise INatDomainError("Failed to fetch iNat user profile")

    results = response.json().get("results", [])
    if not results:
        raise INatDomainError("No user profile returned")

    return results[0]


# ── Observation creation ─────────────────────────────────────────────


async def create_observation(
    user_id: str,
    species_guess: str,
    latitude: float,
    longitude: float,
    observed_on: str,
    description: Optional[str] = None,
    geoprivacy: str = "obscured",
) -> Dict[str, Any]:
    """Create a new iNaturalist observation.

    Args:
        user_id: Wildlife Watcher user UUID.
        species_guess: Initial species identification (from AI model).
        latitude: GPS latitude.
        longitude: GPS longitude.
        observed_on: ISO date string (YYYY-MM-DD).
        description: Optional observation notes.
        geoprivacy: 'open', 'obscured', or 'private'. Default 'obscured'.

    Returns:
        The created observation record from iNat.
    """
    token = await get_user_token(user_id)
    if not token:
        raise INatDomainError("Not connected to iNaturalist")

    api_jwt = await resolve_api_jwt(token)

    observation_data = {
        "observation": {
            "species_guess": species_guess,
            "latitude": latitude,
            "longitude": longitude,
            "observed_on_string": observed_on,
            "geoprivacy": geoprivacy,
        }
    }

    if description:
        observation_data["observation"]["description"] = description

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{INAT_API_BASE}/observations",
            json=observation_data,
            headers={"Authorization": api_jwt},
        )

    if response.status_code not in (200, 201):
        logger.error(
            "inat_create_observation_failed",
            status=response.status_code,
            body=response.text[:500],
        )
        raise INatDomainError(f"Failed to create observation: {response.status_code}")

    result = response.json()
    logger.info("inat_observation_created", id=result.get("id"))
    return result


async def upload_observation_photo(
    user_id: str,
    observation_id: int,
    photo_bytes: bytes,
    filename: str = "photo.jpg",
) -> Dict[str, Any]:
    """Attach a photo to an existing iNat observation.

    Args:
        user_id: Wildlife Watcher user UUID.
        observation_id: The iNat observation ID.
        photo_bytes: Raw image bytes.
        filename: Original filename.

    Returns:
        The created photo record from iNat.
    """
    token = await get_user_token(user_id)
    if not token:
        raise INatDomainError("Not connected to iNaturalist")

    api_jwt = await resolve_api_jwt(token)

    files = {
        "file": (filename, photo_bytes, "image/jpeg"),
    }
    data = {
        "observation_photo[observation_id]": str(observation_id),
    }

    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(
            f"{INAT_API_BASE}/observation_photos",
            files=files,
            data=data,
            headers={"Authorization": api_jwt},
        )

    if response.status_code not in (200, 201):
        raise INatDomainError(f"Failed to upload photo: {response.status_code}")

    result = response.json()
    logger.info("inat_photo_uploaded", observation_id=observation_id)
    return result


# ── Observation polling ──────────────────────────────────────────────


# GET /v1/taxa/{ids} answers at most this many taxa a request.
_TAXA_PER_REQUEST = 30


def community_taxon_of(obs: Dict[str, Any]) -> tuple[Optional[int], Optional[str]]:
    """The community taxon of one ``GET /v1/observations`` result, as ``(iNaturalist id, name)``.

    v1 has no ``community_taxon`` object (#123): it gives ``community_taxon_id`` beside the
    observation's own ``taxon``. The name is that taxon's when its id is the community taxon's,
    the usual case, else that of a current identification of the community taxon. It is None when
    neither carries it, as when two identifications disagree on the species and the community
    settles on their genus: :func:`batch_poll_observations` then asks ``/v1/taxa`` for it.
    ``(None, None)`` when the community has no taxon yet.
    """
    community_id = obs.get("community_taxon_id")
    if not community_id:
        return None, None
    taxon = obs.get("taxon") or {}
    if taxon.get("id") == community_id and taxon.get("name"):
        return community_id, taxon["name"]
    for ident in obs.get("identifications") or []:
        ident_taxon = ident.get("taxon") or {}
        if ident.get("current", True) and ident_taxon.get("id") == community_id and ident_taxon.get("name"):
            return community_id, ident_taxon["name"]
    return community_id, None


async def _taxon_names(client: httpx.AsyncClient, taxon_ids: List[int]) -> Dict[int, str]:
    """The scientific names of iNaturalist taxa by id, from the public ``/v1/taxa/{ids}``.

    Best effort: a request that fails leaves its taxa out, and the sync stores those
    observations' quality grade without a community taxon until a later sync finds it.
    """
    names: Dict[int, str] = {}
    for i in range(0, len(taxon_ids), _TAXA_PER_REQUEST):
        chunk = taxon_ids[i : i + _TAXA_PER_REQUEST]
        try:
            response = await client.get(f"{INAT_API_BASE}/taxa/{','.join(str(t) for t in chunk)}")
        except httpx.HTTPError as exc:
            logger.warning("inat_taxa_lookup_failed", count=len(chunk), error=str(exc))
            continue
        if response.status_code != 200:
            logger.warning("inat_taxa_lookup_failed", count=len(chunk), status=response.status_code)
            continue
        for taxon in response.json().get("results", []):
            if taxon.get("id") and taxon.get("name"):
                names[taxon["id"]] = taxon["name"]
    return names


async def batch_poll_observations(
    observation_ids: List[int],
) -> List[Dict[str, Any]]:
    """The quality grade and community taxon of up to 200 observations, from the public API.

    One ``GET /v1/observations?id=...`` for all of them, and one ``/v1/taxa`` request per 30
    community taxa whose name the observation itself does not carry (:func:`community_taxon_of`).
    """
    if not observation_ids:
        return []

    # iNat allows comma-separated IDs
    ids_str = ",".join(str(i) for i in observation_ids[:200])

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{INAT_API_BASE}/observations",
            params={"id": ids_str, "per_page": 200},
        )
        if response.status_code != 200:
            raise INatDomainError("Failed to batch fetch observations")

        results = []
        for obs in response.json().get("results", []):
            community_id, community_name = community_taxon_of(obs)
            results.append(
                {
                    "id": obs.get("id"),
                    "quality_grade": obs.get("quality_grade"),
                    "community_taxon_id": community_id,
                    "community_taxon": community_name,
                    "species_guess": obs.get("species_guess"),
                    "identifications_count": obs.get("identifications_count", 0),
                    "uri": obs.get("uri"),
                }
            )

        unnamed = sorted({r["community_taxon_id"] for r in results if r["community_taxon_id"] and not r["community_taxon"]})
        if unnamed:
            names = await _taxon_names(client, unnamed)
            for r in results:
                if r["community_taxon_id"] and not r["community_taxon"]:
                    r["community_taxon"] = names.get(r["community_taxon_id"])

    return results


async def search_and_fetch_inat_taxon(scientific_name: str) -> Optional[Dict[str, Any]]:
    """Search for a taxon by scientific name and fetch its complete lineage.

    Returns a dictionary matching the `taxa` table schema, or None if not found
    or if the iNat API request fails.
    """
    async with httpx.AsyncClient(timeout=15) as client:
        # Step 1: Search for the taxon ID
        search_res = await client.get(
            f"{INAT_API_BASE}/taxa/autocomplete",
            params={"q": scientific_name, "per_page": 1},
        )
        if search_res.status_code != 200 or not search_res.json().get("results"):
            return None

        taxon_id = search_res.json()["results"][0].get("id")
        if not taxon_id:
            return None

        # Step 2: Fetch the full taxon details
        detail_res = await client.get(f"{INAT_API_BASE}/taxa/{taxon_id}")
        if detail_res.status_code != 200 or not detail_res.json().get("results"):
            return None

        taxon = detail_res.json()["results"][0]

    rank = taxon.get("rank")
    allowed_ranks = {"kingdom", "phylum", "class", "order", "family", "genus", "species", "subspecies"}
    if rank not in allowed_ranks:
        return None

    lineage = {"kingdom": None, "phylum": None, "class": None, "order_name": None, "family": None, "genus": None, "species": None}

    for ancestor in taxon.get("ancestors", []):
        a_rank = ancestor.get("rank")
        a_name = ancestor.get("name")
        if a_rank == "kingdom":
            lineage["kingdom"] = a_name
        elif a_rank == "phylum":
            lineage["phylum"] = a_name
        elif a_rank == "class":
            lineage["class"] = a_name
        elif a_rank == "order":
            lineage["order_name"] = a_name
        elif a_rank == "family":
            lineage["family"] = a_name
        elif a_rank == "genus":
            lineage["genus"] = a_name

    name = taxon.get("name")
    if rank == "kingdom":
        lineage["kingdom"] = name
    elif rank == "phylum":
        lineage["phylum"] = name
    elif rank == "class":
        lineage["class"] = name
    elif rank == "order":
        lineage["order_name"] = name
    elif rank == "family":
        lineage["family"] = name
    elif rank == "genus":
        lineage["genus"] = name
    elif rank in ("species", "subspecies"):
        lineage["species"] = name

    conservation_status = None
    cs_obj = taxon.get("conservation_status")
    if cs_obj and isinstance(cs_obj, dict):
        conservation_status = cs_obj.get("status")
    else:
        cs_list = taxon.get("conservation_statuses", [])
        if cs_list and isinstance(cs_list, list):
            conservation_status = cs_list[0].get("status")

    return {
        "scientific_name": name,
        "common_name": taxon.get("preferred_common_name") or taxon.get("name"),
        "rank": rank,
        "kingdom": lineage["kingdom"],
        "phylum": lineage["phylum"],
        "class": lineage["class"],
        "order_name": lineage["order_name"],
        "family": lineage["family"],
        "genus": lineage["genus"],
        "species": lineage["species"],
        "gbif_taxon_id": str(taxon.get("gbif_id")) if taxon.get("gbif_id") else None,
        "inat_taxon_id": str(taxon_id),
        "nzor_id": None,
        "conservation_status": conservation_status,
        "invasive_status": False,
    }
