# AWS and REANNZ migration, approach B

> **Status:** 🔧 Active, 2026-11-29: the dev site runs on AWS, with its AI runs as batches on the REANNZ cluster under Spyfish's `wildlife03546` (step 3, done 2026-11-26). Production moves to AWS on 2026-11-29 in one window with ww-backend's promotion and the website's release ([checklist](#production-checklist-steps-5-and-6)), with Azure production kept as the rollback for two weeks. Approach B is in `dev` ([pull request #442](https://github.com/wildlifeai/ww-website/pull/442), merged 2026-11-20) behind settings whose defaults keep the Azure path. Still to do on AWS dev: the export with originals ([#493](https://github.com/wildlifeai/ww-website/issues/493)), the next-day export link ([#462](https://github.com/wildlifeai/ww-website/issues/462)), the GBF report timing ([#456](https://github.com/wildlifeai/ww-website/issues/456)) and the deploy role's steps ([#468](https://github.com/wildlifeai/ww-website/issues/468)).

The design is [approach-b.md](approach-b.md), the proposal ranked first on 31 October 2026. The estate it replaces is [cloud-infrastructure.md](../../resources/cloud-infrastructure.md); the Google Cloud plan it supersedes is [2026-09_gcp-pilot-and-migration](../_archive/2026-09_gcp-pilot-and-migration/README.md).

## What the branch implements

| Slice | What | Switched on by | Main files |
|---|---|---|---|
| 1 Storage seam | One object store over Azure Blob (delegates to `azure_storage.py`), S3 and a local directory; `s3://` originals read and served by a 5-minute redirect; export ZIPs; an S3 archive in place of Drive | `OBJECT_STORE_BACKEND`, `ARCHIVE_BACKEND` | `backend/app/services/object_store.py`, `backend/app/domain/media_resolver.py`, `backend/app/routers/media.py` |
| 2 Batch queue | GPU jobs wait in `api_jobs` with a dispatch record; the reaper spares them, requeues an expired lease once and queues again a results ingest that stopped; lease endpoints for the cluster | `WORKER_BACKEND=lambda`, `WORKER_TOKEN_SHA256` | `backend/app/jobs/dispatch.py`, `backend/app/jobs/store.py`, `backend/app/domain/batch_lease.py`, `backend/app/routers/worker.py` |
| 3 Inference split | The cluster runs only the models and writes results parts; ingest runs the existing pipeline steps with precomputed answers behind the three service getters | a lease | `backend/app/jobs/batch_infer.py`, `backend/app/services/inference_cache.py`, `backend/app/jobs/ingest.py` |
| 4 Lambda packaging | SSM bootstrap, `/events` for job invokes and the tick, sync flush before each response, the five in-process call sites through `enqueue_job`, `lambda` and `gpu` image targets, SAM templates, a manual deploy workflow | `WW_LAMBDA_ROLE`, `WW_SSM_PREFIX` (set by the template) | `backend/app/aws_params.py`, `backend/app/lambda_events.py`, `infra/aws/template.yaml`, `infra/aws/shared.yaml`, `.github/workflows/deploy-aws.yml` |
| 5 Uploads through S3 | Presigned POSTs to `incoming/<user>/`; the three upload endpoints take keys or multipart; the browser presigns only when the API says so | `OBJECT_STORE_BACKEND=s3` | `backend/app/routers/uploads.py`, `backend/app/services/incoming.py`, `frontend/src/lib/objectStoreUpload.ts` |
| 6 Cluster and docs | Cluster cron (a scron job), GPU job, image pull job; a local `batch-infer` service in the compose `gpu` profile; this report | the scrontab | `cluster/reannz/ww_cron.sh`, `cluster/reannz/ww_infer.sl`, `cluster/reannz/ww_pull.sl`, `docker-compose.yml` |

## Settings

Every setting, its default and its value on AWS: [deployment-guide.md, AWS and the REANNZ batch](../../resources/deployment-guide.md#aws-and-the-reannz-batch). On AWS the stack sets the backends, bucket and function names; every other value, secret or not, is an SSM parameter under `/ww/<env>/`.

## Contracts

**Lease routes** (`/api/worker/*`, bearer lease token, not in the OpenAPI document):

| Route | Body | Answer |
|---|---|---|
| `GET /pending` | | `jobs`, `photos` (upper bound), `oldest_minutes`, `submit`, `image`, `time_limit_minutes`, `contract` |
| `POST /lease` | `max_photos`, `slurm_job_id`, `paged` | the manifest, or `{"lease_id": null}` |
| `GET /lease/{id}/items/{job}` | `offset`, `limit` (query, at most 1,000) | a paged job's photos from `offset`, URLs signed now; the page ends between two bursts, so it can be shorter than `limit` with more to come |
| `POST /lease/{id}/heartbeat` | `done`, `total` | `cancel`, `expires_at` |
| `POST /lease/{id}/part` | `job_id`, `part` | `method`, `url` (S3) or `path` (the API), `headers` |
| `PUT /lease/{id}/part/{job}/{n}` | gzipped part | for the azure and local backends |
| `POST /lease/{id}/part/complete` | `job_id`, `part` | starts `ingest_results_part_job` |
| `POST /lease/{id}/done` | `jobs: [{job_id, parts_total, failed_media}]` | releases the lease, starts `finalize_batch_job` per job |
| `GET /lease/{id}/media/{media_id}?crop=` | | one original or hero crop through the SSRF-guarded resolver; a 307 to a presigned copy when it is too large to answer |

**Manifest**: `lease_id`, `contract`, `expires_at`, `heartbeat_seconds`, `part_max_photos`, and per job `job_id`, `kind` (`annotate` or `embed`), `models` (`speciesnet`, `bioclip`, or `dinov3` with the model name), `config` (threshold, SpeciesNet cutoffs, `per_detection`, BioCLIP rank and labels), `items` (`media_id`, `deployment_id`, and `url` for S3 or a public rendition, else `path`), or in a paged lease `items_total`, the photos then read page by page.

**Part edges** ([#531](https://github.com/wildlifeai/ww-website/issues/531), `backend/app/domain/batch_lease.py`): evidence fusion groups bursts within one part's photos at ingest, so the API, which has the timestamps and sequence tags, sets the edges. An annotate job's photos are leased burst by burst (`group_bursts` with the run's `burst_gap_seconds`, bursts in the order of their first photo), and each items page the cluster asks for, one part's worth, ends before the first photo of a burst it would cut. The cluster already reads the next page from where the last one ended, so the GPU image needs no rebuild and the contract stays 1. A burst longer than a part is still cut at the part size (logged as `batch_part_splits_burst`), and a lease taken with the photos inline (an image from before paging) is cut by count as before.

**Results part** (`backend/app/services/inference_cache.py`, contract 1): gzipped JSON lines. Header: `contract`, `lease_id`, `job_id`, `part`, `kind`, `image`, `slurm_job_id`, `bioclip_labels`, `bioclip_rank`, `embedding_model`. Record per photo: `media_id`, `deployment_id`, then `speciesnet` (the `ImagePrediction` fields), `bioclip` (`bbox` or null for a whole frame, name, score, rank), `dinov3` (the vector), or `error`.

**Keys**: `originals/{project}/{deployment}/{file_hash}.jpg`, `incoming/{user}/{upload}/{n}-{name}`, `buffer/...`, `exports/{job}.zip`, `results/{lease}/{job}/part-NNNN.jsonl.gz` with `.attempt`, `.ingested`, `_done.json` and `_finalized` markers. Lifecycle in `infra/aws/template.yaml`.

**`api_jobs.job_data`** (jsonb, no schema change): `dispatch` (`backend: batch`, `name`, `kind`, `args`, `kwargs`, `queued_at`, `not_before`, `attempts`) and, once leased, `lease` (`id`, `leased_at`, `slurm_job_id`). The lease itself is a `services/locks.py` lease row named `batch-lease:<id>`.

**Lambda events** (`POST /events` through the Web Adapter): `{"ww-job": name, "args", "kwargs"}` or with `payload_key` over 200 KB, on the `cpu` function only; `{"ww-tick": true}` from EventBridge Scheduler: reaper plus one Embedded Metric Format line (`WildlifeWatcher/BatchOldestQueuedMinutes`).

**Ingest retries** ([#531](https://github.com/wildlifeai/ww-website/issues/531), `backend/app/jobs/ingest.py`): the cluster's `done` releases the lease before its last parts are ingested, so for a job with a released lease the reaper reads the parts' markers instead of applying its 60-minute rule. Each ingest try writes the part's `.attempt` marker (try number, started or stopped). A part without `.ingested` whose try started over 17 minutes ago (the `cpu` function's 15-minute timeout plus a margin) or stopped on an error is queued again, the new try counted, until it has had `BATCH_MAX_ATTEMPTS` tries; a part with no try yet waits as long from `done` (`_done.json` `finished_at`) for a free `cpu` instance. A part out of tries fails the job, "the GPU results could not be written", once no other part's ingest runs. A part that can never be written (missing, another lease's or contract's) fails the job at once. A per-part lock makes a second ingest of a running part a no-op, so a dead-letter redrive is harmless but no longer needed.

## Where the build departs from approach-b.md

| approach-b.md | Built | Why |
|---|---|---|
| A results part's S3 ObjectCreated event invokes ingest | The cluster's `POST /part/complete` starts ingest | Works on every backend, so the batch can be tried with the API still on Azure; no bucket notification; a part of an expired lease is not ingested by surprise |
| Three functions, a separate ingest function | Two, `api` and `cpu`; ingest is a CPU job | The `cpu` function's reserved concurrency (5) is the Supabase guard either way |
| DINOv3 vectors in the annotate pass, matched to the hero crop by box | A follow-up `embed_deployments_job` batch after the annotate job finishes | The hero crop exists only after ingest writes it; the embed lease ships those exact bytes. Costs one more lease, in the same or the next window |
| Five lease endpoints | Nine routes (above) | A part PUT for non-S3 backends and a media route, so `gdrive://` originals reach the cluster without a raw URL or a credential |
| Lease state in `job_data` | A lease row in `services/locks.py` plus marker objects | A process with a stale memory copy of a job (the job store is memory-first) could overwrite `job_data` fields; rows and markers it never writes |
| `results/{env}/...` | `results/{lease}/{job}/...` | One bucket per environment already |
| `originals/{org}/{project}/{deployment}/{sha256}` | `originals/{project}/{deployment}/{file_hash}.jpg` | The upload payload carries no organisation; `file_hash` is `google_drive.compute_file_hash` (bytes and deployment id), the existing dedup key |
| Incremental embedding | Not built | Not needed for correctness: an embed lease sends all the deployment's crops, as `embed_and_cluster_deployment` re-embeds them today. Ingest no longer downloads the crops |
| HMAC export link | Built after the branch ([pull request #490](https://github.com/wildlifeai/ww-website/pull/490)): `GET /api/exports/camtrapdp/{job_id}/download`, a 307 to a fresh presigned GET, once `EXPORT_LINK_SECRET` is set; a plain presigned GET until then | A presigned GET dies with the Lambda role's session; see "Left" for the steps on AWS |
| Training as a tick-driven state machine | Not built | See "Left" |
| Accounts not specified | One AWS account per environment (`ww-dev`, later `ww-prod`) in wildlife.ai's organization; `ww-shared` deploys in each, its role trusting only that account's GitHub environment (parameter `Env`, `dev` or `prod`; `prod` deploys from the `staging` environment) | A dev mistake cannot reach prod, and the management account holds no workloads |
| Compose `gpu` profile replaces Redis and the ARQ worker | `batch-infer` added to the `gpu` profile, inert without `WW_WORKER_TOKEN` | The Azure path stays until teardown |
| The `api` function on a Function URL with response streaming | An API Gateway HTTP API (`$default` route to the `api` function), the Web Adapter in buffered mode | Function URLs do not exist in `ap-southeast-6` (found at the first deploy, 2026-11-20; Victor chose this over a REST API or a Sydney API). A request must finish in 30 s and a response stay under 6 MB; the routes that cannot are under "Left" |
| Renditions stay on Supabase's CDN, no CloudFront | Kept (Victor, 2026-11-26): thumbnails, previews and animal crops stay in Supabase Storage's public `media-renditions` bucket on every backend, AWS included. The Supabase projects move to the Pro plan (100 GB of storage, 250 GB of egress a month) when usage nears the Free plan's 1 GB of storage or 5 GB of egress a month. Moving them to S3 behind CloudFront is not planned; [#388](https://github.com/wildlifeai/ww-website/issues/388) (to Azure Blob) and [ww-backend#352](https://github.com/wildlifeai/ww-backend/issues/352) (remove the bucket) are closed as not planned | CloudFront would add a bill line without removing a risk ([approach-b.md](approach-b.md), "No CloudFront, no API Gateway") |
| A budget in the environment stack | One organization-wide budget, `wildlife-ai-monthly`, set by hand in the management account ([cloud-infrastructure.md](../../resources/cloud-infrastructure.md#how-to-keep-aws-clean)) | CloudFormation in `ap-southeast-6` has no `AWS::Budgets::Budget`, and a member account cannot create budgets until the payer account enables them |

On the hero-crop BioCLIP path (`FF_PER_CROP_CLASSIFY_ENABLED` off) a Gemini box that outranks every SpeciesNet box gives a hero the cluster did not crop; that photo gets no BioCLIP row and the part counts a miss. The per-crop path, on in production, matches exactly (parity tests).

## Left, not in this branch

| Item | Effect until done | Where |
|---|---|---|
| Export link that outlives the Lambda role session: the HMAC route is in `dev` ([pull request #490](https://github.com/wildlifeai/ww-website/pull/490)) and `/ww/dev/EXPORT_LINK_SECRET` is set (2026-11-26); a link is still to be opened again the next day on AWS dev | Not yet shown that an emailed export link still opens a day later on AWS | `backend/app/routers/exports.py`; [#462](https://github.com/wildlifeai/ww-website/issues/462) |
| An export with originals on AWS dev, now that the export reads `s3://` originals (PR #494, in `dev`) | Not yet checked on AWS: the photos uploaded there should be in the ZIP | [#493](https://github.com/wildlifeai/ww-website/issues/493) |
| `GET /api/reports/gbf` on AWS dev for a multi-year, multi-project selection, now that the database counts the photos: the route calls [ww-backend#362](https://github.com/wildlifeai/ww-backend/issues/362)'s `gbf_report_counts` as the caller instead of reading every photo of the period | Not yet timed on AWS: cloud dev has no photos to time it against, and the local measure is 3.6 s for 294,000 photos ([ww-backend pull request #382](https://github.com/wildlifeai/ww-backend/pull/382)). The function reaches the production database only when ww-backend promotes `dev`, so the website's release of the route waits for it | `backend/app/domain/gbf_report.py`; [#456](https://github.com/wildlifeai/ww-website/issues/456) |
| `train_species_brain_job` as a batch job on the REANNZ cluster, where training is planned (camera models, per-project species models, larger fine-tunes on an A100; 2026-11-20) | Can exceed the 15-minute limit on the `cpu` function; keep `FF_MODEL_TRAINING_ENABLED` off on AWS | `backend/app/jobs/definitions.py`, `backend/app/jobs/dispatch.py`; [#463](https://github.com/wildlifeai/ww-website/issues/463) |
| `reprocess_project_job` and `reprocess_all_job` fanned out to per-deployment embed batches | On AWS they reach the `cpu` function, which cannot embed, and fail with a clear message | `backend/app/jobs/dispatch.py`; [#464](https://github.com/wildlifeai/ww-website/issues/464) |
| Drive archive copy and path rewrite (`migrate_archive_job`, step 7) | `gdrive://` rows keep resolving through the media route | [#465](https://github.com/wildlifeai/ww-website/issues/465) |
| Grid grouping asks for every photo of the deployments shown, capped at `MULTI_CLUSTER_MAX_PHOTOS` (50,000) | A larger request is refused rather than answered past 6 MB | [#474](https://github.com/wildlifeai/ww-website/issues/474) |
| `scripts/parity_audit.py`, `scripts/fetch-env.sh` for SSM and Lambda | Azure-only until then | [#466](https://github.com/wildlifeai/ww-website/issues/466) |
| A test of the flush middleware on a Lambda-mounted app | Covered by reading only | `backend/app/main.py`; [#467](https://github.com/wildlifeai/ww-website/issues/467) |
| Least-privilege deploy role and pinned actions: in `dev` ([pull request #491](https://github.com/wildlifeai/ww-website/pull/491)); `ww-shared` not redeployed with it yet, and `deploy-aws.yml` has not run | The narrower role is untested until both have run | `infra/aws/shared.yaml`, `.github/workflows/deploy-aws.yml`; [#468](https://github.com/wildlifeai/ww-website/issues/468) |
| The new REANNZ project's code in `cluster/reannz/*` (`--account` and the `/nesi/project` and `/nesi/nobackup` paths), and in the cluster layout and scrontab below | They name Spyfish's `wildlife03546` until REANNZ assigns the code | `cluster/reannz/`; [#469](https://github.com/wildlifeai/ww-website/issues/469) |

Merged into `dev` on 2026-11-22 and 2026-11-23, and so off this list: the routes that worked inside the request (pipeline run [#452](https://github.com/wildlifeai/ww-website/issues/452), CamtrapDP import [#454](https://github.com/wildlifeai/ww-website/issues/454), iNaturalist publish and sync [#455](https://github.com/wildlifeai/ww-website/issues/455), event grouping [#458](https://github.com/wildlifeai/ww-website/issues/458); image clustering [#453](https://github.com/wildlifeai/ww-website/issues/453) was retired instead), responses under 6 MB [#457](https://github.com/wildlifeai/ww-website/issues/457), the job-status write retry [#459](https://github.com/wildlifeai/ww-website/issues/459), and the batch-wait wording [#460](https://github.com/wildlifeai/ww-website/issues/460). Also off it, closed on 2026-11-26: the stale-job reaper deletes finished `api_jobs` rows after the retention ww-backend sets, below ([#486](https://github.com/wildlifeai/ww-website/issues/486), pull request #513), and the e2e upload test's originals left in `wildlifewatcher-dev-media` are a bounded leftover, accepted ([#470](https://github.com/wildlifeai/ww-website/issues/470), [`e2e/README.md`](../../../e2e/README.md#in-ci)).

## ww-backend

| Change | Issue | State (2026-11-26) |
|---|---|---|
| Deleting an event or photo clears only its link (`ON DELETE SET NULL (column)`) | [ww-backend#361](https://github.com/wildlifeai/ww-backend/issues/361) | merged into ww-backend `dev` |
| GBF counts in the database (`gbf_report_counts`) | [ww-backend#362](https://github.com/wildlifeai/ww-backend/issues/362) | merged into `dev` ([pull request #382](https://github.com/wildlifeai/ww-backend/pull/382), 2026-11-25); the website's side is [#456](https://github.com/wildlifeai/ww-website/issues/456) |
| `media.file_path` can be an `s3://` key | [ww-backend#363](https://github.com/wildlifeai/ww-backend/issues/363) | merged into `dev` |
| `api_jobs` indexes for the website's reads; finished jobs kept 90 days | [ww-backend#364](https://github.com/wildlifeai/ww-backend/issues/364) | merged into `dev`; the website's reaper deletes the finished jobs ([#486](https://github.com/wildlifeai/ww-website/issues/486)) |
| `media_assets.storage_provider` value `aws_s3` | not filed | only if the column should be filled; the website leaves it NULL (`backend/app/domain/media_registry.py`) |

None reaches the production database until ww-backend promotes `dev` to staging.

## Migration steps

From [approach-b.md](approach-b.md), section 4, in approach A's order as the review recommends.

| # | Step | Status | Rollback |
|---|---|---|---|
| 0 | A REANNZ project for Wildlife Watcher (allocation class, login-node crontab, compute-node HTTPS to the API host, memory above the L4 bundle, a service account for the job); Supabase region; AWS account, Auckland enabled, Lambda quota | Requested from Victor's REANNZ login, separate from Spyfish's `wildlife03546` (2026-11-20): to July 2027, about 900 L4 hours (600 inference, 300 training), 50 A100 hours, 200 GB project storage, 100 GB scratch. On 2026-11-23 REANNZ asked whether the GPU jobs are a live service; they are not (scheduled batch jobs, outbound HTTPS only), and the answer asks whether the check should run from a login-node crontab or `scrontab`, since REANNZ's [scron page](https://docs.nesi.org.nz/Batch_Computing/scron/) does not say whether a scron job may call `sbatch`. Answered on the cluster on 2026-11-29: the login nodes refuse `crontab` (PAM), and a job on a compute node may call `sbatch`, so the check is a scron job. AWS done: Lambda quota 1,000 (2026-11-20); compute nodes reach the API over HTTPS (2026-11-21). Supabase: staging, which production uses, in Sydney (`ap-southeast-2`), dev in Mumbai (`ap-south-1`), so dev's database timings are pessimistic (read 2026-11-28) | none |
| 1 | `infra/aws/shared.yaml` (`Env=dev`), then `ww-dev` from `infra/aws/template.yaml` with bucket `wildlifewatcher-dev-media`, in the `ww-dev` account; SSM parameters; the account's budget | 2026-11-20: `ww-shared` and `ww-dev` deployed from a workstation, `/health` 200 on the stack's `ApiUrl`; the organization's budget `wildlife-ai-monthly` set. What runs there now: [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#aws) | delete the stacks |
| 2 | Code behind flags into `dev` | merged 2026-11-20, [pull request #442](https://github.com/wildlifeai/ww-website/pull/442) | revert |
| 3 | Dev API on Lambda; Pages preview `VITE_API_BASE_URL`; `ALLOWED_ORIGINS` | Done for dev on 2026-11-26: `/ww/dev/ALLOWED_ORIGINS` with the dev site first (the iNaturalist callback returns to the first entry), the dev preview's `VITE_API_BASE_URL` set to the stack's `ApiUrl`, and the settings in [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#aws). Proven on AWS dev that day: uploads straight to S3; an AI run through the REANNZ batch (Slurm job, paged lease, results parts, ingest on the `cpu` function with real Gemini calls, SpeciesNet, crops, BioCLIP, finalize); a CamtrapDP import (423 media, 10 originals archived to S3); connecting iNaturalist with a pasted token. Not yet: [#493](https://github.com/wildlifeai/ww-website/issues/493), [#462](https://github.com/wildlifeai/ww-website/issues/462), [#456](https://github.com/wildlifeai/ww-website/issues/456) (see "Left") | none: the Azure dev apps `ww-backend-dev`, `ww-embedding-worker-dev` and `ww-redis-dev`, the alert `ww-gpu-worker-stuck-dev` and the `dev-*` image tags were deleted on 2026-11-27 ([#538](https://github.com/wildlifeai/ww-website/pull/538)), so fix forward on AWS |
| 4 | Dev cluster: SIF, weights, token, scrontab; two weeks measuring seconds per photo, cold start, queue wait, RSU, ingest time, precomputed misses | Two trials on 2026-11-21 under `wildlife03546`, run by Victor through OnDemand: SpeciesNet over 57 photos in 50 s on one L4 (peak 1.4 GB), 58 observations ingested within 90 s; DINOv3 in 34 s (peak 0.9 GB); at 2 CPUs and 8G the billing weight fell from 84 to 62. The cluster checked every 4 hours, not 30 minutes (Victor, 2026-11-23), and from 2026-11-29 twice a day, at 12:00 and 17:00 ([scrontab](#setting-up-step-1-and-step-4-by-hand)), with `BATCH_MAX_WAIT_MINUTES` 0, so each run takes whatever waits: set in `/ww/dev/` on 2026-11-29, with the GPU image `dev-c5f003c`, which writes the 40-photo parts below. Dev's scrontab entry set 2026-11-29, first run that day at 17:00; without a run, a dev AI run waits for a batch Victor submits by hand, and fails once queued longer than `BATCH_MAX_QUEUE_HOURS` (48). 27 Nov: a 174-photo part timed out in its 15-minute ingest, in the Gemini step at 6.4 to 8.7 s a photo, so parts are 40 photos; retry, parallel Gemini and part edges between bursts followed in [#531](https://github.com/wildlifeai/ww-website/issues/531) | comment out the scrontab entry |
| 5 | `ww-prod`; the Azure prod API gets the `s3://` read path (in `dev`, live with the release), `S3_BUCKET` and a read-only key | Account created 2026-11-29: Auckland on, the Identity Center assignment, the Lambda quota of 1,000 requested; the rest in the [checklist](#production-checklist-steps-5-and-6) | delete the stack |
| 6 | Production window, with ww-backend's promotion and the website's release (Victor, 2026-11-28) | 2026-11-29, brought forward that day from mid-December without step 4's two measuring weeks; [checklist](#production-checklist-steps-5-and-6) | Azure's revisions active again, the Pages variable back to Azure |
| 7 | Drive archive copy | not built, [#465](https://github.com/wildlifeai/ww-website/issues/465); need not come before step 8, since photos in Google Drive keep working from AWS | reverse run |
| 8 | Teardown of `WW-AE` and the Azure, Redis, ARQ, KEDA and Drive code | about two weeks after the window, once the Azure upload buffer is empty | none |

## Production checklist (steps 5 and 6)

`prod` is the live website: AWS account `ww-prod`, GitHub environment `staging`, the prod/staging Supabase project. It moves in one window with ww-backend's promotion of `dev` to staging and the website's `dev` to `main` release, on 2026-11-29: Victor brought it forward that day from mid-December, without step 4's two measuring weeks, keeping Azure production as the rollback for two weeks. Its AI batches run under `wildlife03546`, which REANNZ approved for production on 2026-11-29, until Wildlife Watcher's own project is assigned ([#469](https://github.com/wildlifeai/ww-website/issues/469)). Not done before the window: [#456](https://github.com/wildlifeai/ww-website/issues/456), [#493](https://github.com/wildlifeai/ww-website/issues/493), [#462](https://github.com/wildlifeai/ww-website/issues/462) and [#468](https://github.com/wildlifeai/ww-website/issues/468) on AWS dev.

Before the window, each with Victor's yes:

1. The live app (0.0.71) and the live website checked against the promoted schema, by ww-backend.
2. The `ww-prod` account as in [Adding an AWS account](../../resources/cloud-infrastructure.md#adding-an-aws-account), 2026-11-29: Auckland on, the Identity Center assignment, the Lambda concurrency quota of 1,000 requested. The stack reserves 15, so it cannot deploy until AWS approves the quota.
3. `ww-shared` with `Env=prod`, 2026-11-29 (its deploy role trusts the GitHub environment `staging`). The `staging` environment's `AWS_DEPLOY_ROLE_ARN`, `ECR_REGISTRY` and `AWS_REGION` are needed only for `deploy-aws.yml`, after the window.
4. SSM `/ww/prod/`, 2026-11-29: the flags Azure production has on (`FF_MEDIA_REGISTRY_ENABLED`, `FF_PIPELINE_ENABLED`, `FF_SPECIESNET_ENABLED`, `FF_WILDLIFE_BRAIN_ENABLED`, `FF_ML_ENABLED`, `FF_EDGE_REFLECT_ENABLED`), `ALLOWED_ORIGINS` with the production site first, `GPU_IMAGE`, `BATCH_MAX_WAIT_MINUTES` 0, `BATCH_CRON_INTERVAL_MINUTES` 1140, `BATCH_MAX_QUEUE_HOURS` 48. Victor's script copies Azure production's `SUPABASE_*`, `GOOGLE_SERVICE_ACCOUNT_JSON` (shared with dev until production has its own), `DEMO_EMAIL`, `DEMO_PASSWORD` and `GENERAL_ORG_ID`, and makes an `EXPORT_LINK_SECRET` and the lease token, so no agent reads staging's keys.
5. Images from `dev` at `c5f003c`: the arm64 `lambda` image as `prod-c5f003c` in `ww-prod`'s registry, and the GPU image `dev-c5f003c` on GHCR, the one dev runs. `dev` is frozen from here.
6. On the cluster: `~/.config/ww/prod.token` and `prod.api`.
7. The privacy page names the database's region (Sydney) and Google Drive; it ships with the release. Gemini stays off in production (no key), so the page does not name it.

The window:

1. Both `dev` branches frozen; Victor takes a dump of staging; the Azure production queue empties.
2. ww-backend's promotion pull request opened, which migrates staging as soon as it is opened. Embedding runs on the live site fail until step 5.
3. `ww-prod` deployed from a workstation with `prod-c5f003c` ([by hand](#setting-up-step-1-and-step-4-by-hand)), then `/health` 200 on its `ApiUrl`. Only after step 2: the stack's scheduled tick cannot be switched off in `template.yaml`.
4. Pages production's `VITE_API_BASE_URL` set to the prod `ApiUrl`, the only build setting that differs from dev; the prod scrontab entry added.
5. The website release merged: Pages builds production against AWS, and `deploy-backend.yml` puts the same code on Azure as the fallback.
6. Checks: `/health`, *Try the demo*, an upload with AI (its GPU job submitted by hand), a GBF report, a LoRaWAN ingest, a sync from the live app, and `/health` on the Azure fallback.
7. Azure's revisions deactivated (`az containerapp revision deactivate`, `ww-backend` and `ww-embedding-worker`), not deleted. On the new code, Azure's 15-minute reaper would hand a finished AWS batch to an ingest on Azure, which cannot read the results in S3 and fails the job. `deploy-backend.yml` is disabled at the same time (`gh workflow disable`): Azure keeps one revision, so the next push to `main` would roll a new, active one.
8. ww-backend's pull request merged.

Rollback: `deploy-backend.yml` enabled and Azure's revisions activated, the Pages variable back to the Azure address and Pages redeployed, the prod scrontab entry commented out. The database migration only goes forward, which is why the dump comes first.

After the window:

- Azure production gets read access to the S3 bucket (`S3_BUCKET` and a read-only key), so a rollback can serve photos uploaded on AWS.
- Deploys go through `deploy-aws.yml`, which the release puts on `main`, tried on dev first ([#468](https://github.com/wildlifeai/ww-website/issues/468)).
- Staging's backups ([ww-backend#348](https://github.com/wildlifeai/ww-backend/issues/348)) and the per-organisation LoRaWAN ingest tokens.
- The app's store release, after the promotion.
- Project leads hear that AI results now come "usually within 19 hours": the cluster runs at 12:00 and 17:00.
- Step 8 about two weeks after the window.
- When REANNZ assigns Wildlife Watcher's project, the scripts switch to it ([#469](https://github.com/wildlifeai/ww-website/issues/469)).

## Setting up step 1 and step 4 by hand

| What | Where |
|---|---|
| Lease token: `python -c "import secrets; print(secrets.token_urlsafe(32))"`; its SHA-256 to `/ww/<env>/WORKER_TOKEN_SHA256` | the raw token only in `~/.config/ww/<env>.token` on the cluster, mode 600, uploaded by Victor with OnDemand's Files |
| API URL for the cron | `~/.config/ww/<env>.api`, the stack's `ApiUrl` output |
| Every other setting and secret | SSM SecureString `/ww/<env>/<NAME>` |
| Signing in to AWS | Identity Center, the `ww-dev` profile: [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#signing-in-to-aws) |
| Variables for `deploy-aws.yml` | Per GitHub environment (`dev`, `staging`), because each is its own AWS account: `AWS_DEPLOY_ROLE_ARN`, `ECR_REGISTRY`, `AWS_REGION` (`ap-southeast-6`). Repository-wide: `AWS_DEPLOY_ENABLED`, `AWS_BUCKET_DEV` (`wildlifewatcher-dev-media`), `AWS_BUCKET_PROD` (`wildlifewatcher-prod-media`), `AWS_ALARM_EMAIL` |
| The first `ww-dev` deploy | `workflow_dispatch` only runs a workflow that exists on the default branch (`main`), so until a release carries `deploy-aws.yml` there, step 1 runs from a workstation: Docker with buildx for the arm64 `lambda` image (`--platform linux/arm64 --provenance=false`; about 15 minutes emulated, most of it building `hdbscan`), the SAM CLI, and the `ww-dev` profile. `sam deploy` needs `--image-repository <registry>/ww-backend`. On Windows, `docker login` to ECR fails in Credential Manager because the token is too long: push with a temporary `DOCKER_CONFIG` whose `config.json` already holds the registry's `auths` entry, then delete it. A deploy that passes `AllowedOrigins` replaces the bucket's whole list ([stack parameters](../../resources/deployment-guide.md#aws-and-the-reannz-batch)) |
| GHCR package | public since 2026-11-21 (an organization owner first allows public packages), and `ww-website` has Write under Manage Actions access so `deploy-aws.yml` can push |
| Cluster layout and access | [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#reannz); the scripts in `cluster/reannz/` go to `bin/` |
| First pull and weights | `sbatch --export=ALL,IMAGE=<image>,SIF=<sif> bin/ww_pull.sl` (32 GB, about 20 minutes, a 3.6 GB SIF), then `bin/ww_cache_models.sh <sif>`, which asks for `HF_TOKEN` (DINOv3 is gated) and keeps it in that one job |
| A test run by hand | With `BATCH_MAX_WAIT_MINUTES` 0 the API asks for a job at the next check, up to 19 hours away, so a test that cannot wait submits the GPU job directly: `sbatch --job-name ww-<env>-infer --time 20 --export=ALL,SIF=<sif>,WW_API=<api>,WW_ENV=<env>,WW_GPU_IMAGE=<image> bin/ww_infer.sl` |
| Scrontab | Twice a day, at 12:00 and 17:00 New Zealand daylight time (Victor, 2026-11-29). The login nodes allow no `crontab`, so each run is a scron job on a compute node, from a file given to `scrontab <file>` with one entry per environment. The Slurm controller keeps UTC, so the hours are 23 and 4, which become 11:00 and 16:00 when daylight saving ends: `#SCRON --job-name=ww-<env>-cron --account=wildlife03546 --time=0:05:00 --mem=512M --cpus-per-task=1 --output=/dev/null`, then `0 4,23 * * * /nesi/project/wildlife03546/ww/bin/ww_cron.sh <env> >> /nesi/project/wildlife03546/ww/logs/cron-<env>.log 2>&1`. `squeue --me` lists each entry as a pending job with reason `BeginTime`. With it, `BATCH_CRON_INTERVAL_MINUTES` 1140 (the 17:00 to 12:00 gap, so the website says "usually within 19 hours"), `BATCH_MAX_QUEUE_HOURS` 48 (one missed run fails no job), and the stack's `QueueAlarmMinutes` 1260 |
