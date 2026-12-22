# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""FastAPI dependency injection — auth, Supabase clients, rate limiting.

All request-scoped dependencies live here so routers stay thin.
"""

import asyncio
import base64
import hashlib
import json
import time
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request

from app.services import supabase_client
from app.services.cache import cached

# How long a token Supabase Auth accepted is taken as valid without asking again. Each
# ``auth.get_user`` call is a request to Supabase Auth, logged twice (API gateway and Auth) against
# the organisation's log ingestion quota, and the upload dock asks every few seconds: on 19 Dec
# 2026 these checks were a third of dev's log lines. The cost is that a session signed out or
# revoked elsewhere keeps working here for up to this long, as role changes already do
# (``get_manager_roles``). Never past the token's own expiry.
TOKEN_CHECK_TTL_SECONDS = 300


class _InvalidToken(Exception):
    """Supabase Auth did not return a user for the token."""


def _token_expiry(token: str) -> Optional[float]:
    """The ``exp`` claim of a JWT, read without checking the signature, or None.

    Used only to keep a cached answer from outliving the token; Supabase Auth has already
    checked the token itself.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if exp is not None else None
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


async def _user_for_token(token: str):
    """The Supabase user a bearer token belongs to, checked with Supabase Auth.

    The answer is cached per token (by its SHA-256, never the token itself) for
    ``TOKEN_CHECK_TTL_SECONDS`` or until the token expires, whichever is sooner. Only accepted
    tokens are cached. Raises on a token Supabase Auth refuses.
    """
    exp = _token_expiry(token)
    ttl = TOKEN_CHECK_TTL_SECONDS if exp is None else min(TOKEN_CHECK_TTL_SECONDS, int(exp - time.time()))
    if ttl <= 0:
        raise _InvalidToken("token expired")

    async def _fetch():
        client = supabase_client.create_anon_client()
        # Runs the synchronous Supabase HTTP call in a thread so it does not block the event loop.
        user_response = await asyncio.to_thread(client.auth.get_user, token)
        if not user_response or not user_response.user:
            raise _InvalidToken("no user for token")
        return user_response.user

    key = "auth_user:" + hashlib.sha256(token.encode()).hexdigest()
    return await cached(key=key, ttl=ttl, fetch_fn=_fetch)


def _note_verified_user(request: Optional[Request], user) -> None:
    """Record the verified caller on the request, so the rate limiter counts per account."""
    if request is not None and getattr(user, "id", None):
        request.state.verified_user_id = str(user.id)


async def get_current_user(request: Request, authorization: str = Header(...)):
    """Validate Supabase JWT from the Authorization header.

    Checks the token with Supabase Auth, cached per token for a few minutes
    (``_user_for_token``). Returns the authenticated user object, or raises 401. The verified
    user's id goes on ``request.state`` for the rate limiter (``middleware/rate_limit.py``).
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid auth header")

    token = authorization.replace("Bearer ", "")
    try:
        user = await _user_for_token(token)
    except Exception as exc:
        # Supabase raises AuthApiError for an invalid/expired token or a session
        # that no longer exists (e.g. after a DB reset). That's a 401, not a 500:
        # let the client know to re-authenticate instead of surfacing a server error.
        raise HTTPException(status_code=401, detail="Invalid or expired token") from exc

    _note_verified_user(request, user)
    return user


def is_email_confirmed(user) -> bool:
    """True when the Supabase user has a confirmed email.

    The gotrue user object exposes ``email_confirmed_at`` (and legacy
    ``confirmed_at``); either being set means the address is verified.
    """
    return bool(getattr(user, "email_confirmed_at", None) or getattr(user, "confirmed_at", None))


async def get_verified_user(user=Depends(get_current_user)):
    """Authenticated user **with a confirmed email**.

    Gates write / resource-consuming actions (uploads, AI inference, embedding,
    model conversion) so an unverified throwaway account can't abuse them. This
    is defence-in-depth alongside Supabase's "Confirm email" auth setting.
    """
    if not is_email_confirmed(user):
        raise HTTPException(
            status_code=403,
            detail="Please confirm your email address before uploading images or running analysis.",
        )
    if is_demo_user(user):
        raise HTTPException(
            status_code=403,
            detail="This action is disabled in the demo. Exit the demo and create an account to work with your own data.",
        )
    return user


def is_demo_user(user) -> bool:
    """True when the user is the shared read-only demo account.

    The demo account is flagged with ``app_metadata.is_demo = true`` (set when it
    is seeded / by seed_demo.py). gotrue exposes app_metadata as a dict.
    """
    meta = getattr(user, "app_metadata", None)
    if isinstance(meta, dict):
        return bool(meta.get("is_demo"))
    return bool(getattr(meta, "is_demo", False))


async def require_not_demo(user=Depends(get_current_user)):
    """Block mutating actions for the shared demo account.

    The demo is read-only at the database (the ``project_viewer`` role), but
    service-role backend endpoints (CamtrapDP import, pipeline runs, effort,
    iNaturalist sync, …) bypass RLS — so enforce the read-only contract at the
    API layer too. Returns the user so endpoints can also use it as a param.
    """
    if is_demo_user(user):
        raise HTTPException(
            status_code=403,
            detail="This action is disabled in the demo. Exit the demo and create an account to work with your own data.",
        )
    return user


async def get_optional_user(
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """Like get_current_user but returns None for unauthenticated requests."""
    if not authorization or not authorization.startswith("Bearer "):
        return None

    token = authorization.replace("Bearer ", "")
    try:
        user = await _user_for_token(token)
    except Exception:
        return None

    _note_verified_user(request, user)
    return user


async def get_user_client(authorization: str = Header(...)):
    """Supabase client authenticated as the requesting user (RLS applies)."""
    token = authorization.replace("Bearer ", "")
    client = supabase_client.create_anon_client()
    client.auth.set_session(access_token=token, refresh_token="")
    client.postgrest.auth(token)
    return client


async def get_privileged_client():
    """Service-role Supabase client for admin operations. Use sparingly."""
    return supabase_client.create_service_client()


async def get_manager_roles(user=Depends(get_current_user)):
    """Return all roles where the user is an organisation_manager.

    The result is cached per user for 5 minutes, as get_current_user() caches the
    token check (``_user_for_token``).  A 5-minute window is acceptable; role changes take
    effect at most 5 minutes later, which is standard RBAC cache practice.
    """

    async def _fetch() -> list:
        client = supabase_client.create_service_client()
        query = (
            client.table("user_roles")
            .select("scope_id, role")
            .eq("user_id", user.id)
            .eq("scope_type", "organisation")
            .eq("role", "organisation_manager")
            .eq("is_active", True)
            .is_("deleted_at", "null")
        )
        roles = await asyncio.to_thread(query.execute)
        return roles.data or []

    return await cached(
        key=f"manager_roles:{user.id}",
        ttl=300,  # 5 minutes
        fetch_fn=_fetch,
    )
