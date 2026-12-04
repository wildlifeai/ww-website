# Deployment Guide

How to deploy the Wildlife Watcher V2 platform (backend + frontend) to production.

> **AWS:** dev and production run on AWS, with the GPU work as batches on the REANNZ cluster: the dev site since 2026-11-26, the production site since 2026-11-29 ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). The code defaults still keep the Azure path. The Azure sections below describe production's rollback, kept until step 8 ([cloud-infrastructure.md](cloud-infrastructure.md#azure)). Status, design and the AWS deploy steps: [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md); signing in to AWS: [cloud-infrastructure.md](cloud-infrastructure.md#signing-in-to-aws).

## Table of Contents

- [Environments](#environments)
- [Backend Deployment (Azure Container Apps)](#backend-deployment-azure-container-apps)
- [Frontend Deployment (Cloudflare Pages)](#frontend-deployment-cloudflare-pages)
- [Environment Variables](#environment-variables)
- [Supabase Setup](#supabase-setup)
- [CI/CD Pipeline](#cicd-pipeline)
- [Monitoring](#monitoring)
- [Scaling](#scaling)
- [Troubleshooting](#troubleshooting)

---

## Environments

> **All Azure resources live in one resource group — `WW-AE`, region `australiaeast`.** The old
> `WW-Website` RG was deleted on 2026-06-30. The authoritative inventory of what exists is
> [cloud-infrastructure.md](cloud-infrastructure.md).

| Component | Dev | Production (the staging tier) |
|-----------|-----|-------------------------------|
| **Supabase** | Dev_Wildlife_Watcher ([project refs](cloud-infrastructure.md#supabase)) | Stag_Wildlife_Watcher |
| **Backend** | AWS stack `ww-dev`, the API and CPU jobs on Lambda, GPU batches on REANNZ ([cloud-infrastructure](cloud-infrastructure.md#aws)) | AWS stack `ww-prod` in account `ww-prod`, the same shape, since 2026-11-29; Azure Container App `ww-backend` is the rollback until step 8 |
| **Upload buffer** | S3 bucket `wildlifewatcher-dev-media` | S3 bucket `wildlifewatcher-prod-media` |
| **CamtrapDP export ZIPs** | `exports/` in `wildlifewatcher-dev-media` | `exports/` in `wildlifewatcher-prod-media` |
| **Frontend** | Cloudflare Pages build of `dev` (`dev.ww-website.pages.dev`); no other branch is built, see [Preview Deployments](#preview-deployments) | Cloudflare Pages build of `main` (`wildlifewatcher.ai`, `www.wildlifewatcher.ai`, `ww-website.pages.dev`) |
| **Original archive** | `originals/` in `wildlifewatcher-dev-media`; local dev uses Drive `Data/dev` ([folder IDs](cloud-infrastructure.md#google-drive)) | `originals/` in `wildlifewatcher-prod-media`; Drive `Data/Production` only for photos uploaded before 2026-11-29, read only |

> **Seed data**: The dev Supabase project is seeded with test users, organisations, projects, devices
> and deployments. Counts and credentials are **not** duplicated here —
> `ww-backend/documentation/resources/USER-CREDENTIALS-REFERENCE.md` is canonical for logins and
> `ww-backend/documentation/resources/CLOUD_SEEDING.md` for the seeding workflow. The shared password comes from
> `SEED_USER_PASSWORD` (a GitHub secret, never hardcoded) — see
> [testing-with-seed-users](./testing-with-seed-users.md).

---

## Backend Deployment (Azure Container Apps)

Production's rollback until step 8 ([cloud-infrastructure.md](cloud-infrastructure.md#azure)): a containerised FastAPI application on **Azure Container Apps** (Consumption plan), deployed via **Azure Container Registry (ACR)**.

### Architecture

```
GitHub Actions (CI/CD)
  │
  ├── Build Docker image (backend/Dockerfile, --target api)
  ├── Push to Azure Container Registry (wwregistry.azurecr.io)
  └── Update Azure Container App
        │
        ▼
Azure Container App ("ww-backend", rollback)           ──REDIS_URL set──▶  ARQ GPU worker
  ├── FastAPI API Server (port 8000)                                       ("ww-embedding-worker",
  ├── Job dispatch: ARQ when REDIS_URL is set, else in-process asyncio       --target worker, serverless T4)
  └── Supabase sync for job persistence (api_jobs table)
```

> **Note**: heavy ML work (SpeciesNet, BioCLIP, DINOv3) runs in a **separate ARQ GPU worker**, not in
> the API container, because the lean `--target api` image carries no ML deps. The Azure rollback
> has its worker (serverless T4, scale-to-zero) since 2026-07-26; on AWS, dev's and production's
> GPU work runs as REANNZ batches ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). With `REDIS_URL` unset, `dispatch.py`
> falls back to running jobs in-process.
> Live state: [cloud-infrastructure.md](cloud-infrastructure.md) · how the prod worker was built:
> [prod-worker-provisioning-runbook.md](prod-worker-provisioning-runbook.md).

### Manual Deployment

```bash
# 1. Build the Docker image (--target api: the lean image, no ML deps)
docker build --target api -t wwregistry.azurecr.io/ww-backend:latest -f backend/Dockerfile backend/

# 2. Push to ACR
docker push wwregistry.azurecr.io/ww-backend:latest

# 3. Update the Container App
az containerapp update \
  --name ww-backend \
  --resource-group WW-AE \
  --image wwregistry.azurecr.io/ww-backend:latest
```

### Verify Deployment

```bash
# Get the FQDN
FQDN=$(az containerapp show \
  --name ww-backend \
  --resource-group WW-AE \
  --query "properties.configuration.ingress.fqdn" -o tsv)

# Health check
curl "https://${FQDN}/health"
# → {"status": "ok"}
```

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
   | `VITE_API_BASE_URL` | the production API's base URL, the `ww-prod` stack's `ApiUrl` output (since 2026-11-29); the dev preview takes the `ww-dev` stack's ([cloud-infrastructure.md](cloud-infrastructure.md#aws)). A rollback sets it back to the Azure address and redeploys Pages |

5. Assign custom domain: `wildlifewatcher.ai` (DNS is already on Cloudflare)

### Preview Deployments

Which branches Cloudflare builds is the project's branch control, under **Settings → Builds &
deployments** ([Cloudflare's docs](https://developers.cloudflare.com/pages/configuration/branch-build-controls/)).
On 26 Oct 2026 it built `main` (production) and `dev` (preview,
`https://dev.ww-website.pages.dev`) and nothing else: none of the 32 feature and Dependabot pull
request heads checked, back to June 2026, has a Cloudflare build. Each build reports as a
`Cloudflare Pages` check run on its commit, with the build's own URL
(`https://<id>.ww-website.pages.dev`) and the branch alias in its summary, and creates no GitHub
deployment. Cloudflare never builds a pull request from a fork.

To build every other branch of this repo, and so give each pull request a preview and an E2E run
([`e2e/README.md`](../../e2e/README.md#in-ci)): **Preview branch: Custom branches**, **Include
Preview branches** `*`, **Exclude Preview branches** `dependabot/*`. The cost is builds: dev and
main had 144 pushes, each one built, in the 30 days to 26 Oct 2026, and pull requests outside
Dependabot had 204 `ci.yml` runs in the same days, each one a push Cloudflare would build. The
Free plan allows 500 builds a month, one at a time, so a pull request's build can hold up a dev
build ([limits](https://developers.cloudflare.com/pages/platform/limits/)).

---

## Environment Variables

See [00-GETTING-STARTED.md](../onboarding/00-GETTING-STARTED.md#environment-variables) for the complete variable reference.

**Critical production checklist:**

- [ ] `SUPABASE_SERVICE_ROLE_KEY` is set and kept secret
- [ ] `ALLOWED_ORIGINS` is set to your exact frontend domain(s)
- [ ] `SENTRY_DSN` is set for error tracking
- [ ] `LOG_LEVEL` is `info` (not `debug`)
- [ ] On Azure, `AZURE_STORAGE_CONNECTION_STRING` is set for image buffering and the CamtrapDP export ZIPs (on AWS the stack sets the bucket)
- [ ] On Azure, `GOOGLE_DRIVE_ENABLED` is set to `true` if Drive uploads are needed (AWS archives to S3)

### Azure Container App Environment Variables

Set environment variables on the Container App via Azure CLI:

```bash
az containerapp update \
  --name ww-backend \
  --resource-group WW-AE \
  --set-env-vars \
    SUPABASE_URL=<value> \
    SUPABASE_ANON_KEY=<value> \
    SUPABASE_SERVICE_ROLE_KEY=secretref:supabase-service-key \
    ALLOWED_ORIGINS=https://wildlifewatcher.ai \
    LOG_LEVEL=info
```

> **Tip:** Use `secretref:` prefix for sensitive values. Create secrets first with `az containerapp secret set`.

### Full-pipeline config checklist (per subsystem)

Feature flags and storage default to off or empty in code, so an environment has only what is
set for it: on AWS, one SSM SecureString per variable under `/ww/<env>/`, which both functions load
at a cold start, beside what `infra/aws/template.yaml` sets ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)).
A new environment needs the whole set below or the upload → store → AI → annotate flow silently
no-ops. Each row maps a **symptom you'd see if it's missing** to the vars that fix it. The Azure
rollback's differences are [at the end](#on-the-azure-rollback).

**Core**

| Var | Notes |
|-----|-------|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY` | DB + auth. The API refuses to start without them (`Settings.require_supabase`). |
| `ALLOWED_ORIGINS` | Exact frontend origin(s). |
| `GENERAL_ORG_ID` | Default org for auto-assignment. |

**Original-image storage**: *missing → uploads "complete" but produce no usable media; `GET /api/media/:id/image` answers **404** ("the file path cannot be resolved to a hosted image").*

| Var | Enables |
|-----|---------|
| `OBJECT_STORE_BACKEND`, `ARCHIVE_BACKEND`, `S3_BUCKET` | The upload buffer, the export ZIPs and the originals in the environment's bucket. The template sets them on AWS; nothing in SSM. |
| `SUPABASE_MEDIA_BUCKET` | Supabase Storage bucket for media. |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Reads the `gdrive://` originals uploaded before the move to AWS ([Google Drive](cloud-infrastructure.md#google-drive)). |

**AI pipeline** — *missing → "No animals detected"; no `speciesnet`/`pipeline` log lines:*

| Var | Enables |
|-----|---------|
| `FF_SPECIESNET_ENABLED=true` (+ `SPECIESNET_RUN_MODE`) | SpeciesNet detector+classifier. **Runs in the REANNZ batch, not the API image**; the batch also needs `WORKER_TOKEN_SHA256` and `GPU_IMAGE` ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)). |
| `FF_BIOCLIP_ENABLED`; the Wildlife Brain has no flag (`HF_TOKEN` for the gated DINOv3 weights, `EMBEDDING_*`; the vector store is **pgvector** in Supabase, no `QDRANT_*` vars, Qdrant is removed) | BioCLIP + DINOv3 embeddings / clustering. See [Vector Store](#vector-store--pgvector-supabase) and [Wildlife Brain on a deployed worker](#wildlife-brain-on-a-deployed-worker). |
| `FF_MODEL_TRAINING_ENABLED` (+ `EDGE_IMPULSE_API_KEY`, `EDGE_IMPULSE_PROJECT_ID`) | Species Brain training from the Media page. The job runs on the **worker** when `REDIS_URL` is set, so set all three there as well as on the API; without the credentials the action only exports a dataset ZIP. Keep it off on AWS until training runs on the REANNZ cluster ([#463](https://github.com/wildlifeai/ww-website/issues/463)). |
| `FF_GEMINI_PRESENCE_ENABLED` + `GEMINI_API_KEY` (+ `GEMINI_PRESENCE_MODEL`, `GEMINI_PRESENCE_VARIANT`, `GEMINI_PRESENCE_CONCURRENCY`, `GEMINI_PRESENCE_RESERVE_SECONDS`) | The Gemini presence step, wherever the pipeline runs (the worker on Azure, the `cpu` function's ingest on AWS). `GEMINI_PRESENCE_CONCURRENCY`, default 4, is the calls in flight at once in one step run, each with its own 429 and 5xx backoff; on AWS up to five `cpu` instances run at once, so 4 puts up to 20 calls in flight. 1 is one call at a time. `GEMINI_PRESENCE_RESERVE_SECONDS`, default 120, applies only under a Lambda invocation's deadline: no call or retry starts within it and a call in flight ends by it, leaving the time to the steps after Gemini and the writes, which took about 0.3 s a photo in production's first ingest (29 Nov 2026, no Gemini), 12 s for a 40-photo part; raise it with `BATCH_PART_MAX_PHOTOS` ([#531](https://github.com/wildlifeai/ww-website/issues/531)). |
| `FF_PER_CROP_CLASSIFY_ENABLED` | Per-detection (per-crop) species: one observation per animal, BioCLIP refines each crop. **Requires the GPU** (the REANNZ batch on AWS); default off (collapses per image when off). |
| `BIOCLIP_MIN_SCORE` (default 0.5) | BioCLIP's own floor: a crop it scores below this gets no BioCLIP row, whatever the run's `confidence_threshold`, which is SpeciesNet's box cutoff (#433). A run's `config` can override it as `bioclip_min_score`, and `annotation_runs.config` records the value used. The code default needs no cloud change; to override it, set it on the ARQ worker on Azure, or as `/ww/<env>/BIOCLIP_MIN_SCORE` in SSM on AWS, where the `cpu` function's ingest writes the rows. 0.5 is SpeciesNet's species bar (`SPECIES_CONFIDENCE`), chosen on 27 Nov 2026 ([04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md#per-detection-classification-ff_per_crop_classify_enabled)). |

**Demo account** — *missing → "Try the demo" self-disables (`DEMO_DISABLED`):*

| Var | Notes |
|-----|-------|
| `DEMO_EMAIL`, `DEMO_PASSWORD` | Must match the seeded demo user (`DEMO_PASSWORD` = dev `SEED_USER_PASSWORD`). See [demo-account.md](./demo-account.md). |

**Integrations (optional)**

| Var | Enables |
|-----|---------|
| `FF_INAT_ENABLED` + `INAT_TOKEN_KEY` (the optional OAuth app adds `INAT_CLIENT_ID`, `INAT_CLIENT_SECRET`, `INAT_REDIRECT_URI`) | iNaturalist publish and sync. Steps: [iNaturalist](#inaturalist). |
| `EMAIL_PROVIDER`, `EMAIL_FROM`, `RESEND_API_KEY` / `SENDGRID_API_KEY` | Notification email. |
| `SENTRY_DSN`, `LOG_LEVEL` | Error tracking / log verbosity. |

> **Quick audit** of an environment's parameters (names only, no values):
> ```bash
> aws ssm get-parameters-by-path --path /ww/<env>/ --query "Parameters[].Name" --profile ww-<env>
> ```
> If `FF_SPECIESNET_ENABLED` is absent, that
> subsystem is off regardless of what the UI seems to show. A change reaches the functions at their
> next cold start ([restart them](#aws-and-the-reannz-batch)).

#### On the Azure rollback

Until step 8 ([cloud-infrastructure.md](cloud-infrastructure.md#azure)) the rollback's containers
have only the env set on them. `az containerapp update --set-env-vars` merges (it won't wipe
existing vars); secrets go in as `secretref:`. What differs from the set above:

| Var | Notes |
|-----|-------|
| `REDIS_URL` | **ARQ job queue.** Empty → in-memory fallback (no durable/cross-container jobs). The **worker needs the same value**, and SpeciesNet runs there, so the worker carries the same flags and the GPU. |
| `AZURE_STORAGE_CONNECTION_STRING` (+ `AZURE_STORAGE_CONTAINER_NAME`) | Blob buffering of originals. **This is the one that bites.** The container *name* alone does nothing; without the **connection string** every upload logs `azure_storage_not_configured_for_store` and no media rows are created. It also stores the CamtrapDP export ZIPs (`CAMTRAPDP_EXPORT_CONTAINER`); without it the export answers `FEATURE_DISABLED`. |
| `GOOGLE_DRIVE_ENABLED=true` + `GOOGLE_SERVICE_ACCOUNT_JSON` + `GOOGLE_DRIVE_FOLDER_ID` | Drive archival. **Folder ID alone does nothing**: without `ENABLED` + the service account, queued uploads stay `pending_drive_uploads` and the images never become servable. |

```bash
az containerapp show --name ww-backend -g WW-AE \
  --query "properties.template.containers[0].env[].name" -o tsv | sort
```

### AWS and the REANNZ batch

The settings of the AWS path, checked against `backend/app/config.py` on 2026-11-26. Every default
keeps the Azure path. On AWS the SAM template (`infra/aws/template.yaml`) sets the backends, the bucket
and the function names; every other value, secret or not, is an SSM SecureString under `/ww/<env>/`,
which `backend/app/aws_params.py` loads at each cold start. Status and design:
[2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md).

| Var | Default | On AWS | What |
|---|---|---|---|
| `OBJECT_STORE_BACKEND` | `azure` | `s3` | Where the upload buffer, the export ZIPs and the batch results parts live: `azure` (Blob), `s3`, or `local` (a directory, for dev and tests) |
| `ARCHIVE_BACKEND` | `gdrive` | `s3` | Where the upload job archives originals: Drive (`GOOGLE_DRIVE_*`), or `originals/` in `S3_BUCKET` as `s3://` paths |
| `S3_BUCKET`, `S3_REGION` | empty | the stack's bucket and region | The bucket of both `s3` backends, and the only bucket `s3://` originals are read from, so an Azure API that serves them sets it too; an empty region is the SDK's default |
| `S3_PRESIGN_GET_SECONDS` | 300 | | Lifetime of a presigned GET handed to a browser or the cluster, 30 to 3,600 |
| `EXPORT_LINK_SECRET` | empty | SSM | HMAC key of the export download route ([API reference](api-reference.md#camtrapdp-export)) on `s3`. Empty, an export link is a plain presigned GET, which dies with the Lambda role's session |
| `LOCAL_OBJECT_STORE_DIR` | empty, `<system temp>/ww_objects` | | The `local` backend's directory |
| `WORKER_BACKEND` | `local` | `lambda` | `local`: ARQ when `REDIS_URL` is set, else in-process. `lambda`: the jobs in `BATCH_JOBS` (`backend/app/jobs/dispatch.py`) wait in `api_jobs` for the REANNZ batch, and every other job goes to `CPU_FUNCTION_NAME` |
| `CPU_FUNCTION_NAME` | empty, the job runs in-process | `ww-<env>-cpu` | The Lambda function for CPU jobs |
| `WORKER_TOKEN_SHA256` | empty, `/api/worker/*` answers 404 | SSM | Hex SHA-256 of the cluster's lease token |
| `WORKER_DB_TIMEOUT_SECONDS` | 10, at most 14 | | How long a Supabase call made for `/api/worker/*` waits, so the route answers "ask again" inside API Gateway's 30 s even through two stalled calls ([#628](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) |
| `GPU_IMAGE` | empty | SSM, written by `deploy-aws.yml` | The GPU image (`ghcr.io/...:tree-<12 hex>`, [tag](cloud-infrastructure.md#reannz)) that `GET /api/worker/pending` tells the cluster to run |
| `BATCH_MIN_PHOTOS`, `BATCH_MAX_WAIT_MINUTES` | 100, 60 | `BATCH_MAX_WAIT_MINUTES` 0 in SSM (dev and prod since 2026-11-29), so each check takes whatever waits | The submit gate: the cluster is asked to run once this many photos wait, or once the oldest batch job is this old |
| `BATCH_CRON_INTERVAL_MINUTES` | 240 | 1140 in SSM, the 17:00 to 12:00 gap between the cluster's runs (2026-11-29) | The longest gap between the cluster's scheduled checks (its scrontab); must match it (`cluster/reannz/ww_cron.sh`). Added to the gate's wait for the wait the website states with no schedule ([`batch_wait`](api-reference.md#jobs-async)) |
| `BATCH_CRON_UTC_TIMES` | `04:00,23:00` | not set, the default is the scrontab's (12:00 and 17:00 NZ daylight time) | When the cluster's scheduled checks run, UTC; must match its scrontab. The website counts down to the next one a waiting job qualifies for (`next_run_at`); empty, it states the usual wait instead |
| `BATCH_MAX_QUEUE_HOURS` | 24 | 48 in SSM, so one missed run fails no job | How long the reaper spares a queued batch job |
| `BATCH_LEASE_MINUTES`, `BATCH_MAX_ATTEMPTS` | 30, 2 | | A lease with no heartbeat for this long is requeued; leases a job may lose before it fails, and tries each results part's ingest gets before the job fails ([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) |
| `BATCH_LEASE_MAX_PHOTOS`, `BATCH_PART_MAX_PHOTOS` | 2,000, 40 | | Photos per lease (of the jobs that fit before the GPU job's deadline, [#619](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)) and per results part. One `cpu` call of at most 15 minutes ingests a part; with Gemini presence a photo takes up to 12 s (26 Nov 2026 on dev), so 40 leaves room for its retry waits, and the Gemini step stops `GEMINI_PRESENCE_RESERVE_SECONDS` before the call's end ([#531](https://github.com/wildlifeai/ww-website/issues/531)) |
| `CPU_FUNCTION_TIMEOUT_SECONDS`, `CPU_EVENT_MAX_AGE_SECONDS` | 900, 21,600 | set by the template from its `CpuTimeoutSeconds` and `CpuEventMaxAgeSeconds` parameters, which also set the `cpu` function's Timeout and `MaximumEventAgeInSeconds` | The tick queues a results part's ingest again only once its try is over for certain: started longer ago than the Timeout plus the part lock's TTL, or never started with an event older than the age the async queue keeps one ([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)). Not SSM parameters: the template's environment value wins over one there |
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

Publishing photos to a person's own iNaturalist account, and the badge sync (#123). Off everywhere
until `FF_INAT_ENABLED` is set; switch it on in dev first. What publish and sync do:
[inaturalist-integration](../development%20reports/inaturalist-integration.md).

A person connects by pasting their personal API token from
<https://www.inaturalist.org/users/api_token> into Toolkit, *Connect* (`POST /api/inat/token`). That
is the normal way and needs no iNaturalist app. The token lasts about 24 hours; then the account
shows as not connected and the person pastes a new one. Signing in through an iNaturalist OAuth app
is an optional second path ([below](#optional-an-oauth-app)).

**1. Set the parameters in `/ww/<env>/`.** Publish runs in API requests, in rounds that each end
inside the request time limit, and the sync, `sync_inat_job`, runs on the `cpu` function; both
functions read the same parameters.

| Var | Value |
|---|---|
| `FF_INAT_ENABLED` | `true` |
| `INAT_TOKEN_KEY` | any random value of 32 characters or more, kept secret: a container secret (`secretref:`) on Azure, the SSM SecureString `/ww/<env>/INAT_TOKEN_KEY` on AWS. It encrypts every stored token: missing or shorter than 32 characters, the routes that connect or use an account answer `503` with the reason, and changing it disconnects everyone. While it is unset, `INAT_CLIENT_SECRET` keys the tokens in its place (`config.py::Settings.inat_token_key_name`); to move such a server to `INAT_TOKEN_KEY` without disconnecting anyone, give it the same value |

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
   progress and then the counts, and the badge follows the quality grade. No identification
   comes back ([what happens today](../development%20reports/inaturalist-integration.md#what-happens-today-checked-25-oct-2026-123)).
6. Delete the test observations on iNaturalist.

Before production, check the three tables exist there (read-only):
`select to_regclass('public.inat_observations'), to_regclass('public.inat_observation_media'), to_regclass('public.inat_tokens');`
They exist on dev (checked 25 Oct 2026).

#### Optional: an OAuth app

`GET /api/inat/auth` and its callback sign a person in through an iNaturalist OAuth app instead.
The website has no button for it: Settings, Integrations links to the Toolkit paste box (26 Nov
2026). Without `INAT_CLIENT_ID` the route answers `500 INAT_CLIENT_ID not configured`; the startup
log does not report a missing app, only a redirect URI that is wrong for one.

**Register one app per environment** at <https://www.inaturalist.org/oauth/applications/new>, signed
in as the iNaturalist account that will own it, confidential if the form asks. Its redirect URI is
the API's `/api/inat/callback`, not the site, and `INAT_REDIRECT_URI` must be the same string:

| Environment | Redirect URI and `INAT_REDIRECT_URI` |
|---|---|
| production (`ww-prod`, wildlifewatcher.ai) | none: OAuth is not set up in production and cannot work on Lambda ([#562](https://github.com/wildlifeai/ww-website/issues/562)). iNaturalist is off there; it would use the pasted token (#123) |
| local | `http://localhost:8000/api/inat/callback` |

**Dev has no OAuth app.** `/ww/dev/` holds `FF_INAT_ENABLED` and `INAT_TOKEN_KEY` (2026-11-26), which
the pasted token needs, but no `INAT_CLIENT_ID`. An app for dev would take the AWS dev API's
`/api/inat/callback` as its redirect URI, but the sign-in cannot work on Lambda (the limit below).

The code default, `https://wildlifewatcher.ai/inat/callback`, is the site, where no page handles the
callback, so set the variable everywhere. After the callback the API sends the browser to the first
`ALLOWED_ORIGINS` entry plus `/toolkit?inat=connected`, so on dev that entry must be the dev site.

**Add its three settings**, in `.env` for a local backend, or in `/ww/<env>/` as in step 1:
`INAT_CLIENT_ID` (the app's ID), `INAT_CLIENT_SECRET` (the app's secret; with `INAT_TOKEN_KEY` set it
keys no stored token) and `INAT_REDIRECT_URI` (from the table above).

**Test**: signed in, call `GET /api/inat/auth` and open its `authorization_url`: iNaturalist asks
to authorise, then Toolkit shows *Connected as* your login.

> **Known limit:** the OAuth state lives in the memory of the API replica that started the sign-in
> (`routers/inaturalist.py::_pending_oauth`). A callback that reaches another replica, or one that
> restarted, answers `400 Invalid or expired OAuth state`. On AWS, where dev and production run,
> each Lambda instance has its own memory, so the sign-in fails there
> ([#562](https://github.com/wildlifeai/ww-website/issues/562)). Connecting with a pasted token
> does not use it.

---

## Supabase Setup

The backend expects these Supabase resources:

### Storage Buckets

| Bucket | Purpose | Public |
|--------|---------|--------|
| `firmware` | Config firmware, manifest results | Yes (mobile app downloads) |
| `ai-models` | Compiled models — `{fw_id}V{ver}.TFL` + `.TXT` stored as **independent blobs, no ZIP** ([ai-model-pipeline](./ai-model-pipeline.md#storage-architecture)) | No (signed URLs) |
| `media-renditions` | Thumbnails / previews / animal crops (`SUPABASE_MEDIA_BUCKET`) — the Annotations grid reads these instead of hitting Google Drive | **Yes** |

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
> production, it runs as REANNZ batches ([AWS and the REANNZ batch](#aws-and-the-reannz-batch)), on
> the Azure rollback on the ARQ GPU worker (see [Scaling](#scaling)); locally it is the `gpu` profile's
> `embedding-worker` in `docker-compose.yml`, which gets jobs only when the API has `REDIS_URL` set.

---

## CI/CD Pipeline

### Backend: GitHub Actions → ACR → Azure Container App

The workflow `.github/workflows/deploy-backend.yml` deployed production to Azure until 2026-11-29.
It is disabled since (`gh workflow disable`), so a push to `main` no longer rolls Azure, and
enabling it is the first rollback step ([cloud-infrastructure.md](cloud-infrastructure.md#azure)).
Enabled, it triggers on pushes to `main`
that touch what the images are built from: `backend/app/`, `backend/requirements*.txt`, `backend/Dockerfile`,
`backend/.dockerignore` or the workflow itself. A frontend, docs or test push does not rebuild or
redeploy anything; `workflow_dispatch` forces a run. The filter exists because every push used to
rebuild the worker image in the registry, about 12 minutes of paid build time each (NZ$34 in
October 2026).

| Branch | Target Container Apps | Image Tag |
|--------|---------------------|-----------|
| `main` | `ww-backend` + `ww-embedding-worker` | `latest` + `<sha>` |

Dev and production deploy to AWS: [`deploy-aws.yml`](#aws-deploy-awsyml).

### Required GitHub Secrets

| Secret | Description |
|--------|-------------|
| `ACR_LOGIN_SERVER` | Azure Container Registry login server |
| `ACR_USERNAME` | ACR admin username |
| `ACR_PASSWORD` | ACR admin password |
| `AZURE_CREDENTIALS` | Azure service principal JSON (for `az login`) |
| `DEMO_EMAIL`, `DEMO_PASSWORD` | Set on the API at each deploy, for *Try the demo* ([demo-account.md](demo-account.md)) |
| `HF_TOKEN` | Synced to the worker's `hf-token` secret for the gated DINOv3 weights; the workflow warns when it is missing |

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

### Azure Container App logs (the rollback)

```bash
# View recent logs
az containerapp logs show \
  --name ww-backend \
  --resource-group WW-AE \
  --type console \
  --follow

# View system logs (crashes, restarts)
az containerapp logs show \
  --name ww-backend \
  --resource-group WW-AE \
  --type system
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

### Azure Container Apps

> `min-replicas` for the API is **set by [`deploy-backend.yml`](../../.github/workflows/deploy-backend.yml)
> on every deploy** (1). A manual `az containerapp update --min-replicas …` is overwritten by the next
> deploy, so change the workflow's *Determine target* step instead.

| Setting | `ww-backend` (the rollback) |
|---------|-----------------------------|
| `min-replicas` | 1 (keeps the public demo button warm) |
| `max-replicas` | see [cloud-infrastructure.md](cloud-infrastructure.md#azure) |
| CPU | 0.5 vCPU |
| Memory | 1 Gi |

```bash
# Scale staging
az containerapp update \
  --name ww-backend \
  --resource-group WW-AE \
  --min-replicas 1 \
  --max-replicas 3 \
  --cpu 0.5 \
  --memory 1.0Gi
```

### GPU Worker + Scale-to-Zero (the ML worker)

Heavy ML (SpeciesNet detect, BioCLIP classify, DINOv3 embeddings) runs in a **separate ARQ worker** on
a serverless T4 GPU that scales to zero when idle. The API keeps the lean `--target api` image. The seam:

- [`dispatch.py`](../../backend/app/jobs/dispatch.py): `REDIS_URL` set → `enqueue_job` pushes to Redis and the worker runs the job; empty → in-process. The lean API image never imports torch/SpeciesNet.
- Dockerfile **`worker`** target bundles `requirements-ml.txt` (torch, transformers, hdbscan, umap, speciesnet); its CMD is `arq app.jobs.worker.WorkerSettings`.
- [`worker.py`](../../backend/app/jobs/worker.py) auto-registers every function in `definitions.JOBS` — including `annotate_deployments_job`, the offload target the upload flow enqueues when `REDIS_URL` is set.
- Job status is mirrored to Supabase `api_jobs`, so the API's `/api/jobs/{id}` polling works regardless of which process ran the job (cross-process by design).

**The provisioning commands are deliberately not repeated here.** Three docs own this, and keeping a
fourth copy is what let this section drift out of date:

| What you need | Doc |
|---|---|
| **What exists today**, resource by resource, with the live gotchas | [cloud-infrastructure.md](cloud-infrastructure.md#azure) |
| **How to stand up the production worker**, step by step | [prod-worker-provisioning-runbook.md](prod-worker-provisioning-runbook.md) |
| **Why it is shaped this way** (design history, batching, retries, DLQ) | [gpu-worker-infra-spec.md](../development%20reports/gpu-worker-infra-spec.md) |

Three facts differ from the obvious guess, so check them before you touch anything:

- **Redis is a Container App, not Azure Cache for Redis.** `ww-redis` runs `redis:7-alpine` with
  internal TCP ingress on 6379. Reach it app-to-app by **short name**, `redis://ww-redis:6379`;
  the `.internal.*` FQDN times out for TCP.
- **The worker does not scale on Redis.** The ACA KEDA operator cannot reach that internal Redis, so
  scaling uses a **KEDA PostgreSQL scaler** querying `api_jobs` on the matching Supabase project, over
  the **shared Session pooler on :5432** (Transaction pooling rejects the scaler's prepared statements
  with `42P05`). The `ww:gpu:pending` list marker in `dispatch.py`/`worker.py` is inert here — it was
  written for a Redis-scaler design that ACA networking ruled out.
- **Never set the scale rule with `az containerapp update --scale-rule-metadata`.** The CLI silently
  drops metadata values containing spaces (i.e. the SQL), leaving `query` empty — with `min=0` the
  worker then never wakes and uploads queue forever. Use the Portal or a full `--yaml`.

| Component | Azure resource | Replicas | Rough cost |
|-----------|----------------|----------|-----------|
| API | Container App, CPU, **`api`** image | min 1 | ~$15–40/mo |
| Queue | Container App running `redis:7-alpine` (internal) | min 1 | negligible |
| GPU worker | Container App on the **`gpu-t4`** profile, **`worker`** image, 4 vCPU / **16 Gi** | **min 0** | GPU per-second while processing, ≈$0 idle |
| Vectors | **pgvector** in Supabase — reuses the existing DB, no separate vector service | — | $0 |

> **Vector-store env:** pgvector needs none — it reuses the Supabase connection. There are no
> `QDRANT_*` vars ([Vector Store](#vector-store--pgvector-supabase)).

Setting `REDIS_URL` on the API is the single switch that flips dispatch from in-process to ARQ offload,
so **the worker must already be consuming the queue before you set it**, or jobs queue unprocessed.

### Wildlife Brain on a deployed worker

The Brain has no flag (#563). The embed step runs on the worker, after the pipeline, and needs
(check with `az containerapp show -n <app> -g WW-AE --query "properties.template.containers[0].env"`):

| Setting | Why |
|---|---|
| `HF_TOKEN` (`secretref:hf-token`) | `dinov3-vith` weights are gated on HuggingFace. The token's account must have accepted access to `facebook/dinov3-vith16plus-pretrain-lvd1689m`. `deploy-backend.yml` syncs the secret from the `HF_TOKEN` GitHub secret and warns when it is missing |
| `EMBEDDING_DEVICE=cuda` | The code default is `cpu`; the `gpu-t4` worker sets `cuda` |
| `EMBEDDING_DEFAULT_MODEL` unset or `dinov3-vith` | 1280-d vectors; `dinov3-vits` is a different vector space |
| `--memory 16Gi` | ViT-H loads next to SpeciesNet and BioCLIP |

A worker missing the ML stack, the token or the GPU logs `auto_embed_skipped` with the reason and
writes no `embedding_runs` row; an explicit `POST /api/brain/embed` job fails with that reason.
The embed writes `embedding_runs`, `media_embeddings` and `cluster_assignments` with the service
role, so those tables need ww-backend's service-role grants: a missing grant fails every run with
`permission denied for table embedding_runs` (42501) in `auto_embed_failed`. Change a worker variable
with `az containerapp revision copy -n <worker> -g WW-AE --set-env-vars ...`, never `update` (it has
blanked the KEDA query), then run the runbook's
[verification](prod-worker-provisioning-runbook.md#verification).

**Run time and cost per deployment.** Only photos with an animal crop are embedded, so count
`media_assets.animal_crop_url` for the deployment, not its photos. Then:

```text
embed seconds = t_load + crops x seconds_per_frame
cost          = embed seconds x the gpu-t4 per-second rate
```

`seconds_per_frame` and `duration_seconds` are on the worker's `auto_embed_complete` log line
(#171). `t_load` is the weights download and load on a fresh replica: the worker scales to zero, so
a cold run pays it again. Neither is measured on the T4 yet, nor is the per-second rate (the
[evidence pipeline report](../development%20reports/2026-09_evidence-pipeline-architecture/README.md)
lists it as unknown). Measure one deployment with a known crop count on staging and take the rate
from Cost Management for that hour. The `POST /api/brain/reprocess/all` dry run uses placeholder
constants (75 ms per image, US$3 an hour in `embedding_lifecycle.py`), not measurements. The
[GCP pilot report §6.2](../development%20reports/_archive/2026-09_gcp-pilot-and-migration/README.md#62-the-worker-cost-per-photo)
has the same method worked through for the whole pipeline.

### Verifying the split works

1. Trigger an AI run (upload, or `POST /api/brain/reprocess/deployment/{id}`). API logs should show **`job_enqueued_arq`** (not `job_enqueued_local`).
2. `az containerapp replica list --name ww-embedding-worker -g WW-AE` shows the worker scaling **0 → 1**.
3. Worker logs show `arq_worker_startup` then `auto_embed_complete` with a cluster count.
4. Annotations → **Group → Cluster (embeddings)** populates; the worker scales back to **0** when idle.

> Status polling already works cross-process: the Supabase `api_jobs` mirror means the API reports progress on jobs the worker ran, and the age-based reaper (`reap_stale_jobs`) fails a job that stops reporting. No extra wiring needed.

---

## Troubleshooting

### Common Issues

**App won't start: `Missing required settings` or a `ValidationError`**

The API refuses to start without `SUPABASE_URL`, `SUPABASE_ANON_KEY` and `SUPABASE_SERVICE_ROLE_KEY`,
and a setting it cannot parse fails validation. List what the functions load with the
[quick audit](#full-pipeline-config-checklist-per-subsystem) and read the cold start in
[`/aws/lambda/ww-<env>-api`](#lambda-logs); on the Azure rollback,
`az containerapp show --name ww-backend --resource-group WW-AE --query "properties.template.containers[0].env"`.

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

On the Azure rollback, with `REDIS_URL` set, jobs outside `IN_PROCESS_JOBS`
([03-DATA-AND-SYNC](../onboarding/03-DATA-AND-SYNC.md#async-job-system)) go to the ARQ worker, and a
job stuck in `queued` usually means the worker isn't running or KEDA never woke it (see
[GPU Worker](#gpu-worker--scale-to-zero-the-ml-worker)); the restarts are in its
[system log](#azure-container-app-logs-the-rollback).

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
