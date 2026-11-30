# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""FastAPI application — entry point.

Wires together: CORS, lifespan (Redis connect/disconnect), middleware, and routers.
"""

import asyncio
import re
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.config import settings
from app.logging_setup import configure_logging
from app.middleware.logging import LoggingMiddleware
from app.middleware.rate_limit import limiter
from app.middleware.request_id import RequestIDMiddleware
from app.routers import (
    admin,
    auth,
    brain,
    camtrapdp,
    deployments,
    exif,
    exports,
    inaturalist,
    intelligence,
    jobs,
    label_checks,
    manifest,
    media,
    models,
    pipeline,
    projects,
    public_api,
    qa,
    reports,
    uploads,
    worker,
)

logger = structlog.get_logger()

# The API needs its database; the settings default empty only for the GPU image.
settings.require_supabase()
configure_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan — startup and shutdown hooks."""
    logger.info("app_startup", log_level=settings.LOG_LEVEL)

    # Optional Sentry init
    if settings.SENTRY_DSN:
        try:
            import sentry_sdk
            from sentry_sdk.integrations.fastapi import FastApiIntegration

            sentry_sdk.init(
                dsn=settings.SENTRY_DSN,
                integrations=[FastApiIntegration()],
                traces_sample_rate=0.1,
            )
            logger.info("sentry_initialized")
        except ImportError:
            logger.warning("sentry_sdk_not_installed")

    # iNaturalist switched on with settings it cannot work with: say so once at startup.
    if settings.FF_INAT_ENABLED:
        from app.services.inat_oauth import inat_settings_problems

        for problem in inat_settings_problems():
            logger.error("inat_settings_problem", problem=problem)

    # Stale-job reaper: age-based, so it only fails jobs with no progress for an hour, and it
    # deletes finished jobs FINISHED_JOB_RETENTION_DAYS after their last update. (The old
    # recover_stuck_jobs failed EVERY 'processing' job at startup, wrong now that AI jobs
    # legitimately run on the separate worker process across API restarts.)
    from app.jobs.label_checks import maybe_queue_nightly
    from app.jobs.store import reap_stale_jobs

    async def _reaper_loop():
        while True:
            try:
                await reap_stale_jobs(max_age_minutes=60)
                await maybe_queue_nightly()
            except Exception as e:  # never let the loop die
                logger.warning("reaper_iteration_failed", error=str(e))
            await asyncio.sleep(15 * 60)

    # On Lambda the environment is frozen between requests, so the scheduled tick
    # (lambda_events) runs the reaper instead of this loop.
    reaper_task = asyncio.create_task(_reaper_loop()) if not settings.WW_LAMBDA_ROLE else None

    yield

    # Shutdown
    if reaper_task is not None:
        reaper_task.cancel()
    logger.info("app_shutdown")


app = FastAPI(
    title="Wildlife Watcher API",
    description="V2 backend — async job system, model conversion",
    version="2.0.0",
    lifespan=lifespan,
)

# ── Middleware (order matters: outermost first) ──────────────────────
app.add_middleware(RequestIDMiddleware)
app.add_middleware(LoggingMiddleware)
# Allow every Cloudflare Pages URL for this project (production alias, the `dev`
# branch alias, and per-PR previews) without listing each one:
#   ww-website.pages.dev, dev.ww-website.pages.dev, <hash>.ww-website.pages.dev
# Anchored (^…$) so the whole origin must match — without the trailing anchor an
# attacker could use https://ww-website.pages.dev.evil.com. (Starlette matches
# with re.fullmatch which already anchors, but the anchors make this safe even if
# the pattern is ever reused with re.match/re.search.)
_PAGES_DEV_RE = re.compile(r"^https://([a-z0-9-]+\.)?ww-website\.pages\.dev$")


def _origin_allowed(origin: str | None) -> bool:
    return bool(origin) and (origin in settings.cors_origins or bool(_PAGES_DEV_RE.fullmatch(origin)))


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=_PAGES_DEV_RE.pattern,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# On Lambda, finish every detached job-status sync before the response returns: a
# frozen environment would otherwise drop it (the ARQ adapter's finally does the same).
if settings.WW_LAMBDA_ROLE:

    @app.middleware("http")
    async def flush_job_syncs(request, call_next):
        from app.jobs.store import flush_pending_syncs

        response = await call_next(request)
        await flush_pending_syncs()
        return response


# Rate limiting
app.state.limiter = limiter
# slowapi's handler narrows the exception type, which Starlette's handler signature cannot express.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # pyright: ignore[reportArgumentType]


# ── Unhandled-exception handler (CORS-safe) ──────────────────────────
# An uncaught exception is turned into a 500 by Starlette's ServerErrorMiddleware,
# which sits OUTSIDE the CORS middleware — so by default a 500 response carries no
# Access-Control-Allow-Origin header, and the browser reports a misleading "blocked
# by CORS policy" error that hides the real server error. Reflect the CORS headers
# here so 500s surface as actual errors to the frontend.
@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    from fastapi.responses import JSONResponse

    logger.error("unhandled_exception", path=str(request.url.path), error=str(exc))
    headers: dict[str, str] = {}
    origin = request.headers.get("origin")
    if _origin_allowed(origin):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "INTERNAL_ERROR", "message": "Internal server error", "retryable": False}},
        headers=headers,
    )


# ── Routers ──────────────────────────────────────────────────────────
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(jobs.router)
app.include_router(deployments.router)
app.include_router(projects.router)
app.include_router(exif.router)
app.include_router(manifest.router)
app.include_router(exports.router)
app.include_router(reports.router)
app.include_router(models.router)
app.include_router(media.router)
app.include_router(public_api.router)
app.include_router(inaturalist.router)
app.include_router(uploads.router)
# Answers FEATURE_DISABLED while FF_LABEL_CHECKS_ENABLED is off, which the website's probe reads.
app.include_router(label_checks.router)
# The REANNZ batch's lease endpoints: 404 until WORKER_TOKEN_SHA256 is set, not in the OpenAPI document.
app.include_router(worker.router)
# Lambda Web Adapter hands non-HTTP events (job invokes, the scheduled tick) to POST /events.
if settings.WW_LAMBDA_ROLE:
    from app import lambda_events

    app.include_router(lambda_events.router)
if settings.FF_CAMTRAPDP_IMPORT_ENABLED:
    app.include_router(camtrapdp.router)
if settings.FF_PIPELINE_ENABLED:
    app.include_router(pipeline.router)
if settings.FF_WILDLIFE_BRAIN_ENABLED:
    app.include_router(brain.router)
if settings.FF_ACTIVE_LEARNING_ENABLED:
    app.include_router(qa.router)
if settings.FF_INTELLIGENCE_ENABLED:
    app.include_router(intelligence.router)


# ── Health check ─────────────────────────────────────────────────────
@app.get("/health", tags=["system"])
async def health_check():
    """Simple health probe for Docker/Render health checks."""
    return {"status": "ok"}
