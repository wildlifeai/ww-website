# Backend architecture, security and feature flags

The layering rule, the async job system, logging, where secrets may live, and how unfinished
work is gated.

## Backend Architecture Invariant

The backend follows strict layer separation:

```text
routers/
    ↓
domain/
    ↓
services/
```

### Routers

Responsibilities:

* Validate requests
* Call domain logic
* Return responses

May import:

* FastAPI
* Schemas
* Domain modules
* Dependencies

### Domain

Responsibilities:

* Business logic
* Workflow orchestration
* Validation beyond request schemas

May import:

* Schemas
* Services
* Registries

Must not import:

* FastAPI
* Request objects
* Response objects
* HTTP-specific code

### Services

Responsibilities:

* Infrastructure integration
* External APIs
* Supabase
* AWS: S3 (`object_store.new_s3_client`) and Lambda invoke (`lambda_invoke`)
* Model conversion tools


## Async job system

`enqueue_job` in `backend/app/jobs/dispatch.py` picks where a job runs and returns which path it
took:

* `WORKER_BACKEND=lambda` (AWS) first: a job in `BATCH_JOBS` (the GPU kinds) stays queued in
  `api_jobs` with a `job_data.dispatch` record for a REANNZ batch to lease (`"batch"`), and every
  other job is invoked on the `CPU_FUNCTION_NAME` function (`"lambda"`).
* Otherwise, and under `lambda` with no `CPU_FUNCTION_NAME` (compose's `batch-infer` path), the
  job runs in this process as an asyncio task (`"local"`).

Where each runs, as of 2026-11-29:

* **Production** (the staging tier), AWS `ww-prod` since 2026-11-29, and **cloud dev**, AWS
  `ww-dev` since 2026-11-26, both `WORKER_BACKEND=lambda`: functions `ww-<env>-api` and
  `ww-<env>-cpu`, with GPU batches on the REANNZ cluster under Wildlife Watcher's project
  `wildlife04955` ([cloud-infrastructure.md](../../../documentation/resources/cloud-infrastructure.md#aws)).
* **Local**, in-process by default; the ML deps only exist in the `dev` Docker image.
* Gemini presence (`FF_GEMINI_PRESENCE_ENABLED`) is on in dev only: production has no
  `GEMINI_API_KEY`, held on 2026-12-04 until the privacy policy names Google's Gemini API and
  production has its own key. Dev's ingest timings (up to 11.4 s a photo with Gemini, measured for the 60-photo parts in the
  deployment guide's `BATCH_PART_MAX_PHOTOS` row) overstate production's.
* Originals archive to S3 whenever `S3_BUCKET` is set (without it, uploads are parsed only).
  Nothing reads or writes Google Drive since #586.
* Renditions (thumbnails, previews, crops) go through `services/storage.upload_rendition`, never
  straight to a bucket: to `renditions/` in `S3_BUCKET`, served by the stack's CloudFront
  distribution at `RENDITIONS_BASE_URL` (AWS, #688, and a local backend with the fetched
  `.env`). Without it (CI, a `.env` without it) none is written; the Supabase bucket that took
  them before went with ww-backend#428.

Rules:

* **Every path must keep working.** Never remove the in-process fallback.
* Heavy ML (SpeciesNet, BioCLIP, DINOv3) runs only on the REANNZ batch (`--target gpu`, built on
  the `ml` stage with `requirements-ml.txt`). The API images (`base`, which compose runs, and
  `lambda`, the two Lambda functions) have no torch, so importing it at module scope in code they
  load breaks them. A dependency for code the `cpu` function runs
  goes in `requirements-lambda.txt`, which adds the CPU clustering stack (hdbscan, umap-learn,
  scikit-learn) to `requirements.txt`.
* Status is mirrored to Supabase `api_jobs`, so `/api/jobs/{id}` polling works cross-process. Rely on
  that rather than in-memory state. A running job's row is written at most every
  `SYNC_MIN_INTERVAL_SECONDS` (5 s) and keeps its newest `EVENTS_KEPT_IN_DB` events, because a write
  per progress event used up production's disk IO budget (Dec 2026). So another process can see a
  running job up to 5 s late; a terminal status and `flush_pending_syncs()` write at once.
* `api_jobs` also holds the run-lock leases (`status = 'lock'`, `services/locks.py`). A new reader
  of `api_jobs` filters by status or `job_data->>kind`, never takes every row.
  The reaper deletes a finished job's row `FINISHED_JOB_RETENTION_DAYS` after its last update,
  and a finished upload job's after `FINISHED_UPLOAD_RETENTION_DAYS` (`delete_finished_jobs`,
  #486), once a day, so nothing may count on an old job's row being there.
* Read all of a deployment's `media` with `read_all_by_key` (`services/db_utils.py`), never
  `read_all`: an offset page makes the database read every page before it, and `media` rows are
  wide. Sort the answer in Python when the order matters, as `fetch_pipeline_media` does.
* The AWS path was merged in #442; the code defaults run jobs in-process (`WORKER_BACKEND` is
  `local`) and `template.yaml` sets `lambda` on the AWS stacks. The cluster
  runs only the models; ingest writes the rows with the same pipeline code. Contracts and status:
  [2026-10_aws-reannz-migration](../../../documentation/development%20reports/2026-10_aws-reannz-migration/README.md).
  A model call that bypasses `get_speciesnet_service()`, `get_bioclip_service()` or
  `get_dinov3_service()` breaks that path. So does a model input made at ingest, such as a crop
  from Gemini's box or the motion ROI: the annotate lease ran before it existed, so its label is a
  miss. The embed lease runs after ingest; recovered crops are classified there (#165,
  `domain/crop_recovery.py`). A batch job's arguments are read again from its
  dispatch record by the lease (`domain/batch_lease.py`) and by ingest (`jobs/ingest.py`): an
  argument added to `annotate_deployments_job` that those two do not read is silently dropped on
  AWS (`AnnotateRun.of_dispatch` in `jobs/pipeline_run.py` reads its `pipeline` for both).
* On AWS the API sits behind an API Gateway HTTP API: a request must finish within 30 s and a
  response stay under 6 MB, or the caller gets a 503. Work that can take longer goes through
  `enqueue_job`, a large result goes to the object store with a link, a small one (counts,
  warnings) on the job itself (`update_job(result=...)`, read as `JobInfo.result`), and uploads
  arrive as `files_key`; a job reads an upload from the object store, never from the request.
  Work that must stay in the request stops at a time budget and hands the rest back for the
  caller to send again, as iNaturalist publish does (`PUBLISH_BUDGET_SECONDS`,
  `remaining_media_ids`, `domain/inaturalist_publish.py`, #455).
  An image goes out through `domain/media_resolver.serve_media`, which turns an
  original Lambda cannot answer into a redirect; a list that grows with the photos is paged or
  bounded by the request (the cluster's `items` pages; `clusters/multi` places only the photo ids
  it is sent, the grid's page). The routes that break this today are in the migration report's
  "Left" table; don't add another.
* `POST /events` (`lambda_events`) is the adapter's entry for non-HTTP events, and the HTTP API
  forwards that path to the api function like any other. The route answers `404` unless the
  adapter's `x-amzn-request-context` header is JSON `null`, its mark for a pass-through event.
  A new internal entry point needs the same check, and an adapter bump a look at that value.
* A job on the `cpu` function runs under the invocation's deadline (`services/deadline.py`,
  set by `lambda_events` from the adapter's `x-amzn-lambda-context` header; None elsewhere).
  Work that can end early reads it and stops short of it, as the Gemini presence step does
  (`GEMINI_PRESENCE_RESERVE_SECONDS`, #531), rather than be cut off at the Timeout with its
  later steps unrun; what it left is asked afterwards (`jobs/gemini_followup.py`, #721). A
  retry of a stopped `cpu` job is sent on a signal that its try is over (`jobs/ingest.py`,
  `_try_of`), never after a guessed wait: an event can wait hours for a free instance, and a
  second one only joins the same queue. An ingest does not wait for its deployment's lock
  inside the invocation either, where the wait counts against the Timeout: it parks the part,
  and the ingest that lets go sends it (`_run_or_park`). A Gemini follow-up call parks the same
  way, and any run that lets the deployment go sends it (`domain/gemini_followup.py`). Nor for
  the job's finalise lock, whose 900 s lease is as long as the Timeout: it records
  `_finalize_wanted` and the holder checks again (`finalize_if_complete`, #684). Any new lock taken in a `cpu` job
  follows the same rule: `wait=False`, and a message to whoever holds it.
* A `cpu` job that queues its own next call passes `next_call_queued=True` to the `update_job`
  just before its `enqueue_job` (`jobs/gps_rewrite.py`): the event can
  wait over an hour for an instance, and without the record the reaper fails the job at 60
  minutes (#730).
* On Lambda a task left running in the process (`enqueue_local_job`, `asyncio.create_task`)
  stops when the invocation returns, so the job never finishes and the reaper fails it an hour
  later. Code that can run there dispatches through `enqueue_job`, which invokes the `cpu`
  function; `start_thumbnail_backfill` shows the branch. `enqueue_job` lets `create_job`'s
  background write of the `api_jobs` row land before the invoke, so a route never waits for the
  row itself.
* Only a GPU job goes in `dispatch.BATCH_JOBS`: one there waits hours for the next REANNZ batch.
  Under `WORKER_BACKEND=lambda` every other job goes to `cpu`.

Live infrastructure detail: `documentation/resources/cloud-infrastructure.md`. Everything under
`documentation/development reports/_archive/` (including `v2-architecture-plan.md`) is **frozen
history**. Read it for *why*, never as a description of current behaviour.


## Logging

Each entry point (`main.py`, `jobs/batch_infer.main`) calls
`logging_setup.configure_logging()` once at startup; its docstring says what goes where. A new
entry point calls it too, or it prints every debug event in structlog's development format.

* The tick's Embedded Metric Format line (`lambda_events.emf_line`) is printed, never logged, so
  it stays the bare JSON object CloudWatch reads as the `batch-queue-stuck` alarm's metric.
* `LOG_LEVEL` drops quieter events before any processor runs, `capture_logs` included, so
  `tests/conftest.py` sets it to `debug`; a test that asserts a debug event relies on that.


## Security Invariant

The rule for `SUPABASE_SERVICE_ROLE_KEY` and secrets is in
[AGENTS.md](../../../AGENTS.md#non-negotiables). Frontend code uses only anonymous or
authenticated user tokens.

An uploaded ZIP is checked against `domain/zip_limits.py` (`check_members`, `check_size`) before
any member is read or extracted, as the CamtrapDP import and the model upload do: the upload cap
bounds the compressed size only.

## Access checks on service-role routes

A route that reads or writes with the service client bypasses RLS, so it checks the caller
itself with `app/authz.py` (levels and status codes:
[API reference, Access](../../../documentation/resources/api-reference.md#access)):

* A read takes `require_*_access` or `assert_access`.
* A route that changes project data, or starts work on it (a pipeline run, an embed, a cluster
  confirm, a review, an upload), takes `require_*_write` or `assert_write`, and a body list of
  photos goes through `writable_media_ids`. The rule is `_can_write`, ww-backend's
  `has_project_role(..., 'project_member')`; a `project_viewer` is read-only everywhere (UI audit
  decision 1, 21 Oct 2026). `require_not_demo` stays on as well.
* A route that runs as the caller (`get_user_client`) needs neither: RLS decides, and the route
  turns a refused row into `403`.
* A route that reads with the service role but has a database function count as the caller
  takes `assert_project_viewer` (`_can_view`, ww-backend's `'project_viewer'` rule), so a caller
  the function would count nothing for gets `404`, not a report of zeros (the GBF report, #456).
* Creating a project needs an active organisation role (`project_creator_org_id`).
* A route that adds photos or starts AI work in a project also calls `refuse_if_archived`
  (`domain/project_archive.py`) after the access check, answered as `409 PROJECT_ARCHIVED` (#657).
* A route that starts a job, or hands out addresses to upload to, carries a `@limiter.limit`
  and, where it stores files or starts inference, `get_verified_user` (#794). Add it to
  `LIMITED` and `VERIFIED` in `tests/test_access_limits.py`, which pin both. The figures hold
  per Lambda environment (the storage is in memory), so the real ceiling is the figure times the
  function's concurrency. A test that calls a limited handler directly calls its `__wrapped__`.
* A rate-limited route resolves its caller as a dependency (`get_current_user`,
  `get_optional_user`), never inside the handler: the limiter counts per account only by the id
  those dependencies record once the token is verified, and by IP otherwise
  (`middleware/rate_limit.py`). Both check the token with Supabase Auth through
  `_user_for_token`, which caches an accepted token's user for 5 minutes or until the token
  expires: each check is a Supabase request that counts against the organisation's log ingestion
  quota, and the upload dock polls every few seconds. A sign-out elsewhere therefore takes up to
  5 minutes to reach the API. Never call `client.auth.get_user` from a route.
  A new GPU job kind needs its deployments in `batch_lease._job_deployments`, or neither
  `pending_summary` nor the claim can end it when its project is archived (#682).


## Feature flags

The rule, and where an AI flag must be set, is in [AGENTS.md](../../../AGENTS.md#non-negotiables).
A flag is an `FF_*` setting in `backend/app/config.py`, off by default for unfinished work, and a
route whose flag is off answers `feature_disabled(req_id, message)` (`schemas/common.py`, HTTP 200
with `FEATURE_DISABLED`) instead of running (the website side is in [frontend.md](frontend.md)).
Mount the router whatever the flag says and check the flag in each route, never by leaving the
router out of `main.py`: an unmounted route answers 404, which the website does not read as off,
and drops out of `openapi.json`, which is exported with the flags at their defaults (#559).
A new flag also gets a line in the `api` service's `environment` in `docker-compose.yml`, which
passes the container nothing else: the comment there gives the form, and
`backend/tests/test_compose_flags.py` fails until the line is there (#435).
