# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Archived projects (#657).

Archiving a project, in Settings on the website or in the mobile app, sets ``projects.is_archived``
and clears ``is_active``. It hides the project and stops new work in it: a route that adds photos
or starts AI work in a project calls :func:`refuse_if_archived`, whose :class:`ProjectArchived` the
app answers as ``409 PROJECT_ARCHIVED`` (``main.py``). Reading, exports and reports are unchanged.
A batch job queued before the archive ends at the cron's queue check or at the claim
(``domain/batch_lease.py``, #682), and the nightly grouping fill-in skips archived projects
(``embedding_lifecycle.ungrouped_deployments``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Iterable, Optional

from app.services.db_utils import rows_of
from app.services.supabase_client import create_service_client

CODE = "PROJECT_ARCHIVED"
MESSAGE = "This project is archived. Unarchive it in Settings first."

# Ids per request, so the in.(...) list stays well inside a URL.
_CHUNK = 200


class ProjectArchived(Exception):
    """The work names a project that is archived."""

    def __init__(self) -> None:
        super().__init__(MESSAGE)


def _one(value: Any) -> Optional[dict]:
    """A to-one embed, which PostgREST may nest as an object or a one-element list."""
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, dict) else None


def _ids(values: Iterable[Optional[str]]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def archived_project_ids(svc, project_ids: Iterable[Optional[str]]) -> set[str]:
    """The projects among ``project_ids`` that are archived. Blocking."""
    ids, out = _ids(project_ids), set()
    for start in range(0, len(ids), _CHUNK):
        resp = svc.table("projects").select("id").in_("id", ids[start : start + _CHUNK]).eq("is_archived", True).execute()
        out |= {r["id"] for r in rows_of(resp)}
    return out


def archived_deployment_ids(svc, deployment_ids: Iterable[Optional[str]]) -> set[str]:
    """The deployments among ``deployment_ids`` whose project is archived. Blocking."""
    ids, out = _ids(deployment_ids), set()
    for start in range(0, len(ids), _CHUNK):
        resp = svc.table("deployments").select("id, projects(is_archived)").in_("id", ids[start : start + _CHUNK]).execute()
        out |= {r["id"] for r in rows_of(resp) if (_one(r.get("projects")) or {}).get("is_archived")}
    return out


def archived_media_ids(svc, media_ids: Iterable[Optional[str]]) -> set[str]:
    """The photos among ``media_ids`` whose project is archived. Blocking."""
    ids, out = _ids(media_ids), set()
    for start in range(0, len(ids), _CHUNK):
        resp = svc.table("media").select("id, deployments(projects(is_archived))").in_("id", ids[start : start + _CHUNK]).execute()
        for row in rows_of(resp):
            project = _one((_one(row.get("deployments")) or {}).get("projects"))
            if (project or {}).get("is_archived"):
                out.add(row["id"])
    return out


def is_archived_row(project: Any) -> bool:
    """Whether a ``projects(is_archived)`` embed says the project is archived."""
    return bool((_one(project) or {}).get("is_archived"))


async def refuse_if_archived(
    *,
    project_ids: Iterable[Optional[str]] = (),
    deployment_ids: Iterable[Optional[str]] = (),
    media_ids: Iterable[Optional[str]] = (),
) -> None:
    """Raise :class:`ProjectArchived` when any of the projects, or the project of any of the
    deployments or photos, is archived. Call it after the access check, so an archived project
    in another organisation still answers ``404``."""
    projects, deployments, media = _ids(project_ids), _ids(deployment_ids), _ids(media_ids)

    def _any() -> bool:
        svc = create_service_client()
        return bool(archived_project_ids(svc, projects) or archived_deployment_ids(svc, deployments) or archived_media_ids(svc, media))

    if (projects or deployments or media) and await asyncio.to_thread(_any):
        raise ProjectArchived()
