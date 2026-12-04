# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""A refused call says when to call again, in the envelope the frontend reads (#647)."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded
from starlette.requests import Request

from app.main import app as real_app
from app.middleware.rate_limit import limiter, rate_limit_exceeded


def _app() -> FastAPI:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded)  # pyright: ignore[reportArgumentType]

    @app.get("/limited")
    @limiter.limit("2/minute")
    async def limited(request: Request):
        return {"ok": True}

    return app


def test_a_refused_call_says_when_to_call_again():
    limiter.reset()
    client = TestClient(_app())

    assert [client.get("/limited").status_code for _ in range(2)] == [200, 200]
    refused = client.get("/limited")

    assert refused.status_code == 429
    error = refused.json()["error"]
    assert (error["code"], error["retryable"]) == ("RATE_LIMITED", True)
    assert 1 <= error["retry_after"] <= 60
    assert refused.headers["Retry-After"] == str(error["retry_after"])
    assert error["message"] == f"Too many requests (2 per 1 minute). Try again in {error['retry_after']} s."
    limiter.reset()


def test_the_app_answers_every_refused_call_this_way():
    assert real_app.exception_handlers[RateLimitExceeded] is rate_limit_exceeded
