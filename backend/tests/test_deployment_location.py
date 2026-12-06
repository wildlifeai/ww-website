# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Editing a deployment's location (ww-website#288, #582): the write runs as the caller through
set_deployment_location, or a table UPDATE where the database lacks it (a 0-row update is a
refusal), and the time zone follows the new coordinates."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from postgrest.exceptions import APIError

DEP_ID = "e10f7c43-1111-4222-8333-944455556666"


class _Result:
    def __init__(self, data):
        self.data = data


# What PostgREST raises for a function the database does not have (before ww-backend#416).
MISSING = APIError({"code": "PGRST202", "message": "Could not find the function public.set_deployment_location"})


def _user_client(updated_rows, visible_rows=(), rpc=MISSING):
    """A user client whose UPDATE answers ``updated_rows`` and whose SELECT answers ``visible_rows``.

    ``rpc`` is what ``set_deployment_location`` answers: its jsonb, or an exception it raises. By
    default the function is missing, so the table UPDATE runs.
    """
    client = MagicMock()
    if isinstance(rpc, Exception):
        client.rpc.return_value.execute.side_effect = rpc
    else:
        client.rpc.return_value.execute.return_value = _Result(rpc)
    update_chain, select_chain = MagicMock(), MagicMock()
    for chain, rows in ((update_chain, updated_rows), (select_chain, list(visible_rows))):
        chain.eq.return_value = chain
        chain.is_.return_value = chain
        chain.execute.return_value = _Result(rows)
    table = MagicMock()
    table.update.return_value = update_chain
    table.select.return_value = select_chain
    client.table.return_value = table
    return client, table


# ── domain ───────────────────────────────────────────────────────────────────


def test_location_update_recomputes_timezone(monkeypatch):
    monkeypatch.setattr("app.domain.deployment_location.resolve_timezone", lambda lat, lon: f"tz:{lat},{lon}")
    from app.domain.deployment_location import location_update

    out = location_update({"location_name": "Ridge", "latitude": -41.2, "longitude": 174.7})
    assert out == {"location_name": "Ridge", "latitude": -41.2, "longitude": 174.7, "timezone": "tz:-41.2,174.7"}


def test_location_update_without_coordinates_clears_timezone():
    from app.domain.deployment_location import location_update

    assert location_update({"location_name": "Ridge", "latitude": None, "longitude": None})["timezone"] is None


def test_apply_returns_the_stored_row():
    from app.domain.deployment_location import apply_location_update

    stored = {"id": DEP_ID, "location_name": "Ridge", "timezone": "Pacific/Auckland", "project_id": "p", "setup_by": "u"}
    client, table = _user_client([stored])
    outcome, row = apply_location_update(client, DEP_ID, {"location_name": "Ridge"})
    assert outcome == "updated"
    assert row["location_name"] == "Ridge" and row["timezone"] == "Pacific/Auckland"
    assert "project_id" not in row and "setup_by" not in row
    table.update.assert_called_once_with({"location_name": "Ridge"})


def test_apply_zero_rows_on_a_visible_deployment_is_forbidden():
    from app.domain.deployment_location import apply_location_update

    client, _ = _user_client([], visible_rows=[{"id": DEP_ID}])
    assert apply_location_update(client, DEP_ID, {"location_name": "x"}) == ("forbidden", None)


def test_apply_zero_rows_on_an_unseen_deployment_is_not_found():
    from app.domain.deployment_location import apply_location_update

    client, _ = _user_client([], visible_rows=[])
    assert apply_location_update(client, DEP_ID, {"location_name": "x"}) == ("not_found", None)


def _corrected(**changes):
    """What set_deployment_location returns for DEP_ID."""
    return {
        "deployment_id": DEP_ID,
        "location_name": "Ridge track",
        "location_description": None,
        "latitude": -41.2,
        "longitude": 174.7,
        "altitude": 120.0,
        "accuracy": None,
        "timezone": "Pacific/Auckland",
        "location_changed_by": "user-1",
        "location_changed_at": "2026-12-06T10:00:00+00:00",
        "applied": True,
        **changes,
    }


UPDATE = {
    "location_name": "Ridge track",
    "location_description": None,
    "latitude": -41.2,
    "longitude": 174.7,
    "altitude": 120.0,
    "accuracy": None,
    "timezone": "Pacific/Auckland",
}


def test_correct_calls_the_function_with_every_column_as_given():
    from app.domain.deployment_location import CORRECTION_FUNCTION, correct_location

    client, table = _user_client([], rpc=_corrected())
    result = correct_location(client, DEP_ID, UPDATE)
    name, params = client.rpc.call_args.args
    assert name == CORRECTION_FUNCTION
    # Unchanged columns go through as they were sent, blanks as null; no p_changed_at, so the server's now.
    assert params == {
        "p_deployment_id": DEP_ID,
        "p_location_name": "Ridge track",
        "p_location_description": None,
        "p_latitude": -41.2,
        "p_longitude": 174.7,
        "p_altitude": 120.0,
        "p_accuracy": None,
        "p_timezone": "Pacific/Auckland",
    }
    assert result.outcome == "updated" and result.members
    assert result.row["id"] == DEP_ID and result.row["timezone"] == "Pacific/Auckland"
    assert result.row["location_changed_by"] == "user-1" and result.row["applied"] is True
    table.update.assert_not_called()


def test_correct_reports_a_later_correction_that_stands():
    from app.domain.deployment_location import correct_location

    newer = _corrected(applied=False, latitude=-41.3, location_changed_by="app-user", location_changed_at="2026-12-06T11:00:00+00:00")
    client, _ = _user_client([], rpc=newer)
    result = correct_location(client, DEP_ID, UPDATE)
    assert result.outcome == "updated"
    assert result.row["applied"] is False and result.row["latitude"] == -41.3 and result.row["location_changed_by"] == "app-user"


@pytest.mark.parametrize(("code", "outcome"), [("42501", "forbidden"), ("P0002", "not_found"), ("22004", "not_found")])
def test_correct_maps_the_function_refusals(code, outcome):
    from app.domain.deployment_location import correct_location

    client, table = _user_client([], rpc=APIError({"code": code, "message": "no"}))
    result = correct_location(client, DEP_ID, UPDATE)
    assert (result.outcome, result.row, result.members) == (outcome, None, True)
    table.update.assert_not_called()


def test_correct_falls_back_to_the_update_where_the_function_is_missing():
    from app.domain.deployment_location import correct_location

    stored = {"id": DEP_ID, "location_name": "Ridge track", "timezone": "Pacific/Auckland"}
    client, table = _user_client([stored])
    result = correct_location(client, DEP_ID, UPDATE)
    assert result.outcome == "updated" and not result.members
    assert result.row["location_name"] == "Ridge track" and result.row["applied"] is True
    assert result.row["location_changed_at"] is None
    table.update.assert_called_once_with(UPDATE)


def test_correct_fallback_refusal_names_the_creator_rule():
    from app.domain.deployment_location import correct_location

    client, _ = _user_client([], visible_rows=[{"id": DEP_ID}])
    result = correct_location(client, DEP_ID, UPDATE)
    assert (result.outcome, result.members) == ("forbidden", False)


def test_correct_raises_any_other_error():
    from app.domain.deployment_location import correct_location

    client, _ = _user_client([], rpc=APIError({"code": "23514", "message": "violates check"}))
    with pytest.raises(APIError):
        correct_location(client, DEP_ID, UPDATE)


# ── PATCH /api/deployments/{id}/location ─────────────────────────────────────


@pytest.fixture
def api(monkeypatch):
    """A test client signed in as a non-demo user, with the user client swappable per test."""
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_user, get_user_client
    from app.main import app

    monkeypatch.setattr("app.domain.deployment_location.resolve_timezone", lambda lat, lon: "Pacific/Auckland" if lat is not None else None)
    holder = {}
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user-1", app_metadata={})
    app.dependency_overrides[get_user_client] = lambda: holder["client"]
    yield TestClient(app), holder
    app.dependency_overrides.clear()


BODY = {"location_name": " Ridge track ", "location_description": "", "latitude": -41.2, "longitude": 174.7, "altitude": 120, "accuracy": None}


def test_patch_writes_as_the_user_and_returns_the_row(api):
    client, holder = api
    stored = {"id": DEP_ID, "location_name": "Ridge track", "latitude": -41.2, "longitude": 174.7, "timezone": "Pacific/Auckland"}
    holder["client"], table = _user_client([stored])
    res = client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY)
    assert res.status_code == 200
    assert res.json()["data"]["timezone"] == "Pacific/Auckland"
    sent = table.update.call_args.args[0]
    assert sent["location_name"] == "Ridge track"
    assert sent["location_description"] is None
    assert sent["timezone"] == "Pacific/Auckland"
    assert set(sent) == {"location_name", "location_description", "latitude", "longitude", "altitude", "accuracy", "timezone"}


def test_patch_corrects_through_the_function_as_any_member(api):
    client, holder = api
    holder["client"], table = _user_client([], rpc=_corrected())
    res = client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["id"] == DEP_ID and data["location_changed_at"] == "2026-12-06T10:00:00+00:00" and data["applied"] is True
    params = holder["client"].rpc.call_args.args[1]
    assert params["p_location_name"] == "Ridge track" and params["p_location_description"] is None
    assert params["p_timezone"] == "Pacific/Auckland"
    table.update.assert_not_called()


def test_patch_refused_by_the_function_is_403_naming_members(api):
    client, holder = api
    holder["client"], _ = _user_client([], rpc=APIError({"code": "42501", "message": "Permission denied"}))
    res = client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY)
    assert res.status_code == 403
    assert "members" in res.json()["detail"]


def test_patch_missing_deployment_from_the_function_is_404(api):
    client, holder = api
    holder["client"], _ = _user_client([], rpc=APIError({"code": "P0002", "message": "Deployment not found"}))
    assert client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY).status_code == 404


@pytest.mark.parametrize("code", ["23502", "23514"])
def test_patch_function_constraint_violation_is_422(api, code):
    client, holder = api
    holder["client"], _ = _user_client([], rpc=APIError({"code": code, "message": "violates constraint"}))
    assert client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY).status_code == 422


def test_patch_refused_by_rls_is_403(api):
    client, holder = api
    holder["client"], _ = _user_client([], visible_rows=[{"id": DEP_ID}])
    res = client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY)
    assert res.status_code == 403
    assert "admin" in res.json()["detail"]


def test_patch_unseen_deployment_is_404(api):
    client, holder = api
    holder["client"], _ = _user_client([], visible_rows=[])
    assert client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY).status_code == 404


def test_patch_bad_id_is_404(api):
    client, holder = api
    holder["client"], table = _user_client([])
    assert client.patch("/api/deployments/not-a-uuid/location", json=BODY).status_code == 404
    table.update.assert_not_called()
    holder["client"].rpc.assert_not_called()


def test_patch_check_violation_is_422(api):
    client, holder = api
    holder["client"], table = _user_client([])
    table.update.return_value.execute.side_effect = APIError({"code": "23514", "message": "violates check"})
    assert client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY).status_code == 422


@pytest.mark.parametrize(
    "change",
    [
        {"location_name": "   "},
        {"latitude": 91},
        {"longitude": -181},
        {"accuracy": -1},
        {"latitude": None},
    ],
)
def test_patch_rejects_invalid_input(api, change):
    client, holder = api
    holder["client"], table = _user_client([])
    res = client.patch(f"/api/deployments/{DEP_ID}/location", json={**BODY, **change})
    assert res.status_code == 422
    table.update.assert_not_called()


def test_patch_refuses_the_demo_user(api):
    from app.dependencies import get_current_user
    from app.main import app

    client, holder = api
    holder["client"], table = _user_client([])
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="demo", app_metadata={"is_demo": True})
    assert client.patch(f"/api/deployments/{DEP_ID}/location", json=BODY).status_code == 403
    table.update.assert_not_called()


# ── filling missing time zones (#309) ────────────────────────────────────────

OTHER_ID = "e10f7c43-1111-4222-8333-944455557777"


def _fill_clients(visible_rows):
    """A user client whose SELECT answers ``visible_rows``, and a service client to write with."""
    user = MagicMock()
    chain = MagicMock()
    for name in ("select", "in_", "is_", "eq"):
        getattr(chain, name).return_value = chain
    chain.not_ = chain
    chain.execute.return_value = _Result(list(visible_rows))
    user.table.return_value = chain
    service = MagicMock()
    write = MagicMock()
    write.eq.return_value = write
    write.is_.return_value = write
    service.table.return_value.update.return_value = write
    return user, chain, service, write


def test_fill_writes_the_zone_of_each_visible_deployment(monkeypatch):
    monkeypatch.setattr("app.domain.deployment_location.resolve_timezone", lambda lat, lon: "Pacific/Auckland")
    from app.domain.deployment_location import fill_missing_timezones

    user, chain, service, write = _fill_clients([{"id": DEP_ID, "latitude": -41.2, "longitude": 174.7}])
    assert fill_missing_timezones(user, service, [DEP_ID, OTHER_ID]) == {DEP_ID: "Pacific/Auckland"}
    # The read is the caller's, limited to the ids, empty zones and rows with coordinates.
    chain.in_.assert_called_once_with("id", [DEP_ID, OTHER_ID])
    chain.is_.assert_any_call("timezone", "null")
    chain.is_.assert_any_call("latitude", "null")
    # The write only fills an empty zone, on the row the read returned.
    service.table.return_value.update.assert_called_once_with({"timezone": "Pacific/Auckland"})
    write.eq.assert_called_once_with("id", DEP_ID)
    write.is_.assert_called_once_with("timezone", "null")


def test_fill_skips_coordinates_without_a_zone(monkeypatch):
    monkeypatch.setattr("app.domain.deployment_location.resolve_timezone", lambda lat, lon: None)
    from app.domain.deployment_location import fill_missing_timezones

    user, _, service, _ = _fill_clients([{"id": DEP_ID, "latitude": 0.0, "longitude": -160.0}])
    assert fill_missing_timezones(user, service, [DEP_ID]) == {}
    service.table.assert_not_called()


def test_fill_with_no_ids_reads_nothing():
    from app.domain.deployment_location import fill_missing_timezones

    user, _, service, _ = _fill_clients([])
    assert fill_missing_timezones(user, service, []) == {}
    user.table.assert_not_called()


def test_post_fill_timezones_returns_the_filled_zones(api, monkeypatch):
    client, holder = api
    user, _, service, _ = _fill_clients([{"id": DEP_ID, "latitude": -41.2, "longitude": 174.7}])
    holder["client"] = user
    monkeypatch.setattr("app.routers.deployments.create_service_client", lambda: service)
    res = client.post("/api/deployments/fill-timezones", json={"deployment_ids": [DEP_ID, DEP_ID]})
    assert res.status_code == 200
    assert res.json()["data"] == {DEP_ID: "Pacific/Auckland"}


@pytest.mark.parametrize("ids", [["not-a-uuid"], [DEP_ID] * 501])
def test_post_fill_timezones_rejects_bad_input(api, ids):
    client, holder = api
    holder["client"] = MagicMock()
    assert client.post("/api/deployments/fill-timezones", json={"deployment_ids": ids}).status_code == 422
