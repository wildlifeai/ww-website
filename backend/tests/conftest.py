# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared test fixtures: mock Supabase, test client."""

# Set env vars before importing app
import os
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co/")
os.environ.setdefault("SUPABASE_ANON_KEY", "test-anon-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")
# Importing app.main configures structlog at LOG_LEVEL, which drops quieter events before
# capture_logs sees them; the tests that assert a debug event need them kept.
os.environ["LOG_LEVEL"] = "debug"


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Each test starts with empty rate-limit windows: the limiter's storage is one in-memory
    store for the process, so a file with many calls by one account would otherwise run into
    a route's limit and read as a failure of something else."""
    from app.middleware.rate_limit import limiter

    limiter.reset()
    yield


@pytest.fixture
def client():
    """FastAPI test client."""
    from app.main import app

    return TestClient(app)


@pytest.fixture
def mock_supabase_client():
    """Create a mock Supabase service client."""
    mock_client = MagicMock()

    # Mock table().select().eq()...execute() chain
    def make_table_mock(return_data=None):
        table = MagicMock()
        result = MagicMock()
        result.data = return_data or []
        table.select.return_value = table
        table.insert.return_value = table
        table.update.return_value = table
        table.eq.return_value = table
        table.is_.return_value = table
        table.in_.return_value = table
        table.limit.return_value = table
        table.execute.return_value = result
        return table

    mock_client.table = MagicMock(side_effect=lambda name: make_table_mock())
    mock_client.rpc = MagicMock()
    mock_client.storage = MagicMock()

    return mock_client


@pytest.fixture
def mock_user():
    """Create a mock authenticated user."""
    user = MagicMock()
    user.id = "test-user-id-000"
    user.email = "test@wildlife.ai"
    return user


@pytest.fixture(autouse=True)
def _clear_memory_cache():
    """Clear the in-memory TTL cache between tests.

    Without this, cached manager_roles from one test class leak into the
    next (e.g. an empty list from a non-manager test poisons subsequent
    tests that expect a manager role).
    """
    from app.services.cache import _memory_cache

    _memory_cache.clear()
    yield
    _memory_cache.clear()


@pytest.fixture(autouse=True)
def _no_original_folder_cache(monkeypatch):
    """Each test reads a deployment's projects afresh: ``media_resolver`` keeps them a minute."""
    from app.domain import media_resolver

    monkeypatch.setattr(media_resolver, "_folders_cache", {})


@pytest.fixture
def s3_folders(monkeypatch):
    """``S3_BUCKET`` is ww-test-media, and the dict returned maps a deployment id to the projects
    whose ``originals/<project>/<deployment>/`` folder holds its originals."""
    from app.config import settings
    from app.domain import media_resolver

    projects: dict[str, set[str]] = {}
    monkeypatch.setattr(settings, "S3_BUCKET", "ww-test-media")
    monkeypatch.setattr(media_resolver, "_read_projects", lambda ids: {d: frozenset(projects.get(d, ())) for d in ids})
    return projects


@pytest.fixture(autouse=True)
def _no_cross_process_locks(monkeypatch):
    """Keep ``services.locks`` in-process: no Supabase runs in tests.

    Without this every ``run_pipeline`` would first time out connecting to the test Supabase
    URL. Tests of the database lease patch ``_lease_client`` themselves.
    """
    from app.services import locks

    monkeypatch.setattr(locks, "_lease_client", lambda: None)
