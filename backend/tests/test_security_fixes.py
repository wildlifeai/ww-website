# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for security remediations: job-status authorization + media SSRF guard."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.domain.media_resolver import _is_safe_public_url
from app.routers.jobs import _authorize_job

# ── Job status: owner-scoped polling (was unauthenticated IDOR) ───────────────


def test_authorize_job_owner_ok():
    _authorize_job(SimpleNamespace(user_id="u1"), SimpleNamespace(id="u1"))  # no raise


def test_authorize_job_other_user_hidden_as_404():
    with pytest.raises(HTTPException) as exc:
        _authorize_job(SimpleNamespace(user_id="u1"), SimpleNamespace(id="u2"))
    assert exc.value.status_code == 404  # 404, not 403 — don't confirm the id exists


def test_authorize_job_ownerless_allowed():
    # Legacy and system jobs carry no owner, so any signed-in user may read them.
    _authorize_job(SimpleNamespace(user_id=None, organisation_id=None), SimpleNamespace(id="anyone"))  # no raise


def test_authorize_job_api_key_job_hidden_as_404():
    # An organisation API key's export: its link is read with that organisation's keys only (#327).
    with pytest.raises(HTTPException) as exc:
        _authorize_job(SimpleNamespace(user_id=None, organisation_id="org-1"), SimpleNamespace(id="anyone"))
    assert exc.value.status_code == 404


# ── Media resolver SSRF guard ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x.jpg",  # loopback
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata (link-local)
        "http://10.0.0.5/x.jpg",  # private
        "http://192.168.1.1/x.jpg",  # private
        "http://0.0.0.0/x.jpg",  # unspecified
        "ftp://example.com/x.jpg",  # non-http scheme
        "file:///etc/passwd",  # file scheme
        "not-a-url",  # unparseable / no host
    ],
)
async def test_ssrf_guard_blocks_unsafe(url):
    assert await _is_safe_public_url(url) is False


async def test_ssrf_guard_allows_public_ip():
    # Literal public IP — no network DNS needed, deterministic.
    assert await _is_safe_public_url("https://8.8.8.8/image.jpg") is True


async def test_ssrf_guard_refuses_a_port_out_of_range():
    # urlsplit raises on .port here; the guard answers False rather than raising.
    assert await _is_safe_public_url("http://8.8.8.8:99999/image.jpg") is False


# ── Our own Supabase Storage on a private address (issue 434) ─────────────────

LOCAL_SUPABASE = "http://127.0.0.1:54321"
CROP = f"{LOCAL_SUPABASE}/storage/v1/object/public/media-renditions/crops/d1/m1/o1.jpg"


@pytest.fixture
def local_supabase(monkeypatch):
    """SUPABASE_URL as on a local stack: loopback, which the public-address guard refuses."""
    from app.config import settings

    monkeypatch.setattr(settings, "SUPABASE_URL", LOCAL_SUPABASE)


@pytest.fixture
def fetched(monkeypatch):
    """Every URL the resolver requests, each answered with a small JPEG, no network."""
    import httpx

    from app.domain import media_resolver

    urls: list[str] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})

    monkeypatch.setattr(media_resolver.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return urls


@pytest.mark.parametrize(
    "url",
    [
        CROP,
        f"{LOCAL_SUPABASE}/storage/v1/object/public/media-renditions/thumbs/m1.jpg",
        f"{LOCAL_SUPABASE}/storage/v1/object/sign/media-renditions/crops/d1/m1/o1.jpg?token=abc",
        f"{LOCAL_SUPABASE}/storage/v1/object/public/media-renditions/crops/d1/m1/o1%20copy.jpg",
    ],
)
async def test_own_storage_object_is_fetched(local_supabase, fetched, url):
    from app.domain.media_resolver import _is_own_storage_url, resolve_media

    assert await _is_safe_public_url(url) is False  # what blocked it before
    assert _is_own_storage_url(url) is True
    assert await resolve_media(url) == (b"\xff\xd8jpeg", "image/jpeg")
    assert len(fetched) == 1


@pytest.mark.parametrize(
    "url",
    [
        # The rest of that host's API
        f"{LOCAL_SUPABASE}/rest/v1/media?select=*",
        f"{LOCAL_SUPABASE}/auth/v1/admin/users",
        f"{LOCAL_SUPABASE}/storage/v1/bucket",
        f"{LOCAL_SUPABASE}/storage/v1/objects/x.jpg",
        f"{LOCAL_SUPABASE}/storage/v1/object",
        f"{LOCAL_SUPABASE}/",
        # Another port, another scheme
        "http://127.0.0.1:54322/storage/v1/object/public/media-renditions/x.jpg",
        "http://127.0.0.1/storage/v1/object/public/media-renditions/x.jpg",
        "https://127.0.0.1:54321/storage/v1/object/public/media-renditions/x.jpg",
        "ftp://127.0.0.1:54321/storage/v1/object/public/media-renditions/x.jpg",
        # Another private host, or the same machine by another name
        "http://10.0.0.5:54321/storage/v1/object/public/media-renditions/x.jpg",
        "http://192.168.1.20:54321/storage/v1/object/public/media-renditions/x.jpg",
        "http://localhost:54321/storage/v1/object/public/media-renditions/x.jpg",
        # Cloud metadata
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.169.254:54321/storage/v1/object/public/x.jpg",
        # Path tricks out of /storage/v1/object/
        f"{LOCAL_SUPABASE}/storage/v1/object/../../rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/public/../../../rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/./../../auth/v1/admin/users",
        f"{LOCAL_SUPABASE}/storage/v1/object/%2e%2e/%2E%2E/rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/.%2e/.%2e/rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/%252e%252e/%252e%252e/rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/..%2f..%2frest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/..%5c..%5crest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/..\\..\\rest/v1/media",
        f"{LOCAL_SUPABASE}/storage/v1/object/..;/..;/rest/v1/media",
        # User info, or a parser confused about which host it names
        "http://user:pass@127.0.0.1:54321/storage/v1/object/public/media-renditions/x.jpg",
        "http://127.0.0.1:54321@169.254.169.254/storage/v1/object/public/x.jpg",
        "http://169.254.169.254\\@127.0.0.1:54321/storage/v1/object/public/x.jpg",
        "http://169.254.169.254#@127.0.0.1:54321/storage/v1/object/public/x.jpg",
        # Unparseable
        "http://127.0.0.1:99999/storage/v1/object/public/x.jpg",
        "http://[::1/storage/v1/object/public/x.jpg",
    ],
)
async def test_own_storage_exception_covers_nothing_else(local_supabase, fetched, url):
    from structlog.testing import capture_logs

    from app.domain.media_resolver import _is_own_storage_url, resolve_media

    assert _is_own_storage_url(url) is False
    with capture_logs() as logs:
        assert await resolve_media(url) is None
    assert fetched == []
    if url.startswith("http"):
        assert any(e["event"] == "media_resolve_url_blocked" for e in logs)


async def test_own_storage_needs_supabase_url(monkeypatch, fetched):
    from app.config import settings
    from app.domain.media_resolver import _is_own_storage_url, resolve_media

    monkeypatch.setattr(settings, "SUPABASE_URL", "")
    assert _is_own_storage_url(CROP) is False
    assert await resolve_media(CROP) is None
    assert fetched == []


def test_own_storage_on_hosted_supabase_fills_in_the_default_port(monkeypatch):
    from app.config import settings
    from app.domain.media_resolver import _is_own_storage_url

    monkeypatch.setattr(settings, "SUPABASE_URL", "https://abc.supabase.co/")
    assert _is_own_storage_url("https://abc.supabase.co:443/storage/v1/object/public/media-renditions/x.jpg") is True
    assert _is_own_storage_url("https://ABC.supabase.co/storage/v1/object/public/media-renditions/x.jpg") is True
    assert _is_own_storage_url("https://abc.supabase.co.evil.example/storage/v1/object/public/x.jpg") is False
    assert _is_own_storage_url("https://evil.example/storage/v1/object/public/x.jpg") is False


# ── Object-level authorization decision (pure) ────────────────────────────────


def test_authz_system_admin_sees_everything():
    from app.authz import _has_access

    roles = [{"scope_type": "system", "scope_id": None, "role": "ww_admin"}]
    assert _has_access(roles, "org-x", "proj-x") is True


def test_authz_org_member_access_own_org_only():
    from app.authz import _has_access

    roles = [{"scope_type": "organisation", "scope_id": "org-1", "role": "organisation_member"}]
    assert _has_access(roles, "org-1", "proj-9") is True  # resource in their org
    assert _has_access(roles, "org-2", "proj-9") is False  # another org


def test_authz_project_role_scoped_to_project():
    from app.authz import _has_access

    roles = [{"scope_type": "project", "scope_id": "proj-1", "role": "project_member"}]
    assert _has_access(roles, "org-1", "proj-1") is True
    assert _has_access(roles, "org-1", "proj-2") is False


def test_authz_no_roles_denied():
    from app.authz import _has_access

    assert _has_access([], "org-1", "proj-1") is False


def test_authz_expired_role_ignored():
    from app.authz import _has_access

    roles = [{"scope_type": "organisation", "scope_id": "org-1", "expires_at": "2000-01-01T00:00:00+00:00"}]
    assert _has_access(roles, "org-1", None) is False
