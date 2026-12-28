# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The read level follows the database's rule for a project's rows (#792).

Routes that read a deployment, project, photo or cluster do so with the service role, which
bypasses RLS, so ``authz`` decides who reads. Its read level granted any role on the project's
organisation, while RLS shows a project's rows only to ``has_project_role(..., 'project_viewer')``:
a role on the project itself, ``organisation_manager`` of its organisation, or ``ww_admin``. An
``organisation_member`` with no role on the project could therefore read through the API what
the database hides from them. The read level is now ``_can_read``.
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import authz
from tests.fake_postgrest import FakeDB

ORG, OTHER_ORG = "org-1", "org-2"


def _role(role, scope_type, scope_id, **extra):
    return {"role": role, "scope_type": scope_type, "scope_id": scope_id, **extra}


ORG_MEMBER = _role("organisation_member", "organisation", ORG)
ORG_MANAGER = _role("organisation_manager", "organisation", ORG)
VIEWER_P1 = _role("project_viewer", "project", "p1")
WW_ADMIN = _role("ww_admin", "system", None)


@pytest.mark.parametrize(
    ("roles", "project_id", "expected"),
    [
        ([ORG_MEMBER], "p1", False),  # the case of #792
        ([ORG_MEMBER, VIEWER_P1], "p1", True),
        ([ORG_MEMBER, VIEWER_P1], "p2", False),
        ([VIEWER_P1], "p1", True),
        ([_role("project_member", "project", "p1")], "p1", True),
        ([_role("project_admin", "project", "p1")], "p1", True),
        ([ORG_MANAGER], "p1", True),
        ([_role("organisation_manager", "organisation", OTHER_ORG)], "p1", False),
        ([WW_ADMIN], "p1", True),
        # A system-scope role that is not ww_admin reads no project, as has_project_role says.
        ([_role("organisation_manager", "system", None)], "p1", False),
        ([_role("project_viewer", "project", "p1", expires_at="2000-01-01T00:00:00Z")], "p1", False),
        ([], "p1", False),
    ],
)
def test_a_project_resource_is_read_by_the_project_viewer_rule(roles, project_id, expected):
    assert authz._can_read(roles, ORG, project_id) is expected


@pytest.mark.parametrize(
    ("roles", "org_id", "expected"),
    [
        ([ORG_MEMBER], ORG, True),
        ([ORG_MANAGER], ORG, True),
        ([ORG_MEMBER], OTHER_ORG, False),
        ([VIEWER_P1], ORG, False),
        ([WW_ADMIN], ORG, True),
    ],
)
def test_an_organisation_alone_is_read_by_any_role_on_it(roles, org_id, expected):
    assert authz._can_read(roles, org_id, None) is expected


def _db(roles):
    return FakeDB(
        {
            "projects": [{"id": "p1", "organisation_id": ORG}, {"id": "p2", "organisation_id": ORG}],
            "deployments": [{"id": "d1", "project_id": "p1"}, {"id": "d2", "project_id": "p2"}],
            "media": [{"id": "m1", "deployment_id": "d1"}],
            "cluster_assignments": [{"id": "c1", "deployment_id": "d1"}],
            "user_roles": [{"user_id": "u1", "is_active": True, **r} for r in roles],
        }
    )


@pytest.mark.parametrize("resource", [{"deployment_id": "d1"}, {"project_id": "p1"}, {"media_id": "m1"}, {"cluster_assignment_id": "c1"}])
async def test_an_organisation_member_with_no_project_role_reads_nothing_of_the_project(monkeypatch, resource):
    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER]).client)
    with pytest.raises(HTTPException) as refused:
        await authz.assert_access("u1", **resource)
    assert refused.value.status_code == 404


async def test_their_organisation_itself_stays_readable(monkeypatch):
    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER]).client)
    await authz.assert_access("u1", org_id=ORG)


@pytest.mark.parametrize("roles", [[ORG_MEMBER, VIEWER_P1], [ORG_MANAGER], [WW_ADMIN]])
async def test_a_project_role_a_manager_and_an_admin_still_read(monkeypatch, roles):
    monkeypatch.setattr(authz, "create_service_client", _db(roles).client)
    await authz.assert_access("u1", deployment_id="d1")


async def test_a_body_list_keeps_only_the_deployments_of_projects_the_caller_reads(monkeypatch):
    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER, VIEWER_P1]).client)
    assert await authz.accessible_deployment_ids("u1", ["d1", "d2", "nope"]) == ["d1"]
    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER]).client)
    assert await authz.accessible_deployment_ids("u1", ["d1", "d2"]) == []


async def test_a_write_by_someone_who_cannot_read_is_not_found_rather_than_refused(monkeypatch):
    """403 tells the caller the project exists, so it is kept for those who may read it."""
    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER]).client)
    with pytest.raises(HTTPException) as hidden:
        await authz.assert_write("u1", deployment_id="d1")
    assert hidden.value.status_code == 404

    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MANAGER]).client)
    with pytest.raises(HTTPException) as refused:
        await authz.assert_write("u1", deployment_id="d1")
    assert refused.value.status_code == 403


def test_the_clusters_route_answers_404_to_an_organisation_member_with_no_project_role(monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_user
    from app.main import app

    monkeypatch.setattr(authz, "create_service_client", _db([ORG_MEMBER]).client)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", email="t@ww.ai")
    try:
        r = TestClient(app).get("/api/brain/clusters/d1")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert r.status_code == 404
