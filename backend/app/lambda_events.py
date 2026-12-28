# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Non-HTTP Lambda events, which the Lambda Web Adapter POSTs to ``/events``.

Mounted only on Lambda (``WW_LAMBDA_ROLE`` set). Two kinds:

- a job, ``{"ww-job": "<definition>", "args": [...], "kwargs": {...}}`` or with
  ``payload_key`` for a payload spilled to the object store (``services/lambda_invoke.py``).
  Run to completion here, on the ``cpu`` function only, under the invocation's deadline
  (``services/deadline.py``), which the adapter passes in the ``x-amzn-lambda-context``
  header as ``deadline``, milliseconds since the epoch;
- the scheduled tick, ``{"ww-tick": true}`` from EventBridge Scheduler: the stale-job reaper,
  the nightly label checks (``jobs/label_checks.py``, once a day), the camera alert emails
  (``domain/camera_alert_emails.py``, once a provider is configured), a ``batch_queue`` log event
  and one Embedded Metric Format line (queued jobs, oldest age) that CloudWatch turns into the
  metric of the "oldest queued" alarm. That line is printed, not logged, so it stays a bare JSON
  object on its own line. Any role accepts it.

Only the adapter's pass-through reaches the route (#790). The API function's HTTP API sends it
every request, ``POST /events`` included, so the route asks where the request came from: the
adapter sets ``x-amzn-request-context`` on everything it forwards, replacing a caller's own, to
the gateway's request context for an HTTP request and to JSON ``null`` for a non-HTTP event
(``RequestContext::PassThrough`` in lambda_http 0.14, which adapter 0.9.1 builds on). Anything
but ``null`` answers 404, as a route that is not there. When the adapter in ``backend/Dockerfile``
is bumped, check that it still says ``null``: the tick and every job on ``cpu`` arrive this way.

A failed job answers 500, which makes the invoke count as failed, so the template's
on-failure destination (the dead-letter queue) keeps the event.
"""

from __future__ import annotations

import json
import os
import time
from typing import Optional

import structlog
from fastapi import APIRouter, HTTPException, Request

from app.config import settings

logger = structlog.get_logger()

router = APIRouter(include_in_schema=False)


def invocation_deadline(lambda_context: Optional[str]) -> Optional[float]:
    """The invocation's deadline in seconds since the epoch, from the adapter's ``x-amzn-lambda-context``
    header; None without one."""
    try:
        deadline_ms = json.loads(lambda_context or "{}").get("deadline")
        return float(deadline_ms) / 1000 if deadline_ms else None
    except (ValueError, TypeError, AttributeError):
        logger.warning("lambda_context_unreadable")
        return None


def from_pass_through(request_context: Optional[str]) -> bool:
    """Whether the adapter marked the request as a non-HTTP event: its ``x-amzn-request-context``
    header is JSON ``null``. A request that came through the HTTP API carries the gateway's
    context there, and one that did not come through the adapter carries no such header."""
    return request_context is not None and request_context.strip() == "null"


async def run_job_event(event: dict, deadline_at: Optional[float] = None) -> None:
    """Run the job an event names, in this process, under ``deadline_at`` (seconds since the epoch)."""
    from app.jobs import definitions
    from app.services import deadline
    from app.services.lambda_invoke import EVENT_MARKER

    name = str(event[EVENT_MARKER])
    func = getattr(definitions, name, None)
    if func is None or func not in definitions.JOBS:
        raise HTTPException(status_code=400, detail=f"Unknown job: {name}")
    args, kwargs = event.get("args") or [], event.get("kwargs") or {}
    if event.get("payload_key"):
        from app.services import object_store

        data, _meta = await object_store.retrieve_blob(str(event["payload_key"]))
        if data is None:
            raise HTTPException(status_code=410, detail="Job payload is gone")
        body = json.loads(data)
        args, kwargs = body.get("args") or [], body.get("kwargs") or {}
    logger.info("lambda_job_start", job=name, seconds_left=None if deadline_at is None else round(deadline_at - deadline.now()))
    with deadline.use(deadline_at):
        await func(*args, **kwargs)
    if event.get("payload_key"):
        from app.services import object_store

        await object_store.delete_blob(str(event["payload_key"]))


def emf_line(oldest_minutes: float, queued_jobs: int) -> str:
    """One CloudWatch Embedded Metric Format line: Lambda's log stream turns it into the
    ``WildlifeWatcher/BatchOldestQueuedMinutes`` metric the template alarms on."""
    return json.dumps(
        {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": "WildlifeWatcher",
                        "Dimensions": [["Environment"]],
                        "Metrics": [{"Name": "BatchOldestQueuedMinutes", "Unit": "None"}, {"Name": "BatchQueuedJobs", "Unit": "Count"}],
                    }
                ],
            },
            "Environment": os.environ.get("WW_ENV", "dev"),
            "BatchOldestQueuedMinutes": oldest_minutes,
            "BatchQueuedJobs": queued_jobs,
        }
    )


async def run_tick() -> dict:
    """The reaper, the nightly jobs, the camera alert emails, the GPS rewrites of corrected deployments
    (#582), and the queue's age for the alarm."""
    from app.domain import camera_alert_emails
    from app.domain.batch_lease import pending_summary
    from app.jobs import gps_rewrite, grouping_fill_in
    from app.jobs.label_checks import maybe_queue_nightly
    from app.jobs.store import reap_stale_jobs

    reaped = await reap_stale_jobs(max_age_minutes=60)
    await maybe_queue_nightly()
    await grouping_fill_in.maybe_queue_nightly()
    await camera_alert_emails.send_due()
    await gps_rewrite.maybe_queue()
    summary = await pending_summary() if settings.WORKER_BACKEND == "lambda" else {"jobs": 0, "oldest_minutes": 0}
    logger.info("batch_queue", queued_jobs=summary["jobs"], oldest_minutes=summary["oldest_minutes"], reaped=reaped)
    print(emf_line(float(summary["oldest_minutes"]), int(summary["jobs"])), flush=True)
    return {"reaped": reaped, "queued_jobs": summary["jobs"], "oldest_minutes": summary["oldest_minutes"]}


@router.post("/events")
async def events(request: Request):
    from app.services.lambda_invoke import EVENT_MARKER

    if not from_pass_through(request.headers.get("x-amzn-request-context")):
        logger.warning("lambda_event_over_http_refused")
        raise HTTPException(status_code=404, detail="Not Found")
    event = await request.json()
    if isinstance(event, dict) and event.get("ww-tick"):
        return await run_tick()
    if isinstance(event, dict) and EVENT_MARKER in event:
        if settings.WW_LAMBDA_ROLE != "cpu":
            raise HTTPException(status_code=403, detail="Jobs run on the cpu function")
        await run_job_event(event, invocation_deadline(request.headers.get("x-amzn-lambda-context")))
        return {"ran": event[EVENT_MARKER]}
    raise HTTPException(status_code=400, detail="Unrecognised event")
