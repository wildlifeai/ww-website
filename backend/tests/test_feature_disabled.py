# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""A switched-off feature answers one way (#559): its router stays mounted, and each route whose
flag is off answers HTTP 200 with ``FEATURE_DISABLED``, which the website's probes read
(``frontend/src/lib/featureFlags.ts``). Five routers used to be left out of the app with their flag
off, so their routes answered 404 and ``openapi.json`` lacked them, and iNaturalist raised a 404."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.authz import require_deployment_access, require_deployment_write, require_project_access
from app.config import settings
from app.dependencies import get_current_user, get_verified_user, require_not_demo

DEP = "d0000000-0000-4000-8000-000000000559"


@pytest.fixture
def api():
    """The real app, with the caller and the access checks passed: the flag is all that answers."""
    from app.main import app

    user = SimpleNamespace(id="u1", email="u@ww.ai", app_metadata={})
    for dependency in (get_current_user, get_verified_user):
        app.dependency_overrides[dependency] = lambda: user
    for dependency in (require_not_demo, require_deployment_access, require_deployment_write, require_project_access):
        app.dependency_overrides[dependency] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("flag", "method", "path", "body"),
    [
        ("FF_PIPELINE_ENABLED", "post", "/api/pipeline/run", {"json": {"deployment_id": DEP}}),
        ("FF_PIPELINE_ENABLED", "post", "/api/pipeline/events/cluster", {"json": {"deployment_id": DEP}}),
        ("FF_PIPELINE_ENABLED", "post", f"/api/pipeline/effort/{DEP}", {}),
        ("FF_PIPELINE_ENABLED", "get", f"/api/pipeline/effort/{DEP}", {}),
        ("FF_CAMTRAPDP_IMPORT_ENABLED", "post", "/api/camtrapdp/import", {"data": {"annotation_mode": "final"}}),
        ("FF_ACTIVE_LEARNING_ENABLED", "get", "/api/qa/report/project/p1", {}),
        ("FF_INTELLIGENCE_ENABLED", "get", "/api/intelligence/alerts/p1", {}),
        ("FF_WILDLIFE_BRAIN_ENABLED", "get", f"/api/brain/embedding-runs/{DEP}", {}),
        ("FF_INAT_ENABLED", "get", "/api/inat/status", {}),
        ("FF_INAT_ENABLED", "get", "/api/inat/callback?code=c&state=s", {}),
        ("FF_INAT_ENABLED", "post", "/api/inat/publish", {"json": {"media_ids": ["m1"]}}),
        ("FF_INAT_ENABLED", "get", "/api/inat/taxa/search?q=kiwi", {}),
    ],
)
def test_a_route_whose_flag_is_off_answers_feature_disabled(api, monkeypatch, flag, method, path, body):
    monkeypatch.setattr(settings, flag, False)
    resp = api.request(method, path, **body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["error"]["code"] == "FEATURE_DISABLED" and flag in resp.json()["error"]["message"]


def test_the_schema_lists_the_routes_of_a_switched_off_feature():
    """The pipeline, active-learning and intelligence flags are off by default, as when
    ``scripts/export_openapi.py`` runs."""
    from app.main import app

    paths = app.openapi()["paths"]
    for path in ("/api/pipeline/run", "/api/camtrapdp/import", "/api/qa/report/project/{project_id}", "/api/intelligence/alerts/{project_id}"):
        assert path in paths
