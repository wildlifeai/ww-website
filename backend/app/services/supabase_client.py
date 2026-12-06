# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Supabase client factories.

Three flavours:
- anon: public key, RLS enforced (default for user-facing reads)
- user: anon client with user JWT session set (RLS scoped to user)
- service: service-role key, bypasses RLS (admin ops only)
"""

import contextlib
from contextvars import ContextVar
from typing import Iterator, Optional

import httpx
from postgrest.exceptions import APIError
from supabase import Client, ClientOptions, create_client

from app.config import settings

# Process-wide cached service client. The service-role client is stateless across
# callers (no per-user session is ever set on it — unlike the anon/user client in
# get_user_client), so one shared instance is reused instead of rebuilding an httpx
# session at every one of its ~80 call sites.
_service_client: Optional[Client] = None
# While set (bounded_calls), the service client gives up a call after this many seconds, one
# cached client per value.
_call_timeout: ContextVar[Optional[float]] = ContextVar("supabase_call_timeout", default=None)
_bounded_clients: dict[float, Client] = {}


def create_anon_client() -> Client:
    """Create a Supabase client using the anonymous/public key.

    Not cached: the anon client is mutated per-request with the caller's JWT
    (see ``get_user_client``), so each caller needs its own instance.
    """
    url = settings.SUPABASE_URL
    if not url.endswith("/"):
        url += "/"
    return create_client(url, settings.SUPABASE_ANON_KEY)


def create_service_client() -> Client:
    """Return the process-wide Supabase service-role client (lazily built, cached).

    ⚠️ Bypasses RLS — use only for trusted backend operations. Safe to share because
    nothing sets a per-user session on it; for a deliberately fresh instance, reset
    the module-level ``_service_client`` to ``None`` first.
    """
    global _service_client
    url = settings.SUPABASE_URL
    if not url.endswith("/"):
        url += "/"
    timeout = _call_timeout.get()
    if timeout is not None:
        if timeout not in _bounded_clients:
            # An httpx.Timeout, as postgrest truncates a number to whole seconds.
            options = ClientOptions(postgrest_client_timeout=httpx.Timeout(timeout), postgrest_client_retry=False)
            _bounded_clients[timeout] = create_client(url, settings.SUPABASE_SERVICE_ROLE_KEY, options=options)
        return _bounded_clients[timeout]
    if _service_client is None:
        _service_client = create_client(url, settings.SUPABASE_SERVICE_ROLE_KEY)
    return _service_client


@contextlib.contextmanager
def bounded_calls(seconds: float) -> Iterator[None]:
    """Within the block, and the threads and tasks it starts, a service-client call gives up after
    ``seconds`` and PostgREST does not retry it: for a caller that asks again itself (#628)."""
    token = _call_timeout.set(seconds)
    try:
        yield
    finally:
        _call_timeout.reset(token)


def reset_service_client() -> None:
    """Drop the cached service clients so the next call builds a fresh one.

    The shared client keeps one HTTP/2 connection. When Supabase (or a proxy in
    between) closes it, every caller sees ``ConnectionTerminated`` until a new
    connection is made; callers that can safely retry reset the client first.
    """
    global _service_client
    _service_client = None
    _bounded_clients.clear()


def is_dropped_connection(exc: BaseException) -> bool:
    """A dropped or protocol-broken connection to Supabase, worth one retry on a fresh client.

    The server closes the shared client's connection when it sits idle, as it does while a Lambda
    environment is frozen between invocations, and the next request on it fails with
    ``Server disconnected`` (AWS dev, 2026-11-20). A request handler and a background job sharing
    it both see ``ConnectionTerminated`` at once; on the 2026-09-05 bench run that cost a whole
    upload batch its upload job while the response still read 200.
    """
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.ConnectError)):
        return True
    return "ConnectionTerminated" in repr(exc)


# PostgREST's own answers when it cannot reach the database or take a pooled connection.
_NO_DATABASE_CODES = frozenset({"PGRST000", "PGRST001", "PGRST002", "PGRST003"})
# Postgres too busy to answer, not a wrong question: a statement or lock timeout, a serialisation
# failure or deadlock, a shutdown or failover, and (by class) no connection or no resources to spare.
_BUSY_CODES = frozenset({"57014", "55P03", "40001", "40P01", "57P01", "57P02", "57P03"})
_BUSY_CLASSES = ("08", "53")


def did_not_answer(exc: BaseException) -> bool:
    """Supabase did not answer: a timeout or a dropped connection, a proxy's 5xx in front of
    PostgREST, PostgREST without its database, or Postgres too busy (:data:`_BUSY_CODES`). Worth
    asking again later, never a reason to fail the work (#628).

    PostgREST answers a statement timeout 500 under the code ``57014``, and a count's HEAD answer
    has no body, so postgrest takes that code from the ``Proxy-Status`` header, else the HTTP
    status (#670). Any other code is a question that fails the same way when asked again.
    """
    if isinstance(exc, httpx.TransportError) or is_dropped_connection(exc):
        return True
    if not isinstance(exc, APIError):
        return False
    code = str(exc.code or "")
    if len(code) == 5 and (code in _BUSY_CODES or code.startswith(_BUSY_CLASSES)):
        return True
    return code in _NO_DATABASE_CODES or (len(code) == 3 and code.startswith("5"))


def unanswered_cause(exc: BaseException) -> str:
    """What :func:`did_not_answer` saw, for a log line: PostgREST's or Postgres's code, else the error's type."""
    code = exc.code if isinstance(exc, APIError) else None
    return str(code) if code else type(exc).__name__
