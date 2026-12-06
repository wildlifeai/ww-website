# Deployment Guide

How to deploy the Wildlife Watcher V2 platform (backend + frontend) to production.

> **AWS:** dev and production run on AWS, with the GPU work as batches on the REANNZ cluster: the dev site since 2026-11-26, the production site since 2026-11-29 ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). Azure is gone since 2026-12-06 ([cloud-infrastructure.md](cloud-infrastructure.md#azure)). Status, design and the AWS deploy steps: [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md); signing in to AWS: [cloud-infrastructure.md](cloud-infrastructure.md#signing-in-to-aws).

## Table of Contents

- [Environments](#environments)
- [Backend Deployment](#backend-deployment)
- [Frontend Deployment (Cloudflare Pages)](#frontend-deployment-cloudflare-pages)
- [Environment Variables](#environment-variables)
- [Supabase Setup](#supabase-setup)
- [CI/CD Pipeline](#cicd-pipeline)
- [Monitoring](#monitoring)
- [Scaling](#scaling)
- [Troubleshooting](#troubleshooting)

---

## Environments

> The authoritative inventory of what exists is [cloud-infrastructure.md](cloud-infrastructure.md).

| Component | Dev | Production (the staging tier) |
|-----------|-----|-------------------------------|
| **Supabase** | Dev_Wildlife_Watcher ([project refs](cloud-infrastructure.md#supabase)) | Stag_Wildlife_Watcher |
| **Backend** | AWS stack `ww-dev`, the API and CPU jobs on Lambda, GPU batches on REANNZ ([cloud-infrastructure](cloud-infrastructure.md#aws)) | AWS stack `ww-prod` in account `ww-prod`, the same shape, since 2026-11-29 |
| **Upload buffer** | S3 bucket `wildlifewatcher-dev-media` | S3 bucket `wildlifewatcher-prod-media` |
| **CamtrapDP export ZIPs** | `exports/` in `wildlifewatcher-dev-media` | `exports/` in `wildlifewatcher-prod-media` |
| **Frontend** | Cloudflare Pages build of `dev` (`dev.ww-website.pages.dev`); no other branch is built, see [Preview Deployments](#preview-deployments) | Cloudflare Pages build of `main` (`wildlifewatcher.ai`, `www.wildlifewatcher.ai`, `ww-website.pages.dev`) |
| **Original archive** | `originals/` in `wildlifewatcher-dev-media`, also for a local backend with the `.env` from `scripts/fetch-env.sh`; without `S3_BUCKET` a backend archives nothing | `originals/` in `wildlifewatcher-prod-media`; Drive `Data/Production` only for photos uploaded before 2026-11-29, read only |

> **Seed data**: The dev Supabase project is seeded with test users, organisations, projects, devices
> and deployments. Counts and credentials are **not** duplicated here —
> `ww-backend/documentation/resources/USER-CREDENTIALS-REFERENCE.md` is canonical for logins and
> `ww-backend/documentation/resources/CLOUD_SEEDING.md` for the seeding workflow. The shared password comes from
> `SEED_USER_PASSWORD` (a GitHub secret, never hardcoded) — see
> [testing-with-seed-users](./testing-with-seed-users.md).

---

## Backend Deployment

Dev and production deploy to AWS through [`deploy-aws.yml`](#aws-deploy-awsyml), with the settings in
[AWS and the REANNZ batch](#aws-and-the-reannz-batch).

---

## Frontend Deployment (Cloudflare Pages)

The frontend is a static React+Vite app deployed to **Cloudflare Pages**, which builds `main` and `dev` only ([Preview Deployments](#preview-deployments)).

### Setup (One-Time)

1. Go to [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Pages** → **Create a project** → **Connect to Git**
2. Select the `wildlifeai/ww-website` repository
3. Configure build settings:

   | Setting | Value |
   |---------|-------|
   | **Build command** | `cd frontend && npm install && npm run build` |
   | **Build output directory** | `frontend/dist` |
   | **Root directory** | `/` (repository root) |
   | **Node.js version** | `22` (match [00-GETTING-STARTED](../onboarding/00-GETTING-STARTED.md#prerequisites) and CI) |

4. Set environment variables (in Cloudflare Pages settings):

   | Variable | Value |
   |----------|-------|
   | `SUPABASE_URL` | `https://nuhwmubvygxyddkycmpa.supabase.co` |
   | `SUPABASE_ANON_KEY` | _(from Supabase Dashboard)_ |
   | `VITE_API_BASE_URL` | the production API's base URL, the `ww-prod` stack's `ApiUrl` output (since 2026-11-29); the dev preview takes the `ww-dev` stack's ([cloud-infrastructure.md](cloud-infrastructure.md#aws)). |
   | `VITE_GOOGLE_CLIENT_ID` | Production only: the Google OAuth web client ID for Google's own sign-in button (public, it ships in the bundle). Without it the site has no Google sign-in ([#660](https://github.com/wildlifeai/ww-website/issues/660)). Never add a `pages.dev` or `supabase.co` URI or domain to that client: it would put the domain back on the consent screen and endanger the verified branding |

5. Assign custom domain: `wildlifewatcher.ai` (DNS is already on Cloudflare)

### Preview Deployments

Which branches Cloudflare builds is the project's branch control, under **Settings → Build**
([Cloudflare's docs](https://developers.cloudflare.com/pages/configuration/branch-build-controls/)).
Since 6 Dec 2026 it is **Preview branch: Custom branches**, **Include Preview branches** `*`,
**Exclude Preview branches** `dependabot/*`
([#499](https://github.com/wildlifeai/ww-website/issues/499)): Cloudflare builds `main`
(production), `dev` (preview, `https://dev.ww-website.pages.dev`) and every other branch of this
repo but Dependabot's, so each pull request gets a preview and an E2E run
([`e2e/README.md`](../../e2e/README.md#in-ci)). Until then it built `main` and `dev` only. **Build
watch paths** stay at include `*`: they filter by the files a commit changes, not by branch.

Each build reports as a `Cloudflare Pages` check run on its commit, with the build's own URL
(`https://<id>.ww-website.pages.dev`) and the branch alias in its summary, and creates no GitHub
deployment. Cloudflare never builds a pull request from a fork.

The cost is builds: dev and main had 144 pushes, each one built, in the 30 days to 26 Oct 2026,
and pull requests outside Dependabot had 204 `ci.yml` runs in the same days, each one a push
Cloudflare now builds. The Free plan allows 500 builds a month, one at a time, so a pull
request's build can hold up a dev build ([limits](https://developers.cloudflare.com/pages/platform/limits/)).

---

## Environment Variables

See [00-GETTING-STARTED.md](../onboarding/00-GETTING-STARTED.md#environment-variables) for the complete variable reference.

**Critical production checklist:**

- [ ] `SUPABASE_SERVICE_ROLE_KEY` is set and kept secret
- [ ] `ALLOWED_ORIGINS` is set to your exact frontend domain(s)
- [ ] `SENTRY_DSN` is set for error tracking
- [ ] `LOG_LEVEL` is `info` (not `debug`)

### Full-pipeline config checklist (per subsystem)

Feature flags and storage default to off or empty in code, so an environment has only what is
set for it: on AWS, one SSM SecureString per variable under `/ww/<env>/`, which both functions load
at a cold start, beside what `infra/aws/template.yaml` sets ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)).
A new environment needs the whole set below or the upload → store → AI → annotate flow silently
no-ops. Each row maps a **symptom you'd see if it's missing** to the vars that fix it.

**Core**

| Var | Notes |
|-----|-------|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY` | DB + auth. The API refuses to start without them (`Settings.require_supabase`). |
| `ALLOWED_ORIGINS` | Exact frontend origin(s). |
| `GENERAL_ORG_ID` | Default org for auto-assignment. |

**Original-image storage**: *missing → uploads "complete" but produce no usable media; `GET /api/media/:id/image` answers **404** ("the file path cannot be resolved to a hosted image").*

| Var | Enables |
|-----|---------|
| `OBJECT_STORE_BACKEND`, `S3_BUCKET` | The upload buffer, the export ZIPs and the originals in the environment's bucket. The template sets them on AWS; nothing in SSM. |
| `RENDITIONS_BASE_URL` | Thumbnails, previews and crops written to `renditions/` in `S3_BUCKET` and served from this URL, the stack's CloudFront distribution ([#688](https://github.com/wildlifeai/ww-website/issues/688)). The template sets it on AWS; nothing in SSM. Empty, as on local stacks and in CI, they go to `SUPABASE_MEDIA_BUCKET`. |
| `SUPABASE_MEDIA_BUCKET` | The public Supabase Storage bucket for renditions while `RENDITIONS_BASE_URL` is empty, and where the rendition move reads the older ones from. |

**AI pipeline** — *missing → "No animals detected"; no `speciesnet`/`pipeline` log lines:*

| Var | Enables |
|-----|---------|
| `FF_SPECIESNET_ENABLED=true` (+ `SPECIESNET_RUN_MODE`) | SpeciesNet detector+classifier. **Runs in the REANNZ batch, not the API image**; the batch also needs `WORKER_TOKEN_SHA256` and `GPU_IMAGE` ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). |
| `FF_SPECIESNET_GEOFENCE_ENABLED` | Gives SpeciesNet each photo's country from its deployment's coordinates, so its geofence applies, with New Zealand's introduced species allowed ([04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md#speciesnet-inference-pipeline), [#714](https://github.com/wildlifeai/ww-website/issues/714)). Read by the API, which sends the points in the lease; the GPU image needs nothing more. Default off, in dev and production. |
| `FF_BIOCLIP_ENABLED`; the Wildlife Brain has no flag (`HF_TOKEN` for the gated DINOv3 weights, `EMBEDDING_*`; the vector store is **pgvector** in Supabase, no `QDRANT_*` vars, Qdrant is removed) | BioCLIP + DINOv3 embeddings / clustering. BioCLIP also names the photos only Gemini's box or the motion ROI localised ([localisation recovery](../development%20reports/2026-09_evidence-pipeline-architecture/README.md#3-the-fourteen-points)). See [Vector Store](#vector-store--pgvector-supabase) and [Wildlife Brain](#wildlife-brain). |
| `FF_MODEL_TRAINING_ENABLED` (+ `EDGE_IMPULSE_API_KEY`, `EDGE_IMPULSE_PROJECT_ID`) | Species Brain training from the Media page. Set all three wherever the job runs; without the credentials the action only exports a dataset ZIP. Keep it off on AWS until training runs on the REANNZ cluster ([#463](https://github.com/wildlifeai/ww-website/issues/463)). |
| `FF_GEMINI_PRESENCE_ENABLED` + `GEMINI_API_KEY` (+ `GEMINI_PRESENCE_MODEL`, `GEMINI_PRESENCE_VARIANT`, `GEMINI_PRESENCE_CONCURRENCY`, `GEMINI_PRESENCE_RESERVE_SECONDS`) | The Gemini presence step, wherever the pipeline runs (the `cpu` function's ingest on AWS, the API locally). `GEMINI_PRESENCE_CONCURRENCY`, default 4, is the calls in flight at once in one step run, each with its own 429 and 5xx backoff; on AWS up to five `cpu` instances run at once, so 4 puts up to 20 calls in flight. 1 is one call at a time. `GEMINI_PRESENCE_RESERVE_SECONDS`, default 120, applies only under a Lambda invocation's deadline: no call or retry starts within it and a call in flight ends by it, leaving the time to the steps after Gemini and the writes, which took about 0.3 s a photo in production's first ingest (29 Nov 2026, no Gemini) and 1.5 s on dev with the animal crop (3 and 4 Dec 2026), about 90 s for a 60-photo part; raise it with `BATCH_PART_MAX_PHOTOS` ([#531](https://github.com/wildlifeai/ww-website/issues/531)). Under that deadline `GEMINI_PRESENCE_VARIANT` `batch` runs as `single` ([#721](https://github.com/wildlifeai/ww-website/issues/721)). On in dev; off in production, held on 2026-12-04 until the privacy policy names Google's Gemini API and production has its own key. |
| `FF_PER_CROP_CLASSIFY_ENABLED` | Per-detection (per-crop) species: one observation per animal, BioCLIP refines each crop. **Requires the GPU** (the REANNZ batch on AWS); default off (collapses per image when off). On in dev and production (2026-12-04); production has BioCLIP off, so each animal keeps SpeciesNet's species. |
| `BIOCLIP_MIN_SCORE` (default 0.5) | BioCLIP's own floor: a crop it scores below this gets no BioCLIP row, whatever the run's `confidence_threshold`, which is SpeciesNet's box cutoff (#433). A run's `config` can override it as `bioclip_min_score`, and `annotation_runs.config` records the value used. The code default needs no cloud change; to override it, set it as `/ww/<env>/BIOCLIP_MIN_SCORE` in SSM on AWS, where the `cpu` function's ingest writes the rows. 0.5 is SpeciesNet's species bar (`SPECIES_CONFIDENCE`), chosen on 27 Nov 2026 ([04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md#per-detection-classification-ff_per_crop_classify_enabled)). |

**Demo account** — *missing → "Try the demo" self-disables (`DEMO_DISABLED`):*

| Var | Notes |
|-----|-------|
| `DEMO_EMAIL`, `DEMO_PASSWORD` | Must match the seeded demo user (`DEMO_PASSWORD` = dev `SEED_USER_PASSWORD`). See [demo-account.md](./demo-account.md). |

**Integrations (optional)**

| Var | Enables |
|-----|---------|
| `FF_INAT_ENABLED` + `INAT_TOKEN_KEY` | iNaturalist publish and sync. Steps: [iNaturalist](#inaturalist). |
| `EMAIL_PROVIDER`, `EMAIL_FROM`, `RESEND_API_KEY` | Notification email: species detections and camera alerts. Steps: [Notification email](#notification-email). |
| `SENTRY_DSN`, `LOG_LEVEL` | Error tracking / log verbosity. |

> **Quick audit** of an environment's parameters (names only, no values):
> ```bash
> aws ssm get-parameters-by-path --path /ww/<env>/ --query "Parameters[].Name" --profile ww-<env>
> ```
> If `FF_SPECIESNET_ENABLED` is absent, that
> subsystem is off regardless of what the UI seems to show. A change reaches the functions at their
> next cold start ([restart them](#aws-and-the-reannz-batch)).

### AWS and the REANNZ batch

The settings of the AWS path, checked against `backend/app/config.py` on 2026-11-26. The defaults
are a local stack's. On AWS the SAM template (`infra/aws/template.yaml`) sets the backends, the bucket
and the function names; every other value, secret or not, is an SSM SecureString under `/ww/<env>/`,
which `backend/app/aws_params.py` loads at each cold start. Status and design:
[2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md).

| Var | Default | On AWS | What |
|---|---|---|---|
| `OBJECT_STORE_BACKEND` | `local` | `s3` | Where the upload buffer, the export ZIPs and the batch results parts live: `s3`, or `local` (a directory, for dev and tests) |
| `S3_BUCKET`, `S3_REGION` | empty | the stack's bucket and region | The bucket of the `s3` object store and of the archive: the upload job writes originals to `originals/` as `s3://` paths whenever it is set, and without it uploads are parsed only. The only bucket `s3://` originals are read from; an empty region is the SDK's default |
| `S3_PRESIGN_GET_SECONDS` | 300 | | Lifetime of a presigned GET handed to a browser or the cluster, 30 to 3,600 |
| `EXPORT_LINK_SECRET` | empty | SSM | HMAC key of the export download route ([API reference](api-reference.md#camtrapdp-export)) on `s3`. Empty, an export link is a plain presigned GET, which dies with the Lambda role's session |
| `LOCAL_OBJECT_STORE_DIR` | empty, `<system temp>/ww_objects` | | The `local` backend's directory |
| `RENDITIONS_BASE_URL` | empty, renditions go to Supabase Storage | `https://<id>.cloudfront.net`, set by the template from the stack's distribution (its `RenditionsUrl` output) | Where renditions are written (`renditions/` in `S3_BUCKET`) and served from ([#688](https://github.com/wildlifeai/ww-website/issues/688)). Not an SSM parameter: the template's environment value wins over one there |
| `WORKER_BACKEND` | `local` | `lambda` | `local`: every job in-process. `lambda`: the jobs in `BATCH_JOBS` (`backend/app/jobs/dispatch.py`) wait in `api_jobs` for the REANNZ batch, and every other job goes to `CPU_FUNCTION_NAME` |
| `CPU_FUNCTION_NAME` | empty, the job runs in-process | `ww-<env>-cpu` | The Lambda function for CPU jobs |
| `WORKER_TOKEN_SHA256` | empty, `/api/worker/*` answers 404 | SSM | Hex SHA-256 of the cluster's lease token |
| `WORKER_DB_TIMEOUT_SECONDS` | 10, at most 14 | | How long a Supabase call made for `/api/worker/*` waits, so the route answers "ask again" inside API Gateway's 30 s even through two stalled calls ([#628](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) |
| `GPU_IMAGE` | empty | SSM, written by `deploy-aws.yml` | The GPU image (`ghcr.io/...:tree-<12 hex>`, [tag](cloud-infrastructure.md#reannz)) that `GET /api/worker/pending` tells the cluster to run |
| `BATCH_MIN_PHOTOS`, `BATCH_MAX_WAIT_MINUTES` | 100, 60 | `BATCH_MAX_WAIT_MINUTES` 0 in SSM (dev and prod since 2026-11-29), so each check takes whatever waits | The submit gate: the cluster is asked to run once this many photos wait, or once the oldest batch job is this old |
| `BATCH_CRON_INTERVAL_MINUTES` | 240 | 1140 in SSM, the 17:00 to 12:00 gap between the cluster's runs (2026-11-29) | The longest gap between the cluster's scheduled checks (its scrontab); must match it (`cluster/reannz/ww_cron.sh`). Added to the gate's wait for the wait the website states with no schedule ([`batch_wait`](api-reference.md#jobs-async)) |
| `BATCH_CRON_UTC_TIMES` | `04:00,23:00` | not set, the default is the scrontab's (12:00 and 17:00 NZ daylight time) | When the cluster's scheduled checks run, UTC; must match its scrontab. The website counts down to the next one a waiting job qualifies for (`next_run_at`); empty, it states the usual wait instead |
| `BATCH_MAX_QUEUE_HOURS` | 24 | 48 in SSM, so one missed run fails no job | How long the reaper spares a queued batch job |
| `BATCH_LEASE_MINUTES`, `BATCH_MAX_ATTEMPTS` | 30, 2 | | A lease with no heartbeat for this long is requeued; leases a job may lose before it fails, and tries each results part's ingest gets before the job fails ([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) |
| `BATCH_LEASE_MAX_PHOTOS`, `BATCH_PART_MAX_PHOTOS` | 2,000, 60 | | Photos per lease (of the jobs that fit before the GPU job's deadline, [#619](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) and per results part. One `cpu` call of at most 15 minutes ingests a part, and the Gemini step stops `GEMINI_PRESENCE_RESERVE_SECONDS` before the call's end ([#531](https://github.com/wildlifeai/ww-website/issues/531)). 60 is measured: dev's five ingests with Gemini presence on 3 and 4 Dec 2026, parts of 21 to 40 photos at `GEMINI_PRESENCE_CONCURRENCY` 4 with 8 to 20 `gemini_presence_transient_wait` each, read from `pipeline_step_timing` and the `REPORT` lines on `/aws/lambda/ww-dev-cpu`. Gemini took 3.3 to 9.4 s a photo (median 4.4), the steps after it 1.5 s (SpeciesNet 0.1, the animal crop 1.3), the whole call 5.9 to 11.4 s. So a part of 60 needs about 90 s after Gemini, inside the 120 s reserve, and at 9.4 s a photo its Gemini calls end about 3 minutes before the reserve begins. Raise it with the reserve, after measuring again the same way |
| `CPU_FUNCTION_TIMEOUT_SECONDS`, `CPU_EVENT_MAX_AGE_SECONDS` | 900, 10,800 | set by the template from its `CpuTimeoutSeconds` and `CpuEventMaxAgeSeconds` parameters, which also set the `cpu` function's Timeout and `MaximumEventAgeInSeconds` | The tick queues a results part's ingest again only once its try is over for certain: started longer ago than the Timeout plus the part lock's TTL, or never started with an event older than the age the async queue keeps one ([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)), so a dropped event leaves its job processing for up to 3 h 20 min. The longest wait for an instance (CloudWatch `AsyncEventAge`, hourly maximum, since each function first ran) was 6,141 s on dev (1 Dec 2026, 22:00 UTC) and 3,705 s in production (5 Dec 2026, 18:00 UTC), both behind thousands of queued events an hour, so an hour would have dropped events; 3 hours keeps about 1.75 times the longest ([#721](https://github.com/wildlifeai/ww-website/issues/721)). An older event goes to the dead-letter queue, the next call of a job that queues its own (`move_renditions_job`, `rewrite_gps_job`, `gemini_followup_job`) included. Not SSM parameters: the template's environment value wins over one there |
| `CPU_FUNCTION_CONCURRENCY` | 5 | set by the template from its `CpuReservedConcurrency` parameter, which also sets the `cpu` function's reserved concurrency | How many results parts ingest at once, from which the lease judges whether a grouping can still run before the GPU job's deadline ([#629](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)). Not an SSM parameter, as above |
| `WW_LAMBDA_ROLE` | empty | `api` or `cpu`, set by the template | Which function this process is: mounts `/events` and the flush middleware, skips the lifespan reaper |
| `WW_SSM_PREFIX`, `WW_ENV` | unset | `/ww/<env>/`, `<env>`, set by the template | Environment variables, not settings: the SSM path `aws_params.py` loads before `Settings()`, and the environment's name on the tick's metric line |
| `SUPABASE_*` | empty | SSM | Empty defaults let the GPU image import the app; the API refuses to start without them (`Settings.require_supabase`) |

A changed parameter reaches a function only at its next cold start, so after changing one, restart
both, `ww-<env>-api` and `ww-<env>-cpu`, with a configuration update (a deploy does it too). On dev:

```bash
aws lambda update-function-configuration --function-name ww-dev-api --description "reload <date and time>" --profile ww-dev
aws lambda update-function-configuration --function-name ww-dev-cpu --description "reload <date and time>" --profile ww-dev
```

**Stack parameter `AllowedOrigins`** (`infra/aws/template.yaml`): the browser origins the media
bucket's CORS accepts for upload POSTs and original GETs. On `ww-dev` it is the template default
plus `http://localhost:5175` (2026-11-26), so a local site on 5175 can test against AWS dev while
another dev server holds 5173. `sam deploy` keeps a parameter it is not passed at the stack's last
value (SAM CLI 1.173.0, `merge_parameters`), so `deploy-aws.yml` and a workstation deploy keep it;
passing `AllowedOrigins` replaces the whole list, and a stack created afresh starts from the default.

### iNaturalist

Publishing photos to a person's own iNaturalist account, and the badge sync (#123). On in dev
(2026-11-26) and production (2026-12-04, its own `INAT_TOKEN_KEY`), both with the pasted token
only; switch it on in dev first for a new environment. What publish and sync do:
[inaturalist-integration](../development%20reports/inaturalist-integration.md).

A person connects by pasting their personal API token from
<https://www.inaturalist.org/users/api_token> into Toolkit, *Connect* (`POST /api/inat/token`). That
is the only way, and needs no iNaturalist app. The token lasts about 24 hours; then the account
shows as not connected and the person pastes a new one. The OAuth sign-in went in
[#562](https://github.com/wildlifeai/ww-website/issues/562): its state lived in one process's
memory, which Lambda does not keep, so it never worked on AWS.

**1. Set the parameters in `/ww/<env>/`.** Publish runs in API requests, in rounds that each end
inside the request time limit, and the sync, `sync_inat_job`, runs on the `cpu` function; both
functions read the same parameters.

| Var | Value |
|---|---|
| `FF_INAT_ENABLED` | `true` |
| `INAT_TOKEN_KEY` | any random value of 32 characters or more, kept secret: the SSM SecureString `/ww/<env>/INAT_TOKEN_KEY` on AWS. It encrypts every stored token: missing or shorter than 32 characters, the routes that connect or use an account answer `503` with the reason, and changing it disconnects everyone. While it is unset, `INAT_CLIENT_SECRET` keys the tokens in its place (`config.py::Settings.inat_token_key_name`); to move such a server to `INAT_TOKEN_KEY` without disconnecting anyone, give it the same value |

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # one key per environment
aws ssm put-parameter --name /ww/<env>/INAT_TOKEN_KEY --type SecureString --value "<the key>" --profile ww-<env>
aws ssm put-parameter --name /ww/<env>/FF_INAT_ENABLED --type SecureString --value true --profile ww-<env>
```

Then restart both functions ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)); a deploy
leaves SSM alone. At its cold start the API logs an `inat_settings_problem` line for anything still
wrong (`services/inat_oauth.py`). The frontend needs nothing: it asks `/api/inat/status`.

**2. Test on dev**, as a project member, on a deployment with a location and labelled photos:

1. Toolkit, *Connect*, paste a token from <https://www.inaturalist.org/users/api_token>: Toolkit
   shows *Connected as* your login.
2. Cluster Review, select a few photos labelled as an animal plus one marked Empty and one with a
   person, *Publish to iNaturalist*: one observation per encounter, location obscured, the two
   skipped, and the grid's dove badge on the published ones.
3. Publish 100 or more photos of one deployment: the network tab shows several
   `POST /api/inat/publish`, each under 30 seconds, while the button counts the photos reached,
   then one notice; no encounter is split into two observations on iNaturalist.
4. Publish the same selection again: every photo is skipped as already on iNaturalist.
5. Settings, *Sync now*: `POST /api/inat/sync` answers a job id at once, the panel shows its
   progress and then the counts, and the badge follows the quality grade. Once an observation is
   research grade, its photos show *iNaturalist community, research grade* in the viewer; on a
   database without ww-backend#435 the API log has `inat_photo_rows_refused` instead
   ([what happens today](../development%20reports/inaturalist-integration.md#what-happens-today-checked-25-oct-2026-123)).
6. Delete the test observations on iNaturalist.

Before production, check the three tables exist there (read-only):
`select to_regclass('public.inat_observations'), to_regclass('public.inat_observation_media'), to_regclass('public.inat_tokens');`
They exist on dev (checked 25 Oct 2026).

### Notification email

Two kinds of email go out through [Resend](https://resend.com) (chosen 6 Dec 2026, #488), both to
the people whose notification rule for the project ticks Email: species detections, when an AI run
finds the rule's species (`services/notifications_service.py`), and the camera alerts, *Camera went
silent* and *Camera fault* ([#488](https://github.com/wildlifeai/ww-website/issues/488),
`domain/camera_alert_emails.py`). Off until `EMAIL_PROVIDER` names the provider: with `none`, the
default, no email leaves (dev and production on 6 Dec 2026).

The database writes each camera alert into `notifications` with the rule's channels
([ww-backend#433](https://github.com/wildlifeai/ww-backend/issues/433)). The tick (every 5 minutes
in production, 15 on dev; the reaper loop locally) emails the rows with `email` among their
`channels` and no `emailed_at`, by the rule's `digest`:

- `immediate`: one email per alert, at the next tick;
- `daily`: one email per person at the first tick after 19:00 UTC (8 am New Zealand daylight
  time), of the alerts written in the day before.

Then it sets the row's `emailed_at`. A failed send is tried again at each tick until the alert is
a day old, or its digest's day has passed, so switching email on, or an outage, never sends a
backlog. One run at a time (the `camera-alert-emails` lock); an email whose `emailed_at` was not
saved goes again at the next tick. The links go to the first origin in `ALLOWED_ORIGINS`, the
site's own. The Notifications tab in Settings sets no `digest`, so a rule is `immediate` unless
changed in the database.

**1. Resend**, once: an account; the sending domain under *Domains*, with the DNS records Resend
lists (SPF and DKIM) added where the domain's DNS is managed, until Resend shows it verified; an API
key with *Sending access*.

**2. Set the parameters in `/ww/<env>/`**, dev first. The camera alerts go from the `api`
function's tick and the species emails from the `cpu` function's ingest; both read the same
parameters.

| Var | Value |
|---|---|
| `EMAIL_PROVIDER` | `resend` |
| `EMAIL_FROM` | an address on the verified domain, for example `Wildlife Watcher <alerts@example.org>` |
| `RESEND_API_KEY` | the key, kept secret |

```bash
aws ssm put-parameter --name /ww/<env>/EMAIL_PROVIDER --type SecureString --value resend --profile ww-<env>
aws ssm put-parameter --name /ww/<env>/EMAIL_FROM --type SecureString --value "<from address>" --profile ww-<env>
aws ssm put-parameter --name /ww/<env>/RESEND_API_KEY --type SecureString --value "<the key>" --profile ww-<env>
```

Then restart both functions ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). A named
provider without its sender or key logs `camera_alert_emails_unconfigured` once per cold start and
sends no camera alert email. A run that has something to send logs `camera_alert_emails` with
`sent`, `failed` and `left`.

**3. Test on dev**, as a project member: Settings, the project, *Notifications*, tick Email for
*Camera went silent*. Let a LoRaWAN camera go silent: with its deployment's ping at 5 minutes,
turn the camera's LoRaWAN off (`AI setop 32 0`, [the LoRaWAN test](lorawan-dev-testing.md#the-camera))
or switch it off. After three ping periods the database writes the alert (its job runs every 15
minutes) and the next tick emails it. Read-only, the row has its `emailed_at`:

```sql
SELECT type, title, channels, emailed_at, created_at FROM public.notifications
 WHERE 'email' = ANY(channels) ORDER BY created_at DESC LIMIT 10;
```

---

## Supabase Setup

The backend expects these Supabase resources:

### Storage Buckets

| Bucket | Purpose | Public |
|--------|---------|--------|
| `firmware` | Config firmware, manifest results | Yes (mobile app downloads) |
| `ai-models` | Compiled models — `{fw_id}V{ver}.TFL` + `.TXT` stored as **independent blobs, no ZIP** ([ai-model-pipeline](./ai-model-pipeline.md#storage-architecture)) | No (signed URLs) |
| `media-renditions` | Thumbnails, previews and animal crops (`SUPABASE_MEDIA_BUCKET`) where `RENDITIONS_BASE_URL` is empty (CI, a local Supabase stack, a fetched `.env` whose script could not read the `ww-dev` stack), and those written on AWS before [#688](https://github.com/wildlifeai/ww-website/issues/688), until the rendition move rewrites their URLs; the Annotations grid reads these instead of the originals. Removed by [ww-backend#428](https://github.com/wildlifeai/ww-backend/issues/428) once the rewrite is checked | **Yes** |

Create them in Supabase Dashboard → Storage → New Bucket.

> ⚠️ A **missing `media-renditions` bucket** was one of the three parity gaps that silently broke
> production in July 2026 (green ticks over an empty grid) — see the
> [parity audit](cloud-infrastructure.md#dev--prod-parity-audit). Create it in every environment.

### Database Tables

The backend reads/writes these tables (schema managed by `ww-backend` repo):

| Table | Used By | Access |
|-------|---------|--------|
| `devices` | CamtrapDP import (device lookup and insert) | RLS + service-role |
| `deployments` | Most domains (authz, CamtrapDP import, events, soft delete) | RLS + service-role |
| `ai_models` | Model domain (register/update) | RLS + service-role |
| `ai_model_families` | Model domain (family→firmware ID mapping) | RLS + service-role |
| `firmware` | Manifest domain (config firmware lookup) | RLS + service-role |
| `user_roles` | Dependencies (permission checks) | RLS + service-role |
| `api_jobs` | Job system (status persistence + recovery) | service-role only |

### RPC Functions

| Function | Purpose |
|----------|---------|
| `check_user_uploader_role(p_user_id, p_org_id)` | Verifies user has upload permission |

### Realtime

The website's Realtime page (`/field`) listens for inserts on `lorawan_messages` and
`lorawan_parsed_messages`. ww-backend's migration `20260711043000_lorawan_realtime_publication.sql`
adds both to the `supabase_realtime` publication; nothing is set by hand.

---

## Vector Store — pgvector (Supabase)

The **Wildlife Brain** (DINOv3 embeddings → clustering → similarity search) needs a vector store, and
the **vector store is `pgvector` in the Supabase Postgres** we already run. Vectors live in an unbounded
`vector` column (`media_embeddings.embedding`; dim per model — 384 vits / 1280 vith) beside the relational
data, so they inherit RLS + PITR backup and add **no new vendor or ops surface**. At this project's scale (one DINOv3 vector per crop → hundreds of thousands,
low millions) pgvector's HNSW is comfortably sufficient, and embedding/cluster queries are
`deployment_id`/`project_id`-scoped (small candidate sets). If scale ever demands more, **pgvectorscale**
(StreamingDiskANN) lifts the ceiling *without leaving Postgres* — there is no plan to adopt a separate
vector database.

> ✅ **Migration complete (2026-07-09) — pgvector is live; Qdrant is removed.** The Brain runs
> end-to-end on dev (embed → cluster → similarity). The Qdrant *service* is gone: `qdrant_client.py`,
> the compose container, `QDRANT_*` config and the `qdrant-client` dependency have all been deleted.
> The logical vector space is `embedding_runs.vector_space` (renamed from `qdrant_collection` on
> 2026-11-26, ww-backend#396 with #510), set from `registries/embedding_registry.py`.

**As built** (schema owned by [`ww-backend`](https://github.com/wildlifeai/ww-backend)):
1. **`ww-backend`:** the `vector` extension is enabled (in the `extensions` schema) and the vector lives
   on **`media_embeddings.embedding`** — declared **unbounded** `extensions.vector` (not `vector(1280)`)
   so one column holds both DINOv3 variants (384-d `dinov3-vits` / 1280-d `dinov3-vith`). Search is the
   **`match_media_embeddings`** RPC (cosine `<=>`). **No ANN index yet** — candidate sets are
   `deployment_id`/run-scoped and small, so an exact scan is fine; an **HNSW index is the scale lever**
   if that changes (see [Scaling](#scaling)).
2. **`ww-website`:** `PgVectorService` sits behind the store-agnostic `get_vector_service()` seam
   (`embedding_runs` is store-agnostic); the Qdrant service, `QDRANT_*` config, compose container, and
   `qdrant-client` dependency are gone.
3. Each row is stamped with **`embedding_model`** and the RPC **filters on it at read time**
   (`WHERE embedding_model = $1`, plus a `CASE` guard on `<=>`) so a model/weights change can't mix
   incompatible vector dims. DR is automatic: the vectors are a Postgres table under Supabase PITR, so
   there is no separate backup job.

> The heavy ML inference (DINOv3/SpeciesNet on GPU) is a separate concern. On AWS, dev and
> production, it runs as REANNZ batches ([AWS and the REANNZ batch](#aws-and-the-reannz-batch));
> locally the `gpu` profile's `batch-infer` in `docker-compose.yml` runs one against the local API.

---

## CI/CD Pipeline

### AWS: `deploy-aws.yml`

`.github/workflows/deploy-aws.yml` builds the `lambda` and `gpu` images and deploys `ww-<env>` with SAM,
when the repository variable `AWS_DEPLOY_ENABLED` is `true`. A push to `dev` deploys `ww-dev` (GitHub
environment `dev`) and a push to `main`, a release, deploys `ww-prod` (environment `staging`, which
deploys only from `main`), when the push changes `backend/`, `infra/aws/` or the workflow (Victor,
2026-12-04). A run by hand (`workflow_dispatch`, from the workflow on `main`) names its target. Two
cases need one:

- **A push that changes `cluster/reannz/` is held**, with or without a backend change. The cluster
  runs its own copy of those scripts, one for both environments, and a new image can need them. The
  run fails, and its summary gives the one command that copies the changed scripts to the cluster;
  run it there, then deploy by hand.
- **A release that starts no run.** GitHub matches the paths against at most 300 of a push's changed
  files, and a release can change more ([#553](https://github.com/wildlifeai/ww-website/pull/553) changed 314).

Each environment holds its account's OIDC role
`AWS_DEPLOY_ROLE_ARN` and `ECR_REGISTRY` as **secrets**, because this repository's Actions logs are
public and print variables unmasked, and both values carry the account ID; the workflow also masks
the account ID after it signs in. It reached `main` with the 2026-11-29 release
([#553](https://github.com/wildlifeai/ww-website/pull/553)); production deploys through it since
run [46501760332](https://github.com/wildlifeai/ww-website/actions/runs/46501760332) on 2026-12-01
([#468](https://github.com/wildlifeai/ww-website/issues/468)). Its settings and a deploy from a workstation:
[2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md#setting-up-step-1-and-step-4-by-hand).

#### Changing `ww-shared`

The deploy role cannot change its own stack, so a change to `infra/aws/shared.yaml` is deployed
from a workstation, in `ww-dev` before the pull request merges and in `ww-prod` before the release,
or that environment's next run can fail. Give the template's full path: from another folder a
relative one fails with `Invalid template path`.

```bash
aws cloudformation deploy --template-file <checkout>/infra/aws/shared.yaml --stack-name ww-shared --capabilities CAPABILITY_NAMED_IAM --parameter-overrides Env=dev EnforceBoundary=true --profile ww-dev --region ap-southeast-6
```

For `ww-prod`, `Env=prod` and `--profile ww-prod`. On an update `deploy` keeps the previous value
of a parameter left out, so leave out `CreateOidcProvider` (`false` deletes the GitHub OIDC provider
where the stack made it) and always pass `EnforceBoundary`, which a stack older than it has no value
for.

Every role the deploy role creates carries the permissions boundary `ww-<env>-function-boundary`
([#498](https://github.com/wildlifeai/ww-website/issues/498), [what it allows](cloud-infrastructure.md#aws)).
With `EnforceBoundary=true` the deploy role creates a role, or adds a policy to one, only with that
boundary, and cannot remove it. An account whose roles do not have it yet takes three deploys:

1. This stack with `EnforceBoundary=false`. It adds the boundary and lets the deploy role set it,
   while still creating and changing roles without it, and removing it, so a failed next run can
   roll back.
2. A `deploy-aws.yml` run, which sets the boundary on the stack's three roles. `list-roles` does not
   return a role's boundary; `get-role` does, for each `ww-<env>-` role that `list-roles` names:
   `aws iam get-role --role-name <role> --query Role.PermissionsBoundary --profile ww-dev`.
3. This stack with `EnforceBoundary=true`.

A new account needs only the command above, because its roles are created with the boundary.

---

## Monitoring

### Health Checks

The API exposes `/health` for automated monitoring:

```bash
# Simple check
curl -f https://<FQDN>/health || echo "API is down"

# Uptime monitoring services (UptimeRobot, Better Uptime, etc.)
# URL: https://<FQDN>/health
# Interval: 60 seconds
# Expected: 200 OK
```

### Structured Logging

All logs are JSON-formatted for easy ingestion into log aggregators:

```json
{
  "event": "request_complete",
  "method": "POST",
  "path": "/api/manifest/generate",
  "status_code": 200,
  "duration_ms": 42.3,
  "request_id": "a1b2c3d4-..."
}
```

### Lambda logs

Each function logs to its own group, kept 30 days (`infra/aws/template.yaml`):
`/aws/lambda/ww-<env>-api` (requests, the tick, job invokes) and `/aws/lambda/ww-<env>-cpu` (CPU
jobs, uploads among them, and the ingest of the REANNZ batch's results).

```bash
aws logs tail /aws/lambda/ww-dev-api --follow --profile ww-dev
aws logs tail /aws/lambda/ww-dev-cpu --since 2h --filter-pattern '"error"' --profile ww-dev
```

### Sentry

For error tracking, set `SENTRY_DSN` to your Sentry project DSN:

```
SENTRY_DSN=https://abc123@o456.ingest.sentry.io/789
```

This automatically captures:
- Unhandled exceptions
- Performance traces (10% sample rate)
- Request context (URL, method, headers)

---

## Scaling

### Wildlife Brain

The Brain has no flag (#563). The embed step runs after the pipeline, wherever the pipeline runs
(the REANNZ batch on AWS), and needs:

| Setting | Why |
|---|---|
| `HF_TOKEN` | `dinov3-vith` weights are gated on HuggingFace. The token's account must have accepted access to `facebook/dinov3-vith16plus-pretrain-lvd1689m` |
| `EMBEDDING_DEVICE=cuda` | The code default is `cpu` |
| `EMBEDDING_DEFAULT_MODEL` unset or `dinov3-vith` | 1280-d vectors; `dinov3-vits` is a different vector space |

A process missing the ML stack, the token or the GPU logs `auto_embed_skipped` with the reason and
writes no `embedding_runs` row; an explicit `POST /api/brain/embed` job fails with that reason.
The embed writes `embedding_runs`, `media_embeddings` and `cluster_assignments` with the service
role, so those tables need ww-backend's service-role grants: a missing grant fails every run with
`permission denied for table embedding_runs` (42501) in `auto_embed_failed`.

---

## Troubleshooting

### Common Issues

**App won't start: `Missing required settings` or a `ValidationError`**

The API refuses to start without `SUPABASE_URL`, `SUPABASE_ANON_KEY` and `SUPABASE_SERVICE_ROLE_KEY`,
and a setting it cannot parse fails validation. List what the functions load with the
[quick audit](#full-pipeline-config-checklist-per-subsystem) and read the cold start in
[`/aws/lambda/ww-<env>-api`](#lambda-logs).

**Jobs stuck in `queued` status**

On AWS, cloud AI and grouping (`BATCH_JOBS` in `backend/app/jobs/dispatch.py`) wait in `queued` for
the cluster's next run, at 12:00 or 17:00 New Zealand time (the scrontab entries that run
`cluster/reannz/ww_cron.sh`), so up to 19 hours is normal. Such a job is stuck only once the alarm
`ww-<env>-batch-queue-stuck` fires, past the stack's `QueueAlarmMinutes` (1,260): then the cron, the
cluster or the lease token needs a look ([REANNZ](cloud-infrastructure.md#reannz)). Every other job
is invoked on `ww-<env>-cpu` at once: find its `job_invoked_lambda` line in the API's log and its run
in the `cpu` function's ([Lambda logs](#lambda-logs)). The age-based reaper (`reap_stale_jobs`,
`backend/app/jobs/store.py`), which the scheduled tick runs on AWS, fails a job that has stopped
reporting.

**Model conversion fails: "Vela command not found"**

The `ethos-u-vela` package needs to be installed in the container. Verify it's in `requirements.txt` and the Docker image was rebuilt.

**Rate limiting is too aggressive**

The limits are per route, in code (`@limiter.limit`); no setting changes them. The
list: [API reference, Rate Limiting](api-reference.md#rate-limiting).

**CORS errors from frontend**

Add your frontend origin to `ALLOWED_ORIGINS`:

```
ALLOWED_ORIGINS=https://wildlifewatcher.ai,http://localhost:5173
```
