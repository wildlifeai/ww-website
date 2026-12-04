# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Job dispatch: route a job to the REANNZ batch, the cpu function, or this process.

Single seam used by GPU/ML-heavy endpoints (the Wildlife Brain) so the routers
don't care *where* a job runs:

- ``WORKER_BACKEND=lambda`` (AWS): a :data:`BATCH_JOBS` name waits in ``api_jobs`` for the
  REANNZ batch; every other job is invoked on ``CPU_FUNCTION_NAME``.
- Otherwise the job runs in this process on the asyncio runner (``runner.py``), as it does
  under ``docker compose`` and ``uvicorn`` locally.

Job status is shared across processes via the Supabase ``api_jobs`` mirror in
``store.py`` (the API's ``get_job`` falls back to Supabase), so progress polling
works regardless of which process executed the job.
"""

from __future__ import annotations

import structlog

from app.config import settings

logger = structlog.get_logger()

# GPU jobs the REANNZ batch runs under WORKER_BACKEND=lambda, with the kind of lease each
# needs: ``annotate`` (originals through SpeciesNet and BioCLIP) or ``embed`` (crops through
# DINOv3). The batch path is in domain/batch_lease.py, jobs/batch_infer.py and jobs/ingest.py.
BATCH_JOBS: dict[str, str] = {
    "annotate_deployments_job": "annotate",
    "embed_deployment_job": "embed",
    "reprocess_deployment_job": "embed",
    "embed_deployments_job": "embed",
}


async def _queue_for_batch(name: str, args: tuple, kwargs: dict) -> str:
    """Leave the job's ``api_jobs`` row queued with a dispatch record the cluster's lease reads."""
    from datetime import datetime, timedelta, timezone

    from app.jobs.store import set_job_dispatch

    job_id, *rest = args
    now = datetime.now(timezone.utc)
    defer = kwargs.get("_defer_by")
    not_before = now + (defer if isinstance(defer, timedelta) else timedelta(seconds=float(defer or 0)))
    spec = {
        "backend": "batch",
        "name": name,
        "kind": BATCH_JOBS[name],
        "args": list(rest),
        "kwargs": {k: v for k, v in kwargs.items() if not k.startswith("_")},
        "queued_at": now.isoformat(),
        "not_before": not_before.isoformat(),
        "attempts": 0,
    }
    if not await set_job_dispatch(str(job_id), spec):
        raise ValueError(f"No api_jobs row for batch job {job_id}")
    logger.info("job_queued_for_batch", job=name, job_id=job_id, kind=spec["kind"])
    return "batch"


async def enqueue_job(name: str, *args, **kwargs) -> str:
    """Dispatch a job by its definition function name.

    ``name`` must match a function in ``app.jobs.definitions``.

    Keyword arguments that start with an underscore are control arguments, not job arguments:
    ``_defer_by`` (a delay) becomes the batch dispatch record's ``not_before``; every other
    path drops them and runs the job now. Real job kwargs are forwarded to the function.

    Returns the routing mode actually used ("batch", "lambda" or "local") for logging/telemetry.

    Routing: under ``WORKER_BACKEND=lambda`` a :data:`BATCH_JOBS` name waits in ``api_jobs`` for
    the REANNZ batch and every other job goes to ``CPU_FUNCTION_NAME``. Otherwise the job runs
    in this process.
    """
    func_kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
    if settings.WORKER_BACKEND == "lambda":
        if name in BATCH_JOBS:
            return await _queue_for_batch(name, args, kwargs)
        if settings.CPU_FUNCTION_NAME:
            from app.jobs.store import flush_pending_syncs
            from app.services.lambda_invoke import invoke_job

            # create_job writes the job's api_jobs row in the background, and the cpu function
            # looks for that row as soon as it starts. Let the write land before the invoke.
            await flush_pending_syncs()
            await invoke_job(name, args, func_kwargs)
            logger.info("job_invoked_lambda", job=name, function=settings.CPU_FUNCTION_NAME)
            return "lambda"

    # In process. Imports the definition lazily so the heavy ML modules load only when a job
    # that needs them runs here.
    from app.jobs import definitions
    from app.jobs.runner import enqueue_local_job

    func = getattr(definitions, name, None)
    if func is None:
        raise ValueError(f"Unknown job: {name}")
    enqueue_local_job(func(*args, **func_kwargs))
    logger.info("job_enqueued_local", job=name)
    return "local"
