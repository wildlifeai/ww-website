# AWS and REANNZ migration, approach B

> **Status:** 🔧 Active, 2026-12-01: dev and production run on AWS, production since the window of 2026-11-29 ([record](#production-checklist-steps-5-and-6)), with their AI runs as batches on the REANNZ cluster under Wildlife Watcher's own project `wildlife04955`, approved 2026-11-30 (Spyfish's `wildlife03546` before it, [#469](https://github.com/wildlifeai/ww-website/issues/469)). Azure production is the rollback, its revisions deactivated, until step 8 about two weeks later ([#564](https://github.com/wildlifeai/ww-website/issues/564)). Approach B is in `dev` and `main` ([pull request #442](https://github.com/wildlifeai/ww-website/pull/442), merged 2026-11-20). Still to do on AWS: the export with originals ([#493](https://github.com/wildlifeai/ww-website/issues/493)) and the next-day export link ([#462](https://github.com/wildlifeai/ww-website/issues/462)).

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
| `POST /lease` | `max_photos`, `slurm_job_id`, `paged` | the manifest; `{"lease_id": null, "awaiting": [job ids], "retry_after_seconds": 30}` while a job of this `slurm_job_id` is still to queue its grouping (below); `{"lease_id": null}` once nothing more can come |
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

**Keys**: `originals/{project}/{deployment}/{file_hash}.jpg`, `incoming/{user}/{upload}/{n}-{name}`, `buffer/...`, `exports/{job}.zip`, `results/{lease}/{job}/part-NNNN.jsonl.gz` with `.attempt`, `.ingested`, `_done.json` and `_finalized` markers, `migration/drive-archive/{media}.json` (step 7's record of a photo's Drive path) and `migration/drive-archive/STOP`. Lifecycle in `infra/aws/template.yaml`.

**`api_jobs.job_data`** (jsonb, no schema change): `dispatch` (`backend: batch`, `name`, `kind`, `args`, `kwargs`, `queued_at`, `not_before`, `attempts`) and, once leased, `lease` (`id`, `leased_at`, `slurm_job_id`). The lease itself is a `services/locks.py` lease row named `batch-lease:<id>`.

**Lambda events** (`POST /events` through the Web Adapter): `{"ww-job": name, "args", "kwargs"}` or with `payload_key` over 200 KB, on the `cpu` function only; `{"ww-tick": true}` from EventBridge Scheduler: reaper plus one Embedded Metric Format line (`WildlifeWatcher/BatchOldestQueuedMinutes`).

**Ingest retries** ([#531](https://github.com/wildlifeai/ww-website/issues/531), `backend/app/jobs/ingest.py`): the cluster's `done` releases the lease before its last parts are ingested, so for a job with a released lease the reaper reads the parts' markers instead of applying its 60-minute rule. Each ingest try writes the part's `.attempt` marker (try number, started or stopped). A part without `.ingested` whose try started over 17 minutes ago (the `cpu` function's 15-minute timeout plus a margin) or stopped on an error is queued again, the new try counted, until it has had `BATCH_MAX_ATTEMPTS` tries; a part with no try yet waits as long from `done` (`_done.json` `finished_at`) for a free `cpu` instance. A part out of tries fails the job, "the GPU results could not be written", once no other part's ingest runs. A part that can never be written (missing, another lease's or contract's) fails the job at once. A per-part lock makes a second ingest of a running part a no-op, so a dead-letter redrive is harmless but no longer needed. A stopped try can leave some of the part's rows behind (Gemini verdicts are written as they answer), so every later try runs the part's photos with `run_pipeline(resume=True)`, which keeps out only a photo a person has ruled on: without it the skip of annotated photos took a photo with a kept Gemini verdict as done, and it got no SpeciesNet, crop or BioCLIP rows. Each step skips (Gemini presence) or replaces (SpeciesNet, BioCLIP, evidence fusion) its own rows on a photo, so no row is written twice (`test_a_later_try_finishes_the_photos_a_stopped_one_began_and_writes_no_row_twice`).

**Grouping in the same Slurm job** ([#572](https://github.com/wildlifeai/ww-website/issues/572), `backend/app/domain/batch_lease.py`): with `FF_WILDLIFE_BRAIN_ENABLED`, finalising an annotate job queues its grouping (`embed_deployments_job`), which needs the crops ingest writes after the cluster's `done`. While a job leased under the asking `slurm_job_id` has its `_done.json` and is still `processing`, the lease answers the wait above and the cluster asks again; it exits on a bare null. The wait ends on the job's state, not on a time: finalising queues the grouping before it marks the job complete, and the lease reads the jobs before the queue, so a bare null never leaves a grouping behind. A failed job leaves `processing` too, so an ingest that keeps failing ends the wait through the retries above; past its `--time` Slurm stops the job, which holds no lease while it waits. `time_limit_minutes` adds, when an annotate job is queued, one part's ingest at 12 s a photo and DINOv3 at 1.2 s a photo of the job's deployments. Either side can deploy first: an older GPU image exits on any null, an older API never sends the wait, and an empty `slurm_job_id` (a run outside Slurm) never waits.

## Where the build departs from approach-b.md

| approach-b.md | Built | Why |
|---|---|---|
| A results part's S3 ObjectCreated event invokes ingest | The cluster's `POST /part/complete` starts ingest | Works on every backend, so the batch can be tried with the API still on Azure; no bucket notification; a part of an expired lease is not ingested by surprise |
| Three functions, a separate ingest function | Two, `api` and `cpu`; ingest is a CPU job | The `cpu` function's reserved concurrency (5) is the Supabase guard either way |
| DINOv3 vectors in the annotate pass, matched to the hero crop by box | A follow-up `embed_deployments_job` batch after the annotate job finishes | The hero crop exists only after ingest writes it; the embed lease ships those exact bytes. Costs one more lease, in the same Slurm job since [#572](https://github.com/wildlifeai/ww-website/issues/572) |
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
| A project reprocess on AWS dev, now that `reprocess_project_job` and `reprocess_all_job` queue one `reprocess_deployment_job` embed batch per deployment from the `cpu` function | Not yet seen on AWS that each deployment's batch completes after the next batch run | `backend/app/jobs/definitions.py`; [#464](https://github.com/wildlifeai/ww-website/issues/464) |
| Drive archive copy and path rewrite (`migrate_archive_job`, step 7): built, not yet run on dev or production ([running step 7](#running-step-7)) | `gdrive://` rows keep resolving through the media route | [#465](https://github.com/wildlifeai/ww-website/issues/465) |
| Grid grouping asks for every photo of the deployments shown, capped at `MULTI_CLUSTER_MAX_PHOTOS` (50,000) | A larger request is refused rather than answered past 6 MB | [#474](https://github.com/wildlifeai/ww-website/issues/474) |
| `scripts/parity_audit.py`, `scripts/fetch-env.sh` for SSM and Lambda | Azure-only until then | [#466](https://github.com/wildlifeai/ww-website/issues/466) |
| A test of the flush middleware on a Lambda-mounted app | Covered by reading only | `backend/app/main.py`; [#467](https://github.com/wildlifeai/ww-website/issues/467) |
| The move to `wildlife04955` on the cluster: the SIFs, cached weights, scripts and logs copied to its project directory, the scrontab entries switched, and `wildlife03546`'s copy removed after a run | The scripts and docs name `wildlife04955` since 2026-11-30; until the move, the cluster still runs from `wildlife03546` | `cluster/reannz/`; [#469](https://github.com/wildlifeai/ww-website/issues/469) |

Merged into `dev` on 2026-11-22 and 2026-11-23, and so off this list: the routes that worked inside the request (pipeline run [#452](https://github.com/wildlifeai/ww-website/issues/452), CamtrapDP import [#454](https://github.com/wildlifeai/ww-website/issues/454), iNaturalist publish and sync [#455](https://github.com/wildlifeai/ww-website/issues/455), event grouping [#458](https://github.com/wildlifeai/ww-website/issues/458); image clustering [#453](https://github.com/wildlifeai/ww-website/issues/453) was retired instead), responses under 6 MB [#457](https://github.com/wildlifeai/ww-website/issues/457), the job-status write retry [#459](https://github.com/wildlifeai/ww-website/issues/459), and the batch-wait wording [#460](https://github.com/wildlifeai/ww-website/issues/460). Also off it, closed on 2026-11-26: the stale-job reaper deletes finished `api_jobs` rows after the retention ww-backend sets, below ([#486](https://github.com/wildlifeai/ww-website/issues/486), pull request #513), and the e2e upload test's originals left in `wildlifewatcher-dev-media` are a bounded leftover, accepted ([#470](https://github.com/wildlifeai/ww-website/issues/470), [`e2e/README.md`](../../../e2e/README.md#in-ci)). Closed on 2026-11-30: the least-privilege deploy role and pinned actions, with a `deploy-aws.yml` run on each environment ([#468](https://github.com/wildlifeai/ww-website/issues/468)).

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
| 0 | A REANNZ project for Wildlife Watcher (allocation class, login-node crontab, compute-node HTTPS to the API host, memory above the L4 bundle, a service account for the job); Supabase region; AWS account, Auckland enabled, Lambda quota | Requested from Victor's REANNZ login, separate from Spyfish's `wildlife03546` (2026-11-20): to July 2027, about 900 L4 hours (600 inference, 300 training), 50 A100 hours, 200 GB project storage, 100 GB scratch. On 2026-11-23 REANNZ asked whether the GPU jobs are a live service; they are not (scheduled batch jobs, outbound HTTPS only), and the answer asks whether the check should run from a login-node crontab or `scrontab`, since REANNZ's [scron page](https://docs.nesi.org.nz/Batch_Computing/scron/) does not say whether a scron job may call `sbatch`. Answered on the cluster on 2026-11-29: the login nodes refuse `crontab` (PAM), and a job on a compute node may call `sbatch`, so the check is a scron job. AWS done: Lambda quota 1,000 (2026-11-20); compute nodes reach the API over HTTPS (2026-11-21). Approved 2026-11-30 as `wildlife04955`, a preliminary allocation to 2027-02-28 ([REANNZ](../../resources/cloud-infrastructure.md#reannz)). Supabase: staging, which production uses, in Sydney (`ap-southeast-2`), dev in Mumbai (`ap-south-1`), so dev's database timings are pessimistic (read 2026-11-28) | none |
| 1 | `infra/aws/shared.yaml` (`Env=dev`), then `ww-dev` from `infra/aws/template.yaml` with bucket `wildlifewatcher-dev-media`, in the `ww-dev` account; SSM parameters; the account's budget | 2026-11-20: `ww-shared` and `ww-dev` deployed from a workstation, `/health` 200 on the stack's `ApiUrl`; the organization's budget `wildlife-ai-monthly` set. What runs there now: [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#aws) | delete the stacks |
| 2 | Code behind flags into `dev` | merged 2026-11-20, [pull request #442](https://github.com/wildlifeai/ww-website/pull/442) | revert |
| 3 | Dev API on Lambda; Pages preview `VITE_API_BASE_URL`; `ALLOWED_ORIGINS` | Done for dev on 2026-11-26: `/ww/dev/ALLOWED_ORIGINS` with the dev site first (the iNaturalist callback returns to the first entry), the dev preview's `VITE_API_BASE_URL` set to the stack's `ApiUrl`, and the settings in [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#aws). Proven on AWS dev that day: uploads straight to S3; an AI run through the REANNZ batch (Slurm job, paged lease, results parts, ingest on the `cpu` function with real Gemini calls, SpeciesNet, crops, BioCLIP, finalize); a CamtrapDP import (423 media, 10 originals archived to S3); connecting iNaturalist with a pasted token. Not yet: [#493](https://github.com/wildlifeai/ww-website/issues/493), [#462](https://github.com/wildlifeai/ww-website/issues/462), [#456](https://github.com/wildlifeai/ww-website/issues/456) (see "Left") | none: the Azure dev apps `ww-backend-dev`, `ww-embedding-worker-dev` and `ww-redis-dev`, the alert `ww-gpu-worker-stuck-dev` and the `dev-*` image tags were deleted on 2026-11-27 ([#538](https://github.com/wildlifeai/ww-website/pull/538)), so fix forward on AWS |
| 4 | Dev cluster: SIF, weights, token, scrontab; two weeks measuring seconds per photo, cold start, queue wait, RSU, ingest time, precomputed misses | Two trials on 2026-11-21 under `wildlife03546`, run by Victor through OnDemand: SpeciesNet over 57 photos in 50 s on one L4 (peak 1.4 GB), 58 observations ingested within 90 s; DINOv3 in 34 s (peak 0.9 GB); at 2 CPUs and 8G the billing weight fell from 84 to 62. The cluster checked every 4 hours, not 30 minutes (Victor, 2026-11-23), and from 2026-11-29 twice a day, at 12:00 and 17:00 ([scrontab](#setting-up-step-1-and-step-4-by-hand)), with `BATCH_MAX_WAIT_MINUTES` 0, so each run takes whatever waits: set in `/ww/dev/` on 2026-11-29, with the GPU image `dev-c5f003c`, which writes the 40-photo parts below. Dev's scrontab entry set 2026-11-29, first run that day at 17:00; without a run, a dev AI run waits for a batch Victor submits by hand, and fails once queued longer than `BATCH_MAX_QUEUE_HOURS` (48). 27 Nov: a 174-photo part timed out in its 15-minute ingest, in the Gemini step at 6.4 to 8.7 s a photo, so parts are 40 photos; retry, parallel Gemini and part edges between bursts followed in [#531](https://github.com/wildlifeai/ww-website/issues/531) | comment out the scrontab entry |
| 5 | `ww-prod`; the Azure prod API gets the `s3://` read path (in `dev`, live with the release), `S3_BUCKET` and a read-only key | Done 2026-11-29: the account, `ww-shared` and stack `ww-prod` ([checklist](#production-checklist-steps-5-and-6)). Azure's S3 read access is not set up; it matters only for a rollback that must serve photos uploaded on AWS | delete the stack |
| 6 | Production window, with ww-backend's promotion and the website's release (Victor, 2026-11-28) | Done 2026-11-29, 20:45 to 22:42, brought forward that day from mid-December without step 4's two measuring weeks ([record](#production-checklist-steps-5-and-6)) | Azure's revisions active again, the Pages variable back to Azure |
| 7 | Drive archive copy | built, not yet run ([#465](https://github.com/wildlifeai/ww-website/issues/465), [running step 7](#running-step-7)); need not come before step 8, since photos in Google Drive keep working from AWS | a reverse run (`"reverse": true`) |
| 8 | Teardown of `WW-AE` and the Azure, Redis, ARQ, KEDA and Drive code | about 2026-12-13, once the Azure upload buffer is empty and the shared `.env` has left Key Vault ([#564](https://github.com/wildlifeai/ww-website/issues/564), after [#466](https://github.com/wildlifeai/ww-website/issues/466)) | none |

## Production checklist (steps 5 and 6)

`prod` is the live website: AWS account `ww-prod`, GitHub environment `staging`, the prod/staging Supabase project. It moved on 2026-11-29 in one window with ww-backend's promotion of `dev` to staging and the website's `dev` to `main` release. Victor brought the window forward that day from mid-December, without step 4's two measuring weeks, and kept Azure production as the rollback for two weeks. AI batches ran under `wildlife03546`, which REANNZ approved for production on 2026-11-29, until Wildlife Watcher's own project, `wildlife04955`, was approved on 2026-11-30 ([#469](https://github.com/wildlifeai/ww-website/issues/469)). Not done before the window: [#493](https://github.com/wildlifeai/ww-website/issues/493), [#462](https://github.com/wildlifeai/ww-website/issues/462) and [#468](https://github.com/wildlifeai/ww-website/issues/468) on AWS dev.

Before the window, all done on 2026-11-29:

1. ww-backend checked the live app (0.0.71) and the live website against the promoted schema: the app is compatible; the live website lost Field telemetry, Azure embedding runs and the public API's camera messages until the release.
2. The `ww-prod` account as in [Adding an AWS account](../../resources/cloud-infrastructure.md#adding-an-aws-account): Auckland on, the Identity Center assignment, the Lambda concurrency quota of 1,000 (approved the same day). The stack reserves 15, so it could not deploy before the quota.
3. `ww-shared` with `Env=prod` (its deploy role trusts the GitHub environment `staging`). The `staging` environment's `AWS_DEPLOY_ROLE_ARN`, `ECR_REGISTRY` and `AWS_REGION` are not set yet, so production deploys from a workstation until they are ([#468](https://github.com/wildlifeai/ww-website/issues/468)).
4. SSM `/ww/prod/`: the flags Azure production had on (`FF_MEDIA_REGISTRY_ENABLED`, `FF_PIPELINE_ENABLED`, `FF_SPECIESNET_ENABLED`, `FF_WILDLIFE_BRAIN_ENABLED`, `FF_ML_ENABLED`, `FF_EDGE_REFLECT_ENABLED`), `ALLOWED_ORIGINS` with the production site first, `GPU_IMAGE`, `BATCH_MAX_WAIT_MINUTES` 0, `BATCH_CRON_INTERVAL_MINUTES` 1140, `BATCH_MAX_QUEUE_HOURS` 48. Victor's script copied Azure production's `SUPABASE_*`, `GOOGLE_SERVICE_ACCOUNT_JSON` (shared with dev until production has its own), `DEMO_EMAIL`, `DEMO_PASSWORD` and `GENERAL_ORG_ID`, and made an `EXPORT_LINK_SECRET` and the lease token, so no agent read staging's keys.
5. Images from `dev` at `c5f003c`: the arm64 `lambda` image as `prod-c5f003c` in `ww-prod`'s registry, and the GPU image `dev-c5f003c` on GHCR, the one dev runs.
6. On the cluster: `~/.config/ww/prod.token` and `prod.api`, and the `ww-prod-cron` scrontab entry ([setup](#setting-up-step-1-and-step-4-by-hand)).
7. The privacy policy, version 2.1, names the database's region (Sydney) and Google Drive ([#552](https://github.com/wildlifeai/ww-website/pull/552), [#554](https://github.com/wildlifeai/ww-website/pull/554)). Gemini stays off in production (no key), so the page does not name it.

The window, 2026-11-29 (New Zealand time):

| # | Step | What happened |
|---|---|---|
| 1 | Freeze both `dev` branches, dump staging, empty the Azure queue | ww-website `dev` frozen at `28b699e`. The staging dump was taken and checked (every table with rows matched its live count). Azure was idle: the GPU worker at 0 replicas, the API serving probes only |
| 2 | ww-backend's promotion pull request, which migrates staging when opened | [ww-backend#411](https://github.com/wildlifeai/ww-backend/pull/411) opened about 20:45; its staging deploy applied 21 migrations and passed the drift checks |
| 3 | Deploy `ww-prod` from a workstation, after step 2 (the stack's tick cannot be switched off) | Created 20:57 to 20:59 with `aws cloudformation deploy` from a reviewed change set; `/health` 200, CORS for the production site, the worker routes reading the lease token's hash |
| 4 | Pages production's `VITE_API_BASE_URL`; the prod scrontab entry | Both set about 21:05; `ww_cron.sh prod` run by hand reached the API with the prod token |
| 5 | Merge the website release | [#553](https://github.com/wildlifeai/ww-website/pull/553) merged 21:08 (`main` `1e1ade2`): the production bundle calls only `ww-prod`; `deploy-backend.yml` rolled the same code onto Azure (`ww-backend--0000023`) |
| 6 | Checks | Passed: `/health`; Victor's sign-in and the grid (1,104 photos); an upload of 42 JPEGs archived to S3 (35 BMP files skipped, `FF_BMP_INGEST` is off); AI on the cluster (image pull job 11157542, GPU job 11157676, leased 21:34, three results parts ingested at about 0.3 s a photo); a LoRaWAN ingest (a simulated uplink, stored and parsed); the live app 0.0.71 pulling and pushing; `/health` on the Azure fallback. Failed, and failing before the window: *Try the demo* ([#571](https://github.com/wildlifeai/ww-website/issues/571)). Not checked: the GBF report, off in production |
| 7 | Deactivate Azure's revisions (`az containerapp revision deactivate`), not delete them, and disable `deploy-backend.yml` (`gh workflow disable`) | Done before the GPU job released its lease: the API at about 21:30, the worker once the deploy run ended. On the new code Azure's 15-minute reaper would hand a finished AWS batch to an ingest on Azure, which cannot read the results in S3; Azure keeps one revision, so a push to `main` would roll a new, active one |
| 8 | Merge ww-backend's pull request | Merged 22:42 (`main` `9beee51`); no workflow runs on that push |

Found in the window: the grouping an AI run queues waits for the next run ([#572](https://github.com/wildlifeai/ww-website/issues/572)); the upload panel and the Media banner name the wrong wait ([#573](https://github.com/wildlifeai/ww-website/issues/573), [#574](https://github.com/wildlifeai/ww-website/issues/574)); `update-demo.yml` skips on `main` because the `staging` environment has no service key or demo project (in #571); the website's manual-upload devices show "No monitoring information" in app 0.0.71, not yet checked against earlier versions.

Rollback until step 8: `deploy-backend.yml` enabled and Azure's revisions activated, the Pages variable back to the Azure address and Pages redeployed, the prod scrontab entry commented out. The database migration only goes forward, which is why the dump came first. Never activate Azure while AWS production runs jobs.

After the window:

- The app's store release: 0.0.72 merged to `main` and tagged `v0.0.72` on 2026-11-29 ([ww-mobile-app#590](https://github.com/wildlifeai/ww-mobile-app/pull/590)), built for Play internal testing and App Store Connect; production firmware waits until people have it.
- Deploys through `deploy-aws.yml`: dev's first run on 2026-11-29, production's, run [46501760332](https://github.com/wildlifeai/ww-website/actions/runs/46501760332) from `main`, on 2026-12-01 ([#468](https://github.com/wildlifeai/ww-website/issues/468)).
- Staging's backups ([ww-backend#348](https://github.com/wildlifeai/ww-backend/issues/348)), started 2026-11-29; until they are set up the nightly `backup_staging.yml` run fails at its first step. The per-organisation LoRaWAN ingest tokens.
- Azure production's read access to the S3 bucket (`S3_BUCKET` and a read-only key), only if a rollback must serve photos uploaded on AWS.
- Project leads hear that AI results now come "usually within 19 hours": the cluster runs at 12:00 and 17:00.
- Step 8 about two weeks after the window ([#564](https://github.com/wildlifeai/ww-website/issues/564)), after the shared `.env` leaves Key Vault ([#466](https://github.com/wildlifeai/ww-website/issues/466)).
- REANNZ approved Wildlife Watcher's project, `wildlife04955`, on 2026-11-30: the scripts and docs name it, and the cluster's files and scrontab entries move to it ([#469](https://github.com/wildlifeai/ww-website/issues/469)).

## Running step 7

`migrate_archive_job` (`backend/app/jobs/drive_archive.py`, the work in `backend/app/domain/drive_archive.py`) copies one project's `gdrive://` originals to `originals/<project>/<deployment>/<file_hash>.jpg` in the environment's bucket, the key an upload uses, and rewrites each row to that `s3://` path, one photo at a time. Before the write it checks Drive's size and MD5 and the row's `file_hash`; after it, the object's size and ETag; then it writes `migration/drive-archive/<media id>.json` with the Drive path, and only then changes the row, on the condition that the row still holds the path it was read with. It runs on the `cpu` function in calls of at most 10 minutes, each queuing the next. A dry run, the default, reads Drive's metadata and S3 and writes nothing. Nothing in Drive is changed or deleted, and nothing in S3 is deleted.

Start it with an event on the `cpu` function, dev first, from PowerShell after `aws sso login --sso-session wildlife`. The payload goes through a file, written without a BOM, to keep the JSON away from PowerShell's quoting:

```powershell
[IO.File]::WriteAllText("$env:TEMP\ww-465.json", '{"ww-job": "migrate_archive_job", "kwargs": {"project_id": "<project id>", "dry_run": true}}')
aws lambda invoke --function-name ww-dev-cpu --invocation-type Event --payload "fileb://$env:TEMP\ww-465.json" "$env:TEMP\ww-465-out.json" --profile ww-dev
aws logs tail /aws/lambda/ww-dev-cpu --follow --since 5m --filter-pattern drive_archive --profile ww-dev
```

`"dry_run": false` makes the real run; only the JSON `false` does, a string is refused. `"reverse": true` puts the `gdrive://` paths back from the records, for the photos whose Drive file is still there (a dry run too, unless `"dry_run": false`). Production: `ww-prod-cpu`, `/aws/lambda/ww-prod-cpu`, `--profile ww-prod`, bucket `wildlifewatcher-prod-media`.

| Log line | Says |
|---|---|
| `drive_archive_started` | the job's id (its `api_jobs` row, kind `drive_archive`) |
| `drive_archive_row` | one per photo: `media_id`, `outcome`, `source`, `target`, `detail` |
| `drive_archive_batch` | after each call: the counts so far, the `cursor` the next call starts from, `halted` |
| `drive_archive_done` | the job's last `message`, such as `Dry run, 1,234 photos: 1,200 to copy (3,400.0 MB), 30 already in S3, 4 missing in Drive` |

Outcomes: `copy`; `rewrite`, the object already in S3 (a run that stopped before the rewrite, or the same photo uploaded on AWS); `restore`; `not_from_drive`, a photo uploaded on AWS (reverse only). The problems leave the row as it was and end the job `completed_with_errors`, the first 200 named in its `result.problems`: `missing` (no such Drive file for the service account), `mismatch` (the bytes do not give the row's `file_hash`), `changed` (the row changed meanwhile), `failed`. Twenty failures in a row end the job `failed`.

To stop a run before its next photo, put the object `migration/drive-archive/STOP` (`aws s3api put-object --bucket wildlifewatcher-dev-media --key migration/drive-archive/STOP --profile ww-dev`); delete it before the next run. A run that stopped for any reason (that object, an error, the stale-job reaper) is started again the same way and carries on: photos already on `s3://` are not read again, and an object already in S3 is not written again.

Checks, read only, in the project's SQL editor:

```sql
select count(*) filter (where m.file_path like 'gdrive://%') as on_drive,
       count(*) filter (where m.file_path like 's3://%') as on_s3
from media m join deployments d on d.id = m.deployment_id
where d.project_id = '<project id>';

select status, job_data->>'message' as message, job_data->'result'->'problems' as problems
from api_jobs where job_data->>'kind' = 'drive_archive' order by created_at desc limit 5;
```

`on_drive` is 0 after a run with no problems (grouped by `d.project_id` instead, the first query lists the projects still to run); a copied photo opens full size on the site, its image route answering with a redirect to S3.

## Setting up step 1 and step 4 by hand

| What | Where |
|---|---|
| Lease token: `python -c "import secrets; print(secrets.token_urlsafe(32))"`; its SHA-256 to `/ww/<env>/WORKER_TOKEN_SHA256` | the raw token only in `~/.config/ww/<env>.token` on the cluster, mode 600, uploaded by Victor with OnDemand's Files |
| API URL for the cron | `~/.config/ww/<env>.api`, the stack's `ApiUrl` output |
| Every other setting and secret | SSM SecureString `/ww/<env>/<NAME>` |
| Signing in to AWS | Identity Center, the `ww-dev` profile: [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#signing-in-to-aws) |
| Settings for `deploy-aws.yml` | Per GitHub environment (`dev`, `staging`), because each is its own AWS account: secrets `AWS_DEPLOY_ROLE_ARN` and `ECR_REGISTRY`, variable `AWS_REGION` (`ap-southeast-6`). Repository-wide: secret `AWS_ALARM_EMAIL`, variables `AWS_DEPLOY_ENABLED`, `AWS_BUCKET_DEV` (`wildlifewatcher-dev-media`), `AWS_BUCKET_PROD` (`wildlifewatcher-prod-media`). The role, the registry and the email are secrets because the Actions logs of this public repository print variables unmasked |
| The first `ww-dev` deploy | `workflow_dispatch` only runs a workflow that exists on the default branch (`main`), so until a release carries `deploy-aws.yml` there, step 1 runs from a workstation: Docker with buildx for the arm64 `lambda` image (`--platform linux/arm64 --provenance=false`; about 15 minutes emulated, most of it building `hdbscan`), the SAM CLI, and the `ww-dev` profile. `sam deploy` needs `--image-repository <registry>/ww-backend`. On Windows, `docker login` to ECR fails in Credential Manager because the token is too long: push with a temporary `DOCKER_CONFIG` whose `config.json` already holds the registry's `auths` entry, then delete it. A deploy that passes `AllowedOrigins` replaces the bucket's whole list ([stack parameters](../../resources/deployment-guide.md#aws-and-the-reannz-batch)) |
| GHCR package | public since 2026-11-21 (an organization owner first allows public packages), and `ww-website` has Write under Manage Actions access so `deploy-aws.yml` can push |
| Cluster layout and access | [cloud-infrastructure.md](../../resources/cloud-infrastructure.md#reannz); the scripts in `cluster/reannz/` go to `bin/` |
| First pull and weights | `sbatch --export=ALL,IMAGE=<image>,SIF=<sif> bin/ww_pull.sl` (32 GB, about 20 minutes, a 3.6 GB SIF), then `bin/ww_cache_models.sh <sif>`, which asks for `HF_TOKEN` (DINOv3 is gated) and keeps it in that one job |
| A test run by hand | With `BATCH_MAX_WAIT_MINUTES` 0 the API asks for a job at the next check, up to 19 hours away, so a test that cannot wait submits the GPU job directly: `sbatch --job-name ww-<env>-infer --time 20 --export=ALL,SIF=<sif>,WW_API=<api>,WW_ENV=<env>,WW_GPU_IMAGE=<image> bin/ww_infer.sl` |
| Scrontab | Twice a day, at 12:00 and 17:00 New Zealand daylight time (Victor, 2026-11-29). The login nodes allow no `crontab`, so each run is a scron job on a compute node, from a file given to `scrontab <file>` with one entry per environment. The Slurm controller keeps UTC, so the hours are 23 and 4, which become 11:00 and 16:00 when daylight saving ends: `#SCRON --job-name=ww-<env>-cron --account=wildlife04955 --time=0:05:00 --mem=512M --cpus-per-task=1 --output=/dev/null`, then `0 4,23 * * * /nesi/project/wildlife04955/ww/bin/ww_cron.sh <env> >> /nesi/project/wildlife04955/ww/logs/cron-<env>.log 2>&1`. `squeue --me` lists each entry as a pending job with reason `BeginTime`. With it, `BATCH_CRON_INTERVAL_MINUTES` 1140 (the 17:00 to 12:00 gap, so the website says "usually within 19 hours"), `BATCH_MAX_QUEUE_HOURS` 48 (one missed run fails no job), and the stack's `QueueAlarmMinutes` 1260 |
