# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Correct a deployment's location as the signed-in user (ww-website#288, #582).

Location lives on each ``deployments`` row; there is no locations table. The write runs on the
caller's own Supabase client, never the service role.

:func:`correct_location` calls ``set_deployment_location`` (ww-backend#416), which lets any
project_member correct the location, writes all seven location columns as given and stamps
``location_changed_by`` and ``location_changed_at``; of two corrections the later one stands.
Where the function does not exist yet (PostgREST ``PGRST202``: a database before that migration),
it falls back to :func:`apply_location_update`, a table UPDATE that RLS allows only to the creator
while they still hold project_member on the project, or a project_admin (ww-backend#260). RLS
refuses an UPDATE silently, as 0 rows, so the update asks for the row back and an empty answer is
a refusal.

``timezone`` is recomputed from the new coordinates, the only derived value a location edit
re-runs (ww-backend#260). The database rebuilds ``location`` from latitude and longitude itself
(``sync_geolocation``).

Callers run these inside ``asyncio.to_thread``: they are synchronous Supabase calls, and the first
``resolve_timezone`` loads the timezonefinder dataset.

``fill_missing_timezones`` is the other way a deployment gets its zone (#309): the app creates
deployments without one, so the website asks for the zones of the deployments it shows.
"""

from dataclasses import dataclass
from typing import Any, Literal, Optional

from app.domain.photo_preprocessing import resolve_timezone
from app.services.db_utils import rows_of

# What the edit form shows and the endpoint returns.
LOCATION_COLUMNS = (
    "id",
    "location_name",
    "location_description",
    "latitude",
    "longitude",
    "altitude",
    "accuracy",
    "timezone",
)

Outcome = Literal["updated", "forbidden", "not_found"]

# The correction function (ww-backend#416) and what PostgREST answers when a database lacks it.
CORRECTION_FUNCTION = "set_deployment_location"
FUNCTION_MISSING = "PGRST202"
# Its refusals: not signed in or not a project_member; the deployment or its project is missing or
# soft-deleted; a null id.
_REFUSED = "42501"
_NOT_FOUND = ("P0002", "22004")


@dataclass(frozen=True)
class Correction:
    """What a correction did. ``row`` holds the location as the database now has it, with
    ``location_changed_by``, ``location_changed_at`` and ``applied``. ``members`` is True when
    ``set_deployment_location`` answered, so a refusal means "not a member of the project"; False
    when the table UPDATE did, where only the creator or a project_admin may write."""

    outcome: Outcome
    row: Optional[dict] = None
    members: bool = True


def location_update(fields: dict[str, Any]) -> dict[str, Any]:
    """The row patch: the six location columns as given, plus ``timezone`` from the coordinates.

    No coordinates means no time zone, so display falls back as it does for any deployment
    without GPS.
    """
    return {**fields, "timezone": resolve_timezone(fields.get("latitude"), fields.get("longitude"))}


def apply_location_update(user_client: Any, deployment_id: str, update: dict[str, Any]) -> tuple[Outcome, Optional[dict]]:
    """Write ``update`` as the caller and return what the database now holds.

    0 rows updated is ``forbidden`` when the caller can still read the deployment (RLS refused
    the write) and ``not_found`` when they cannot see it at all.
    """
    rows = user_client.table("deployments").update(update).eq("id", deployment_id).is_("deleted_at", "null").execute().data
    if rows:
        return "updated", {k: rows[0].get(k) for k in LOCATION_COLUMNS}
    visible = user_client.table("deployments").select("id").eq("id", deployment_id).is_("deleted_at", "null").execute().data
    return ("forbidden" if visible else "not_found"), None


def correct_location(user_client: Any, deployment_id: str, update: dict[str, Any]) -> Correction:
    """Write ``update`` (from :func:`location_update`) through ``set_deployment_location`` as the
    caller, or through :func:`apply_location_update` where the function does not exist yet.

    Every column is passed as given, so the caller sends the stored value of any field the user
    did not change. ``applied`` is False when a newer correction already stands (the app's, made
    later than this one): ``row`` then holds that one.
    """
    params = {
        "p_deployment_id": deployment_id,
        "p_location_name": update.get("location_name"),
        "p_location_description": update.get("location_description"),
        "p_latitude": update.get("latitude"),
        "p_longitude": update.get("longitude"),
        "p_altitude": update.get("altitude"),
        "p_accuracy": update.get("accuracy"),
        "p_timezone": update.get("timezone"),
    }
    try:
        data = user_client.rpc(CORRECTION_FUNCTION, params).execute().data
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == FUNCTION_MISSING:
            # The older rule (creator or project admin) and no record of who changed it.
            outcome, row = apply_location_update(user_client, deployment_id, update)
            if row is not None:
                row = {**row, "location_changed_by": None, "location_changed_at": None, "applied": True}
            return Correction(outcome, row, members=False)
        if code == _REFUSED:
            return Correction("forbidden")
        if code in _NOT_FOUND:
            return Correction("not_found")
        raise
    if not isinstance(data, dict):
        raise RuntimeError(f"{CORRECTION_FUNCTION} answered {data!r}")
    row = {k: data.get("deployment_id" if k == "id" else k) for k in LOCATION_COLUMNS}
    row.update(
        location_changed_by=data.get("location_changed_by"),
        location_changed_at=data.get("location_changed_at"),
        applied=bool(data.get("applied")),
    )
    return Correction("updated", row)


# One request's worth of deployments: what a project selection shows, well under PostgREST's
# 1,000-row cap on the read.
MAX_TIMEZONE_FILL = 500


def fill_missing_timezones(user_client: Any, service_client: Any, deployment_ids: list[str]) -> dict[str, str]:
    """Store the time zone of each listed deployment that has coordinates and no zone.

    The read runs as the caller, so only deployments they can see are filled. The write uses the
    service role, because RLS lets only the creator or a project_admin update a deployment and any
    member who views one should get local times. It is bounded to what the read returned, writes
    only ``timezone``, only while it is still empty, and only the zone of the row's own
    coordinates, so it can't change anything a person entered.

    Returns ``{deployment_id: zone}`` for the deployments given a zone.
    """
    if not deployment_ids:
        return {}
    rows = rows_of(
        user_client.table("deployments")
        .select("id, latitude, longitude")
        .in_("id", deployment_ids)
        .is_("timezone", "null")
        .is_("deleted_at", "null")
        .not_.is_("latitude", "null")
        .not_.is_("longitude", "null")
        .execute()
    )
    filled: dict[str, str] = {}
    for row in rows:
        zone = resolve_timezone(row.get("latitude"), row.get("longitude"))
        if not zone:
            continue
        service_client.table("deployments").update({"timezone": zone}).eq("id", row["id"]).is_("timezone", "null").execute()
        filled[row["id"]] = zone
    return filled
