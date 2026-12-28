# Wildlife Watcher API Reference

Complete endpoint reference for the Wildlife Watcher V2 API.

**Base URL:**
`https://6k42gdoatf.execute-api.ap-southeast-6.amazonaws.com` (production) |
the AWS dev API (dev) |
`http://localhost:8000` (local)

> There is **no `api.wildlifewatcher.ai`**: the Cloudflare zone serves the frontend only. Since
> 2026-11-29 the production site calls the AWS production API, an API Gateway HTTP API whose
> address is the `ww-prod` stack's `ApiUrl` output, and the dev site the `ww-dev` stack's
> ([cloud-infrastructure](./cloud-infrastructure.md#aws)).

**Authentication:** JWT Bearer token from Supabase Auth (required for protected endpoints).

<a id="access"></a>**Access.** A route that names a deployment, project, photo or cluster checks the
caller's live `user_roles` rows (`backend/app/authz.py`) at one of three levels:

- **Read**, the default: ww-backend's `has_project_role(..., 'project_viewer')`, the rule RLS reads
  a project's rows by, so any role on the project itself, `organisation_manager` of its
  organisation, or `ww_admin`. An `organisation_member` with no role on the project gets `404`, as
  the database shows them none of it ([#792](https://github.com/wildlifeai/ww-website/issues/792)).
  A route that names only an organisation takes any role on it. `404` otherwise, so ids in other
  organisations cannot be probed.
- **Write**, for a route that changes project data with the service role or starts work on it:
  ww-backend's `has_project_role(..., 'project_member')`, so `project_member` or `project_admin` on
  the project, or `ww_admin`. A `project_viewer`, the demo account included, and an
  `organisation_manager` get `403` "You need the Project Member role to change this project."
  (UI audit decision 1); a caller who cannot read the project gets `404`.
- **Project viewer**, the read rule checked by name, for a route whose figures a database function
  counts as the caller (#456).

A route that runs as the caller (`get_user_client`) leaves the decision to RLS; its row says so.

<a id="archived-projects"></a>**Archived projects.** A route that adds photos or starts AI work in
a project answers `409` with `{ "error": { "code": "PROJECT_ARCHIVED", "message": "This project is
archived. Unarchive it in Settings first.", "retryable": false } }` when the project is archived
(`projects.is_archived`, #657): `POST /api/uploads/presign` for its `deployment_id`,
`POST /api/exif/parse` when any photo would go into one (nothing is stored) or for
`auto_create_deployment`'s `project_id`, `POST /api/pipeline/run`, `POST /api/media/run-selected`
when any photo is in one, and `POST /api/brain/embed/{deployment_id}`,
`/reprocess/deployment/{deployment_id}` and `/reprocess/project/{project_id}`. The check follows
the access check, so a project the caller cannot see still answers `404`. Reads, exports and
reports are unchanged (`backend/app/domain/project_archive.py`).

> LoRaWAN uplinks do not come through this API. Network servers post to ww-backend's
> `lorawan-ingest` edge function, see [LORAWAN_INGEST](https://github.com/wildlifeai/ww-backend/blob/dev/documentation/resources/LORAWAN_INGEST.md).

**Response Format:** a route that answers with `ApiResponse` (`backend/app/schemas/common.py`)
returns this envelope:

```json
{
  "data": { ... },
  "error": null,
  "meta": {
    "request_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    "total": null,
    "page": null
  }
}
```

Errors come in three shapes, so check both the status and the body:

- **An `ApiError` in the envelope, with HTTP 200:** `data` null and `error` set, as
  `{ "code", "message", "retryable", "details" }`. `FEATURE_DISABLED`, `PIPELINE_BUSY`,
  `DEMO_DISABLED`, `NOT_FOUND` and the other codes in the route rows arrive this way.
  Every route behind a feature flag answers `FEATURE_DISABLED` while its flag is off; only the
  public API's data endpoints answer `404` instead (#559).
- **An HTTP error** (`401`, `403`, `404`, `409`, `413`, `422`, `503`, raised as `HTTPException` or by
  validation): FastAPI's own body, `{ "detail": ... }`, as the
  [public API guide](public-api-guide.md) says. No handler wraps it in the envelope.
- **An unhandled error:** `500` with `{ "error": { "code": "INTERNAL_ERROR", "message", "retryable": false } }`
  and no `meta` (`backend/app/main.py`, `unhandled_exception_handler`).

---

## Table of Contents

- [System](#system)
- [Auth](#auth)
- [Admin](#admin)
- [Projects](#projects)
- [Jobs (Async)](#jobs-async)
- [Manifest Generation](#manifest-generation)
- [Model Conversion](#model-conversion)
- [EXIF Parsing](#exif-parsing)
- [Uploads](#uploads)
- [iNaturalist Integration](#inaturalist-integration)
- [AI Pipeline](#ai-pipeline)
- [Media Registry](#media-registry)
- [Deployments](#deployments)
- [CamtrapDP Import](#camtrapdp-import)
- [CamtrapDP Export](#camtrapdp-export)
- [Reports](#reports)
- [Wildlife Brain — Embeddings & Clustering](#wildlife-brain--embeddings--clustering)
- [Label Checks](#label-checks)
- [Public Data API (v1)](#public-data-api-v1)
- [Error Codes](#error-codes)

---

> The authoritative request/response schemas are always at **`/docs`** (Swagger) / **`/openapi.json`**.

## System

| Method · Path | Description |
|---|---|
| `GET /health` | Health probe → `{ "status": "ok" }` (no auth) |
| `GET /docs` · `GET /redoc` | Interactive Swagger / ReDoc docs |
| `GET /openapi.json` | Raw OpenAPI 3.0 spec |

---

## Auth

Prefix `/api/auth`. Everything else authenticates with a Supabase JWT obtained in the browser; this
router exists only to mint the shared read-only demo session server-side. Detail:
[demo-account](./demo-account.md).

| Method · Path | Auth | Description |
|---|---|---|
| `POST /api/auth/demo-session` | None (rate-limited 10/min per IP, and 60/min for all callers together in each Lambda environment) | Mint a session for the shared demo account → `{ access_token, refresh_token }`. Returns `DEMO_DISABLED` when `DEMO_EMAIL`/`DEMO_PASSWORD` are unset on the server |

---

## Admin

Prefix `/api/admin`. System admins only: `401` without a valid JWT, `403` for anyone else.
Reads as the caller: under RLS a `ww_admin` reads every camera (ww-backend#346), deployment,
project and organisation.

| Method · Path | Description |
|---|---|
| `GET /api/admin/devices` | Every live device, read-only (#343). Each row is `{ id, name, bluetooth_id, device_eui, organisation: { id, name } \| null, latest_deployment: { id, name, deployment_start, deployment_end, project: { id, name } } \| null }`, ordered by name; `meta.total` is the count. Soft-deleted devices are left out. The latest deployment is the live one with the most recent `deployment_start` in a live project. Cameras belong to no organisation, so `organisation` is the latest deployment's project's, `null` without one. Backs `/admin/devices` |

---

## Projects

Prefix `/api/projects`. JWT required. **Reads go direct to Supabase** under RLS
(`supabase.from('projects')`) — there is no `GET /api/projects`; this router covers creation and
the soft delete and its Undo, and the link to a GBIF dataset.

| Method · Path | Auth | Description |
|---|---|---|
| `POST /api/projects` | JWT · active `organisation_member` or `organisation_manager` | Create a project in the caller's organisation: body `{ name, description? }`. `403` without such a role |
| `DELETE /api/projects/{project_id}` | JWT · `project_admin` or `ww_admin` | Soft-delete, cascading to deployments → media → observations under one `deleted_at`. The database decides and cascades in one transaction: `soft_delete_project` runs as the caller and allows a `project_admin` of the project or `ww_admin`. Anyone else who can see the project, an organisation manager included, gets `403`; a project the caller cannot see is `404`. Returns the shared `deleted_at` so the client can offer Undo |
| `PUT /api/projects/{project_id}/gbif-dataset` | JWT · `project_admin` or `ww_admin` | Link the project to its GBIF dataset (#373), body `{ dataset }`: the dataset key or its gbif.org link, `null` or blank to clear. The key is checked with GBIF first: `422` when it is not a key or GBIF has no such dataset, `503` when GBIF does not answer. The update runs as the caller under `projects_update_policy`: `403` for anyone else who can see the project, `404` for one they cannot. Not the demo. Returns `{ id, gbif_dataset_key, dataset: { title, doi, ... } }`. Behind `FF_GBF_REPORT_ENABLED` (`FEATURE_DISABLED`) |
| `POST /api/projects/{project_id}/restore` | JWT · `project_admin` or `ww_admin` | Undo that delete, body `{ deleted_at }` (with a time zone offset, `422` otherwise). `restore_project` runs as the caller under the same rule and clears exactly that `deleted_at` on the project and the rows deleted with it. Returns `{ id, restored }`, `restored` false when nothing was deleted at that time; `403` for anyone else, `404` for an unknown project, `409` with nothing restored when a camera in it has since got another open deployment (one per camera, ww-backend #320), naming the camera |

---

## Jobs (Async)

Long-running operations (manifests, model conversion, the AI pipeline and *Run AI again*, embedding,
thumbnails, the CamtrapDP import and export, the iNaturalist sync) return a `job_id`
immediately; poll these to track progress. JWT required: a user's jobs are its own, owner-less system jobs
are readable by any signed-in user, and an API key's jobs are read with `GET /api/v1/jobs/{job_id}`. Prefix `/api/jobs`.

| Method · Path | Description |
|---|---|
| `GET /api/jobs` | The caller's jobs, newest first: `{ jobs, next_before }`. Query `limit` (1 to 200, default 50), `status` (repeat for several), `kind` (`upload`, `ai_pipeline`, ...), `before` (the previous page's `next_before`, which is null on the last page). The cursor orders on created time, ties broken on id. Each job carries `batch_wait` as below. Without `kind` it leaves out the iNaturalist sync that runs at each sign-in (`inat_sync`, `store.UNLISTED_KINDS`), which `GET /api/jobs/{job_id}` still answers |
| `POST /api/jobs/status` | Several of the caller's jobs at once: body `{ job_ids }` (1 to 200 UUIDs), answer `{ jobs }`, each as `GET /api/jobs/{job_id}` gives it, from one database read. A job that is not the caller's, or does not exist, is left out. The upload dock polls with it, one request however many batch jobs an upload made |
| `GET /api/jobs/{job_id}` | Status + `progress`, `message`, `current_phase`, ordered `events[]`, `summary`, and `result` for a job whose answer is data rather than a file (the CamtrapDP import; an upload's says what its AI did, `{ ai: "ran" }`, `{ ai: "queued", ai_job_id }` or `{ ai: "not_run", ai_reason }`, as its final `message` does, #432, with `usual_wait_minutes` as `batch_wait` gives it when the AI job waits for the GPU batch, #602). `batch_wait` is `{ queued_at, usual_wait_minutes, next_run_at }` while the job waits in the queue for the GPU batch on the REANNZ cluster (`WORKER_BACKEND=lambda`), and null once it is leased or when the job does not wait for the batch. `next_run_at` is the scheduled run that takes the job (`BATCH_CRON_UTC_TIMES`, the first at which it has waited `BATCH_MAX_WAIT_MINUTES`), up to an hour in the past while that run starts; the website counts down to it ("in about 18 hours", then "starting now"). `usual_wait_minutes` is the wait the website states when the server has no schedule: `BATCH_MAX_WAIT_MINUTES` plus `BATCH_CRON_INTERVAL_MINUTES` (which must match the cluster's scrontab), rounded up to whole hours, or to 15 minutes below an hour: the code defaults, 60 and 240, give 300, "usually within 5 hours"; dev's and production's 0 and 1140 (cluster runs at 12:00 and 17:00) give "usually within 19 hours" ([settings](deployment-guide.md#aws-and-the-reannz-batch)). `gpu_batch` is true for the whole life of a batch job, which reports every few minutes rather than seconds |

**Status values:** `queued` → `processing` → `completed` · `completed_with_errors` (some items failed —
check `summary`/logs) · `failed` (`error` carries the reason).

**Cluster lease routes** (`/api/worker/*`): the REANNZ batch job's own routes, with a bearer lease
token, outside the OpenAPI document. Every route answers `404` unless `WORKER_TOKEN_SHA256` is set.
Contract: [2026-10_aws-reannz-migration](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts).

---

## Manifest Generation

Build a camera `MANIFEST.zip` firmware package. Async (returns a `job_id`). Prefix `/api/manifest`. Sign-in is optional, except for a project's model or an organisation's own model (see `model_source`). Rate limit 10/minute.

| Method · Path | Description |
|---|---|
| `POST /api/manifest/generate` | Body `ManifestRequest` (`backend/app/schemas/manifest.py`): `model_source` plus the fields that source needs, `camera_type`, `github_branch` (default `main`) → `{ job_id }` |

- **`model_source`:** `My Project` (+ `project_id`, `himax_firmware_id`), which Prepare SD card sends ([AI Model Pipeline](./ai-model-pipeline.md), its "My Project" path) · `Pre-trained Model` (+ `model_name`, `resolution`) · `SenseCap Models` (+ `sscma_model_id`) · `My Organization Models` (+ `org_model_id`) · `No Model`. The older names `project`, `github`, `sscma`, `organisation` and `none` are still accepted. `model_id` and `model_version` (OP 14, OP 15) name the `.TFL`.
- **Who may package which model:** `My Project` needs read access to the project, and `My Organization Models` with a model outside the General organisation needs a role in one of that model's organisations (or `ww_admin`). Both need a signed-in account with a confirmed email that is not the demo: `401` signed out, `403` for an unconfirmed email or the demo, `404` without access or for an unknown model. A General organisation model, `Pre-trained Model`, `SenseCap Models` and `No Model` need no sign-in. The job belongs to the signed-in caller (`authz.assert_manifest_access`).
- **GitHub models:** Person Detection `96x96`. The YOLOv8/YOLOv11 detection and pose entries are registered but blocked (the device can only run classifiers; see [AI Model Pipeline](./ai-model-pipeline.md#pre-trained-model-github-zoo)), and `GET /api/models/pretrained/catalog` omits them.
- **`camera_type`:** default `Grove Vision AI V2`; the per-camera settings are keyed `Raspberry Pi` and `HM0360` (`backend/app/registries/camera_configs.py`).

> **Async pattern** (all job-returning endpoints): `POST …` → `{ job_id }`, then poll
> `GET /api/jobs/{job_id}` until `completed`, then download from its `result_url`.

---

## Model Conversion

Edge Impulse → Vela (Ethos-U55) conversion + registration. Async. `multipart/form-data` for uploads.
Architecture: [AI Model Pipeline](./ai-model-pipeline.md). Prefix `/api/models`.

| Method · Path | Auth | Description |
|---|---|---|
| `POST /api/models/convert` | JWT · org-manager · confirmed email | Upload + convert a model file (`.zip`/`.tflite`/`.cc`, ≤50 MB), form `file`, `model_name`, `description?`, `organisation_id?` → `{ job_id, model_id }`. A ZIP may unpack to at most 20,000 files and 1,024 MB, and no file over 1 MB may be compressed more than 100 to 1 (`domain/zip_limits.py`); one over a limit fails the job with the limit in `error` |
| `POST /api/models/pretrained` | JWT · org-manager · confirmed email | Download + register a zoo model — body `{ source_type: "pretrained"\|"sscma", architecture?, resolution?, sscma_uuid?, model_name?, … }` |
| `GET /api/models/pretrained/catalog` | None | Built-in pretrained registry (architectures, resolutions, labels) |
| `GET /api/models/sscma/catalog` | None | SSCMA model catalog (cached 1 h) |
| `GET /api/models/managed-orgs` | JWT | Orgs where the user is `organisation_manager` |
| `GET /api/models/{model_id}/label-map` | JWT, read as the caller (RLS) | What a model's classes assert → `{ model_id, name, labels, label_map, predicts, problems }`. `label_map` is the stored map with `predicts` filled in for targets that predate it; `predicts` lists what the valid targets predict (`taxon`, `type`); `problems` is LM-10 over the stored map, empty when valid. 404 for a model the caller cannot see. Rules: [AI Model Pipeline, what a class predicts](./ai-model-pipeline.md#what-a-class-predicts-lm-10) |
| `PUT /api/models/{model_id}/label-map` | JWT, written as the caller (RLS: org-manager), not the demo | Save a model's whole label map, body `{ label_map }` → the same shape as the GET. A map that breaks LM-10 is a 422 with `detail: { message, problems: { <label>: <problem> } }` and nothing is written; a map the database's LM-10 CHECK refuses is the same 422 with the database's message and empty `problems`. 403 when RLS refuses the write, 404 for a model the caller cannot see |
| `GET /api/models/train/status` | JWT | Whether training is on (`FF_MODEL_TRAINING_ENABLED`), the trainer `mode` (`edge_impulse` \| `export_only`) and the dataset limits the UI validates against |
| `POST /api/models/train` | JWT (verified) · org-manager, 10/min | Train a Species Brain from an Annotations selection. Body `{ media_ids, model_name, classes: [{ label, scientific_name, … }], include_background?, background_label?, image_size? (96\|160), colour?, epochs?, organisation_id? }` → `{ job_id, model_id, mode, poll_url }`. Every image must be in a deployment the caller can read. See [species-brain-training-spec](../development%20reports/species-brain-training-spec.md) |

---

## EXIF Parsing

Parse EXIF from uploaded JPEGs (sync). No auth. `multipart/form-data`. Prefix `/api/exif`. Drives the
image-upload pipeline — see [03-DATA-AND-SYNC](../onboarding/03-DATA-AND-SYNC.md).

| Method · Path | Description |
|---|---|
| `POST /api/exif/parse` | Form `files[]` (+ optional `paths[]`, `archive`, `assigned_deployment_id`, `run_ai`) → per-file parsed EXIF; buffers bytes in the object store (`OBJECT_STORE_BACKEND`) + enqueues the upload job, which archives the originals to S3 (`S3_BUCKET`). Photos are stored only in deployments the caller can **write** to (see [Access](#access)): the others are listed in `upload_job.blocked_deployments`, with `reason: "no_access"` when nothing was stored, and an `assigned_deployment_id` the caller cannot write to is ignored. `auto_create_deployment` needs write on `project_id`. `assigned_deployment_id` binds photos that carry no valid deployment ID; `run_ai` (default `true`) gates the post-upload AI pipeline + Wildlife Brain. `archive=true` stores the photos. Response `upload_job` tells you whether anything was actually stored, clients **must** treat `{enabled: false}` (`reason: server_disabled` = nowhere to archive, `settings.archive_enabled` false because `S3_BUCKET` is unset; or `not_requested`) and `{status: "skipped", reason: "no_deployment_id"}` as *nothing saved* (media rows are only created by the upload job); `{status: "error"}` = not authenticated; otherwise it carries the enqueued `job_id`. WW500 test photos (EXIF `Make` "Wildlife.ai" with no `Deployment_ID`, or the all-zero id) are never stored, even under `assigned_deployment_id`; their image entries carry `exif.test_photo: true`, and `test_photos_skipped` counts them in the response and the job summary (ww-website#287). A call takes at most 500 photos (`MAX_UPLOAD_IMAGES_PER_REQUEST`), 50 without sign-in, and 25 on AWS, where a request has 30 s; body files and `files_key` count together, before any key is read, and more answer `403 IMAGE_LIMIT_EXCEEDED` |

**Key extracted fields:** `deployment_id` (firmware tag `0xF200` → `UserComment` → `Custom_Data`),
`latitude`/`longitude` (GPS DMS→decimal), `date` (Original → Create → DateTime), `Make`/`Model`,
and `temperature_c`/`battery_pct` (parsed from `UserComment` telemetry). The full set lands in
`media.exif_metadata`.

---

## Uploads

How this server takes uploaded files. JWT. Prefix `/api/uploads`. On an S3-backed server
(`OBJECT_STORE_BACKEND=s3`, the AWS Lambda backend, whose request bodies are capped near 6 MB)
the browser sends each file to the bucket on a presigned POST, then calls the upload endpoint
with keys instead of bytes; `apiClient.upload` does this through `frontend/src/lib/objectStoreUpload.ts`.

| Method · Path | Description |
|---|---|
| `GET /api/uploads/config` | `{ mode: "s3" \| "multipart", max_bytes: { photos, camtrapdp, model } }` |
| `POST /api/uploads/presign` | Not the demo, a confirmed email, 120 a minute. Body `{ purpose: "photos" \| "camtrapdp" \| "model", files: [{ name, size, content_type? }], deployment_id? }`, 1 to 500 files → `{ upload_id, files: [{ key, url, fields }] }`: one presigned POST per file under `incoming/<user>/<upload_id>/`, valid 15 minutes. `deployment_id`, the deployment the photos are assigned to (the website sends the form's `assigned_deployment_id`), needs **read** (see [Access](#access)) and answers `409 PROJECT_ARCHIVED` in an [archived project](#archived-projects). `404` on a server that takes request bodies, `413` when a file is over its purpose's cap |
| `POST /api/uploads/already-uploaded` | Body `{ deployments: [{ deployment_id, file_hashes: [...] }] }`, at most 5,000 hashes in all → `{ already_uploaded: [hash] }`: the hashes that already have a media row in their deployment, soft-deleted rows included. Each hash is `media.file_hash`, the SHA-256 hex digest of the photo's bytes followed by its deployment id. Deployments the caller cannot upload to are left out. A lookup that fails is left out too, so the answer can only undercount. `413` above 5,000 hashes. The Upload data page asks it before an upload starts (#749) |

The upload endpoints take the keys as form fields, after or instead of files: `files_key` (one per
file) on `POST /api/exif/parse`, `file_key` on `POST /api/camtrapdp/import` and
`POST /api/models/convert`. A key needs a signed-in caller and must sit under the caller's own
`incoming/` prefix (`403` otherwise, `404` when nothing was uploaded there, `400` on a server
without S3). Objects under `incoming/` expire after a day.

---

## iNaturalist Integration

Connect with a pasted personal token + observation publish/poll. Gated by
`FF_INAT_ENABLED` (`FEATURE_DISABLED` when off). JWT unless noted.
The routes that store or use a person's token (`/token`, `/status`, `/publish`) answer `503`
with the reason when `INAT_TOKEN_KEY`, which keys the
token encryption ([deployment guide](deployment-guide.md#inaturalist)), is missing or shorter than
32 characters (`services/inat_oauth.py::token_key_problem`).
Prefix `/api/inat`. The Annotations bulk "Upload to iNaturalist" / "Sync IDs" flows build on these —
see [05-ANNOTATION-WORKFLOW](../onboarding/05-ANNOTATION-WORKFLOW.md).

| Method · Path | Auth | Description |
|---|---|---|
| `POST /api/inat/token` | JWT | Connect with a personal API token pasted from iNaturalist, body `{ api_token }`; checked against iNaturalist, then stored encrypted. It lasts about 24 h, then `/status` reads not connected until a new one is pasted. The only way to connect: the OAuth sign-in went in [#562](https://github.com/wildlifeai/ww-website/issues/562) |
| `GET /api/inat/status` | JWT | Connection status (`connected`, `inat_username`, …) |
| `POST /api/inat/disconnect` | JWT | Revoke stored tokens |
| `POST /api/inat/publish` | JWT · write | Only photos in projects the caller can **write** to are published, `403` when that is none of them. **Publish WW media to iNat**: consolidates bursts by temporal gap, leaves out a photo whose card label is not an animal or that any row says shows a person, proxy-uploads photos. Body `{ media_ids, gap_seconds?, geoprivacy? }` (default `obscured`) → `observations_created`, `photos_uploaded`, `skipped_*`, `errors`, `remaining_media_ids`. It starts no photo after about 15 s and gives each iNaturalist step (an observation, or one photo's read and upload) at most 10 s, none past 25 s, so it answers inside API Gateway's 30 s on AWS; a step that runs out counts as failed. It hands back the photos it did not reach: send them again (`useINat().publish` does, showing the photos reached after each round) and a burst carries on in the observation it started. A burst holding a photo the caller already published joins that photo's observation |
| `POST /api/inat/sync` | JWT | Starts `sync_inat_job` and returns `{ job_id }`; poll `GET /api/jobs/{id}`, whose `message` gives the progress and, once `completed`, the counts. On AWS the job runs on the `cpu` function, elsewhere in the API process. **Pull community IDs back**: polls `quality_grade` and the community taxon of the caller's published observations and updates their `inat_observations` rows: `sync_status` (the badge), `community_taxon` and `community_taxon_id`. A research-grade community ID also goes on each photo of the observation as one `source_type='inaturalist'` row, never a verdict ([step 3](../development%20reports/inaturalist-integration.md#6-sync-back-phase-4)). The job ends with `Synced <updated> of <checked>: <research> research grade, <disagreement> disagreement, <community_ids> with a community ID.` |
| `GET /api/inat/taxa/search` | JWT | iNat taxa autocomplete — backs the `SpeciesPicker` alongside the local `taxa` table |
| `POST /api/inat/taxa` | JWT | Register an iNat taxon + its lineage locally, returning a real `taxon_id` |

> Publish/sync design detail: [inaturalist-integration](../development%20reports/inaturalist-integration.md).
> The picker flow is in [05-ANNOTATION-WORKFLOW](../onboarding/05-ANNOTATION-WORKFLOW.md#speciespicker-taxon-validation).

---

## AI Pipeline

Run inference on a deployment. JWT required. Prefix
`/api/pipeline`. Architecture: [04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md).

| Method · Path | Description |
|---|---|
| `POST /api/pipeline/run` | **Write** (see [Access](#access)). Queue a pipeline run, body `{ deployment_id, steps?, confidence_threshold?, config?, only_unannotated? }`. Steps: `media_prep`, `gemini_presence`, `speciesnet`, `animal_crop`, `bioclip`, `evidence_fusion` (`custom` is refused, `INVALID_REQUEST`, and so is `speciesnet` while `FF_SPECIESNET_ENABLED` is off, as in a local `.env`, or on a backend that would run it itself without the `speciesnet` package); after them the run adds the steps an upload's run builds from the flags (`gemini_presence`, `evidence_fusion`, never `media_prep`), evidence fusion last. Answers at once with `{ job_id, status: "queued", deployment_id }`; follow it with `GET /api/jobs/{job_id}` (kind `ai_run`). The job writes the observations and an `annotation_run`; on AWS it waits for the next REANNZ GPU batch. Error `PIPELINE_BUSY` (retryable) when an AI job is already queued or running on the deployment |

> The pipeline also runs **automatically after upload** (`auto_annotate_deployments`) — the endpoints
> above are the manual trigger. Step set + auto-run details: [04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md).

---

## Media Registry

Image serving, thumbnails/crops, and bulk media operations. JWT required. All return
the standard `ApiResponse` envelope.

| Method · Path | Description |
|---|---|
| `GET /api/media/{media_id}/image` | Serve/proxy a media image (`?size=thumb\|full`); resolves public files / signed URLs. Needs the Bearer header, so a plain `<img>` cannot load it. With the S3 object store (AWS), an `s3://` original, or any other over 4 MiB (more than Lambda can answer, kept a day under `buffer/media/`), is a `307` to a presigned URL valid `S3_PRESIGN_GET_SECONDS` (5 minutes); everything else comes back as bytes |
| `POST /api/media/{media_id}/observations/{observation_id}/crop` | **Write** (see [Access](#access)), demo refused, behind `FF_LABEL_CHECKS_ENABLED` ([#449](https://github.com/wildlifeai/ww-website/issues/449)). The viewer calls it after a person's box is drawn, moved or removed, and after its undo: crops the photo to the row's box into `observations.crop_url` (`crops/{deployment}/{media}/{observation}.jpg` among the renditions, served from `RENDITIONS_BASE_URL`), or clears it when the row has no box, and clears the photo's fingerprint so the next Wildlife Brain run takes the new crop. → `{ observation_id, crop_url }`. `NOT_FOUND` envelope for an observation that is not a live person's row of the photo, `CROP_FAILED` (retryable) when the photo could not be read or the crop stored |
| `POST /api/media/thumbnails/{deployment_id}` | Make the missing thumbnails/previews for a deployment (async job, in the caller's job list, progress per 25 photos). The grid's Retry on a "No thumbnail" card calls it, and the grid calls it once by itself per deployment. An upload makes its own photos' thumbnails without it. Rate limit 6/minute |
| `DELETE /api/media/batch` | Soft-delete media by id list, body `{ "media_ids": [...] }`. Runs as the caller, so RLS changes only photos they uploaded (while at least `project_member`) or any photo in a project they administer; other ids, and ids already deleted, are skipped without an error. Returns `{ deleted, requested, deleted_at, deleted_ids, skipped_ids }`; `deleted_at` is shared by the batch, for Undo. `POST /api/media/batch/restore` (body `{ media_ids, deleted_at }`) undoes it under the same rule and returns `{ restored, restored_ids, skipped_ids }` |
| `POST /api/media/run-selected` | **Write** per photo (see [Access](#access)): photos the caller cannot change are left out, `403` when that is all of them. The grid's *Run AI again*: body `{ media_ids (up to 200), steps?, confidence_threshold? }`, steps as for `POST /api/pipeline/run` (default `["speciesnet"]`, at least one), with the same flag-built steps added after them. Answers at once with `{ job_id, status: "queued", deployment_ids, media_count }`: one `ai_run` job runs the steps on those photos only, with `only_unannotated` off, so a model skips only the photos it has done itself and those with a human verdict. On AWS it waits for the next REANNZ GPU batch. `PIPELINE_BUSY` (retryable) while an AI job is queued or running on any of their deployments; `INVALID_REQUEST` for `speciesnet` where `POST /api/pipeline/run` refuses it |

---

## Deployments

Deployment helpers used by the upload flow and Insights. JWT required. Prefix `/api/deployments`.

| Method · Path | Description |
|---|---|
| `POST /api/deployments` | **Write** on the project (see [Access](#access)), the deployments INSERT policy's rule. Create a deployment (+ placeholder device) in it: body `{ project_id, name?, id?, location_name?, latitude?, longitude?, deployment_start?, deployment_end? }`. Backs the "assign/create a deployment at upload" flow: pass the new id as `assigned_deployment_id` to `/api/exif/parse` to bind photos that carry no valid deployment ID. `id` (a UUID) creates the row under the id the camera stamped into the photos' EXIF, so the phone that configured the camera converges on it when it syncs; `400` if not a UUID, `409` if it already exists |
| `PATCH /api/deployments/{deployment_id}/location` | Correct a deployment's location as the signed-in user (Edit location on Insights and Realtime, #582). Body `{ location_name, location_description, latitude, longitude, altitude, accuracy }`, every field written, so `null` clears it; `timezone` is recomputed from the coordinates. Calls ww-backend's `set_deployment_location` on the caller's client, so any project member may correct it, an ended deployment too, and the database records who and when. Where that function does not exist yet (`PGRST202`), it falls back to a table UPDATE that RLS allows only to the creator while still a project member, or a project admin. Not for the demo account. `403` when refused, `404` when the caller cannot see the deployment, `422` for an invalid body or a value the database refuses. Returns the stored location columns with `location_changed_by`, `location_changed_at` (null on the fallback) and `applied` (false when a later correction, made in the app, already stands: the columns are that one) |
| `POST /api/deployments/validate` | Resolve deployment ids to `valid` / `no_access` / `not_found`: the upload pre-check behind "Where these photos will go". Accepts full UUIDs (from EXIF `0xF200`) and 8-hex card-folder prefixes. Body `{ "deployment_ids": ["e10f7c43-…", "7785FABB", …], "photo_counts"?: { "7785FABB": 120 } }`, the photos per 8-hex claim key. At most 200 claims a call (`422` above it) and 60 calls a minute an account; a claim that is neither a UUID nor 8 hex digits is `not_found`. When a claim is `no_access`, or `valid` (the page sends only claims outside the projects it can upload to, so a project the caller only views), it logs one `upload_skipped_for_access` line with the user id and `no_access` / `view_only` maps of claim key to photo count, so skipped uploads can be counted |
| `DELETE /api/deployments/batch` | Soft-delete deployments and their media and observations, body `{ "deployment_ids": [...] }`, at most 500. The database decides and cascades: each id goes through `soft_delete_deployment` as the caller, which allows the deployment's creator while a `project_member`, a `project_admin` of the project, or `ww_admin`. Returns `{ deleted_at, deployment_ids, refused_ids }`; ids the caller cannot see are skipped, and `403` when every visible id was refused. `deleted_at` is shared by the whole batch, for Undo |
| `POST /api/deployments/batch/restore` | Undo that delete, body `{ deployment_ids, deleted_at }` (at most 500 ids; `deleted_at` with a time zone offset, `422` otherwise). Each id goes through `restore_deployment` as the caller under the same rule, which clears exactly that `deleted_at` on the deployment and its media and observations. Returns `{ restored, refused_ids }`; unknown ids and ids with nothing deleted at that time are not counted, and `403` when nothing was restored and something was refused. `409` naming the camera when an open deployment's camera has since got another open deployment (one per camera, ww-backend #320): that deployment stays deleted, the others are restored, and the detail says how many |
| `POST /api/deployments/fill-timezones` | Store the time zone of each listed deployment that has coordinates and none, body `{ "deployment_ids": [...] }` (UUIDs, at most 500, `422` otherwise). Any signed-in user, the demo account included: the read runs as the caller, so only deployments they can see are filled, and the write (service role) only sets an empty `timezone` from the row's own coordinates. The Insights and Media pages call it for the deployments they show without a zone (#309). Returns `{ deployment_id: zone }` for the ones filled |
| `POST /api/deployments/backfill-timezones` | System admins only (`403` otherwise, demo included). Derive `deployments.timezone` from GPS for rows missing it, across every organisation (idempotent) |

---

## CamtrapDP Import

Prefix `/api/camtrapdp`.

| Method · Path | Description |
|---|---|
| `POST /api/camtrapdp/import` | A confirmed email, 5 a minute. Needs an active `organisation_member` or `organisation_manager` role, the rule for creating a project; the new project goes in that organisation. Not the demo. Import a CamtrapDP `.zip` of at most 50 MB (`413` above): multipart `file` or `file_key` ([Uploads](#uploads)), `annotation_mode` (default `final`), `run_ai` (default `false`) → `{ job_id }`. The package is kept in the object store (`503` on a server without one) and the job `import_camtrapdp_job` creates deployments + media + observations, on the `cpu` function on AWS and in the API process locally. Poll `GET /api/jobs/{id}`: `message` names the step; once complete, `result` is `{ project_id, project_name, deployments_imported, media_imported, observations_imported, warnings, archive, ai_job_id }` (at most 100 warnings, then a count), and the status is `completed_with_errors` when there are warnings. A package that cannot be read, or a database error, fails the job with the reason in `error`. Input limits on what the package unpacks to (`domain/zip_limits.py`), checked before anything is read, each failing the job with the limit in `error`: at most 20,000 files and 300 MB in all, `datapackage.json` at most 1 MB, each CSV at most 100 MB, each photo or video at most 50 MB, no file over 1 MB compressed more than 100 to 1, and at most 200,000 rows across the three CSVs. `annotation_mode=final` treats the package as a finished dataset (provenance mapped from `classificationMethod`; media with no observation get a reviewed `blank`); `unprocessed` leaves unlabelled media bare as work to do. `run_ai=true` additionally runs SpeciesNet + Wildlife Brain on the image-backed imported deployments → `result.ai_job_id`. Each `cameraID` becomes a placeholder device whose `bluetooth_id` is a uuid5 of the importing organisation and the name, so a re-import by that organisation reuses it and no other organisation does; the device carries no `organisation_id` (cameras belong to no organisation, ww-backend#346). A camera keeps one open deployment (no `deploymentEnd`, ww-backend #320): a further open one, from the package or an earlier import, gets a placeholder device of its own and a warning naming the camera and the deployment |

> An API key starts the same export with `POST /api/v1/export/camtrapdp` (see [Public Data API](#public-data-api-v1)).

---

## CamtrapDP Export

Prefix `/api/exports`. JWT required, except the signed download link. Without an object store for the ZIP the start route answers
`FEATURE_DISABLED`, and the Download CamtrapDP buttons then fall back to the Edge Function's metadata-only ZIP.

| Method · Path | Description |
|---|---|
| `POST /api/exports/camtrapdp` | Start an export of one project with its original photos (#328). Body `{ project_id, deployment_ids?, date_from?, date_to? }`, the filters of ww-backend's `export-camtrap-dp`. Returns `{ job_id }`; poll `GET /api/jobs/{id}`. The job calls the function as the caller, so its `project_viewer` check decides (viewers and organisation managers export too, ww-backend #331); `404` here when the project is in another organisation, `403` for the demo account. Each original goes into the ZIP at the `media/<deploymentID>/<mediaID>.<ext>` path media.csv gives it, read from the archive (S3) with three tries; one that cannot be read stays in media.csv and is named in `datapackage.json`'s description, and the job ends `completed_with_errors`. The ZIP goes to the object store as `exports/<job_id>.zip` (in `S3_BUCKET` on AWS), `result_url` is a read-only link valid for 24 hours that needs no sign-in (on S3 the signed download route below, or a presigned GET while `EXPORT_LINK_SECRET` is unset; a `file:` URL on the `local` backend), and on S3 a lifecycle rule deletes the ZIP 7 days after it is written. Without an object store for the ZIP (`S3_BUCKET` on `s3`; `settings.object_store_configured`) the route answers `FEATURE_DISABLED`, and the website falls back to the metadata-only package. Refused above `CAMTRAPDP_EXPORT_MAX_BYTES` (default 4 GiB). Rate limit 5/minute |
| `GET /api/exports/camtrapdp/{job_id}/download` | The export's `result_url` on S3 once `EXPORT_LINK_SECRET` is set (#462). No sign-in: the query `name`, `expires` (Unix seconds) and `sig` are the authorisation, `sig` being the hex HMAC-SHA256, keyed with `EXPORT_LINK_SECRET`, of the job id, `name` and `expires`. Each open answers `307` to a fresh presigned GET of `exports/<job_id>.zip` that saves as `name` and lasts `S3_PRESIGN_GET_SECONDS` (300 s), so the link works its whole 24 hours even though a presigned URL dies with the Lambda role session that signed it. `403` for an expired, altered or malformed link, with no reason; `404` on another backend or with the secret unset |

---

## Reports

Prefix `/api/reports`. JWT required, the demo account included: it only reads. Gated by
`FF_GBF_REPORT_ENABLED`, off by default (`FEATURE_DISABLED`).

| Method · Path | Description |
|---|---|
| `GET /api/reports/gbf?project_ids=<id>,<id>&from=<date>&to=<date>` | The GBF contribution report (#371): what the projects contribute to targets 6, 4, 20, 21, 22, 3 and 2 of the Global Biodiversity Framework over UTC days `from` to `to`, both included. Needs the [project viewer](#access) level on every project, `404` otherwise and for a deleted one; `422` for a malformed id or `from` after `to`. Returns `{ method_version, period: { from, to }, projects: [{ id, name }], camera_nights_by_month: [{ month, camera_nights }], target_6, target_4, target_20, target_21, target_22, target_3, target_2 }`. `target_6` (invasive species) and `target_4` (IUCN Vulnerable or worse) are each `{ sites_monitored, species_recorded, species }`, every species `{ taxon_id, scientific_name, common_name, conservation_status, invasive, detections, rate, sites_with, monthly: [{ month, detections, rate }], first_detections: [{ deployment_id, deployment_name, date }] }`, highest rate first; a species can be in both. `target_20` is `{ cameras, sites, camera_nights, photos, photos_with_ai, photos_reviewed }` and `target_22` is `{ reviewers }`, a count. `target_21` is `{ reviewed_detections, datasets }`, a dataset per project `{ project_id, project_name, dataset_key, status, title, doi, published_records, last_published, reviewed_detections }` with `status` `published`, `not_published` (no key), `not_found` or `unavailable`: GBIF's answers are cached for a day and a GBIF failure never fails the report (#373). `target_3` (inside a protected area: DOC's Public Conservation Land) and `target_2` (in the projects their admins mark as restoration sites, `projects.restoration_site`) are each `{ camera_nights, photos, sites_monitored, species_recorded, species }`, the species invasive or threatened, each once; `target_2` adds `projects`, those restoration sites, `[{ id, name }]`. Both are `null` where the database's `gbf_report_counts` has no `p_area` yet (ww-backend#442, #374). The photos and camera-nights are counted in the database by ww-backend's `gbf_report_counts`, called as the caller (#456, ww-backend#453), which also names the deployments inside each area; sites and cameras come from those deployments, every live one of the projects for the whole report. Where the function does not return camera-nights or those deployments yet, each is worked out as before: from the deployments' dates, and Target 3's deployments as those inside with photos in the period. The definitions (photo verdict, detections by the 30-minute rule, first detections, camera-nights, rate per 100 camera-nights, sites) are in `domain/gbf_report.py`. Rate limit 10/minute |

---

## Wildlife Brain — Embeddings & Clustering

DINOv3 embeddings → UMAP → HDBSCAN clustering → vector-store similarity, and review. JWT required.
Prefix `/api/brain`. Architecture: [04-AI-PIPELINE](../onboarding/04-AI-PIPELINE.md).

> **Vector store:** these endpoints are backed by **`pgvector` in Supabase** (live since 2026-07-09) —
> vectors live in `media_embeddings.embedding`, searched via the `match_media_embeddings` RPC. The former
> **Qdrant** container has been **removed**; see
> [deployment guide → Vector Store](deployment-guide.md#vector-store--pgvector-supabase).
> pgvector inherits Supabase PITR, so there is no separate vector snapshot or backup route.

| Method · Path | Description |
|---|---|
| `POST /api/brain/embed/{deployment_id}` | **Write** (see [Access](#access)). Embed + cluster a deployment, as a GPU job; the website groups by itself after each AI run and nightly (#652), so its UI no longer calls this: in the REANNZ batch under `WORKER_BACKEND=lambda`, in-process otherwise. A process that can't embed (no ML stack, `HF_TOKEN` or GPU) fails the job with the reason and writes no run |
| `GET /api/brain/clusters/{deployment_id}` | Clusters from the deployment's latest embedding run → `{ embedding_run_id, clusters, photos, crops }`. With no run yet, `photos` and `crops` count its live photos and those with an animal crop, for the Clusters page's reason ([#652](https://github.com/wildlifeai/ww-website/issues/652)); both null once it has a run |
| `GET /api/brain/clusters/{deployment_id}/labels` | The species each listed cluster's members carry ([#450](https://github.com/wildlifeai/ww-website/issues/450)): `?ids=` 1 to 50 cluster assignment ids (a cluster of another deployment is left out) → `{ clusters: [{ id, mixed, labels: [{ scientific_name, vernacular_name, taxon_id, photos, unreviewed }] }] }`. A member's label is its photo verdict, animal labels only; `unreviewed` counts the members no person has ruled on, which a confirm relabels; `mixed` when two labels are neither the same taxon nor a broader or narrower name of each other (lineage from `taxa`, by name for a label without a `taxon_id`) |
| `POST /api/brain/clusters/multi` | Demo refused. Aggregate clusters across deployments, body `{ "deployment_ids": [...], "media_ids": [...], "min_confidence": 0 }`, at most 1,000 deployments; returns every `clusters` row, and `media_clusters` (media→cluster map) and `outlier_media_ids` for `media_ids` only, the grid's page, so the answer grows with the page, not the deployments ([#474](https://github.com/wildlifeai/ww-website/issues/474)). Up to 1,000 ids, more answers `422`; an id that is not a UUID is skipped |
| `GET /api/brain/umap/{deployment_id}` | Persisted 2-D UMAP scatter coordinates |
| `GET /api/brain/similar/{media_id}` | Nearest neighbours (`?n=20`, 1 to 100) among the photos of the anchor's organisation, in deployments the caller can read. `NOT_FOUND` envelope when the photo has no embedding |
| `POST /api/brain/clusters/{cluster_assignment_id}/confirm` | **Write** (see [Access](#access)), demo refused. Confirm a cluster as a taxon: body `{ taxon_id?, scientific_name?, vernacular_name? }`. Adds a human row (carrying the run and cluster id) for each member with no human verdict yet; a member a person already labelled is skipped, so a cluster never overwrites a person's label (UI audit decision 2). → `{ cluster_assignment_id, observations_created, observation_ids, skipped }`. `ALREADY_CONFIRMED` envelope for a confirmed cluster |
| `POST /api/brain/clusters/{cluster_assignment_id}/unconfirm` | **Write**, demo refused. Undo a confirm: deletes the human rows with the cluster's deployment, run and cluster id that still carry its label (a row a person has relabelled since stays), and sets the cluster back to `open` with no taxon, `confirmed_by` or `confirmed_at`. → `{ cluster_assignment_id, observations_deleted, kept }`. `NOT_CONFIRMED` envelope for a cluster that is not confirmed |
| `GET /api/brain/embedding-runs/{deployment_id}` | List embedding runs (model version, status, image count) |
| `POST /api/brain/reprocess/deployment/{deployment_id}` | **Write** (see [Access](#access)). Supersede current runs and re-embed a deployment. The worker checks it can embed first, so a failed check leaves the current clusters in place |
| `POST /api/brain/reprocess/project/{project_id}` | **Write** (see [Access](#access)). Reprocess every deployment in a project. Under `WORKER_BACKEND=lambda` the job queues one deployment reprocess (kind `ai_reprocess`) per deployment for the REANNZ batch and completes, its `result` `{ job_ids }`; each of those finishes after the next GPU run ([#464](https://github.com/wildlifeai/ww-website/issues/464)) |
| `POST /api/brain/reprocess/all` | System admins only. Platform-wide re-embed: the default dry run returns a cost estimate; `confirm=true` executes, under `WORKER_BACKEND=lambda` as one deployment reprocess per live deployment, as for a project |

### Review

Same prefix, no flag.

| Method · Path | Description |
|---|---|
| `POST /api/brain/review/{media_id}` | **Write** (see [Access](#access)), demo refused, no flag. Record a reviewer decision (`approve` / `reassign` → `human_reviewed`, `expert` → `expert_reviewed`) as the photo's human row: added when it has none, updated when it has one |
| `POST /api/brain/review/batch` | **Write** per photo, demo refused, no flag. One decision on up to 500 photos: body `{ media_ids, decision: 'reassign' \| 'expert', taxon_id?, scientific_name?, vernacular_name? }` (`reassign` needs `taxon_id` or `scientific_name`; more than 500 is `422`). The same meaning as the per-photo route, written in chunks of 50. Without a species, `expert` keeps a photo's own label and changes its status. Photos the caller may not change are skipped, `403` when that is all of them. → `{ created, updated, observation_ids, skipped: [{ media_id, reason: 'not_writable' \| 'not_found' }] }` |

---

## Label Checks

Flags on labels that look wrong next to the DINOv3 fingerprints around them
([#448](https://github.com/wildlifeai/ww-website/issues/448), design and decisions in
[label checks](../development%20reports/2026-11_label-checks.md)). JWT required; gated by
**`FF_LABEL_CHECKS_ENABLED`** (off: `FEATURE_DISABLED`). The flags themselves are ww-backend's
`label_checks` rows, which the website reads and marks checked through PostgREST under their RLS.

| Method · Path | Description |
|---|---|
| `GET /api/label-checks/{project_id}` | Read access. The project's flags in numbers → `{ open: { odd_one_out?, look_alike?, more_specific? }, checked, relabelled, computed_at }`: `checked` against `relabelled` is the feedback that sets the slider's default (decision 15). Also the website's probe for the flag |
| `POST /api/label-checks/{project_id}/recompute` | **Write** (see [Access](#access)), demo refused, 6 a minute. Recompute the project's flags now, as a `label_checks` job (CPU: the `cpu` function on AWS) → `{ job_id, status: 'queued', project_id }`. It also runs after each Wildlife Brain run and nightly |

---

## Public Data API (v1)

Token-authenticated **read** API for external integrations. Data endpoints authenticate with an
**`X-API-Key`** header (not the JWT); the key-management endpoints use the normal JWT. Gated by
**`FF_PUBLIC_API_ENABLED`**; while it is off the data endpoints answer 404 and the key-management
endpoints answer a `FEATURE_DISABLED` error. Prefix `/api/v1`. For partners, with curl examples:
the [Public API guide](./public-api-guide.md).

**API keys** belong to one organisation. Only an `organisation_manager` of that organisation
(`scope_type = 'organisation'`) may create, list or revoke them, and the caller names the
organisation (`organisation_id`) on every call. Its `organisation_member`s and system-scope roles,
`ww_admin` included, get 403; anyone else gets 404, so other organisations cannot be probed. The demo
account cannot create or revoke. Organisation managers do this in Settings, Integrations.

- A key is `ww_live_` plus 32 hex characters. It is returned once, at creation. ww-backend's
  `api_keys` table stores only its SHA-256 hex and the first 16 characters (`key_prefix`).
- `scopes` needs at least one of `deployments:read`, `devices:read`, `telemetry:read`,
  `observations:read`, `export:camtrapdp`, `models:read` (no endpoint yet). `expires_at` is
  optional and must be in the future; a time without a zone is read as UTC.
- A missing, revoked or expired key gets 401, a key without the endpoint's scope 403. Each
  accepted call sets the key's `last_used_at`.
- **Organisation scoping.** The queries run with the service role, so `domain/public_api.py` is
  what keeps organisations apart. A deployment's organisation is its project's; deleted rows, and
  rows under a deleted deployment or project, are left out. Another organisation's id answers 404.
- **Paging.** The lists take `limit` (at most 1,000, PostgREST's row cap, so one page is one
  request; more answers 422) and `offset`, and return `meta.total` and `meta.page`.
- **Rate limit** per key, not per address: `PUBLIC_API_RATE_LIMIT_PER_MINUTE` (default 60) calls a
  minute across the data endpoints, and 5 exports a minute. Over it: 429 with `Retry-After`.
  Counted in the slowapi limiter's storage, so per API process.

| Method · Path | Auth | Description |
|---|---|---|
| `POST /api/v1/api-keys` | JWT · organisation manager | Create a key. Body `{organisation_id, name, scopes, expires_at?}`; the raw key is in `data.key`, **once** |
| `GET /api/v1/api-keys?organisation_id=` | JWT · organisation manager | List the organisation's unrevoked keys: name, `key_prefix`, scopes, created, last used, expiry. Never the key or its hash |
| `DELETE /api/v1/api-keys/{key_id}?organisation_id=` | JWT · organisation manager | Revoke a key (sets `revoked_at`); 404 if the organisation has no such unrevoked key |
| `GET /api/v1/deployments` | `X-API-Key` · `deployments:read` | Deployments in the organisation's projects, newest first, with `project_name`, `device_name` and `status` (`planned`, `started`, `ended`). Filters `?project_id=&status=&limit=&offset=` |
| `GET /api/v1/deployments/{deployment_id}` | `X-API-Key` · `deployments:read` | One of those deployments |
| `GET /api/v1/devices` | `X-API-Key` · `devices:read` | The cameras deployed in the organisation's projects: every live camera with at least one deployment, open or ended and not deleted, in a live project of the organisation, the project rule telemetry follows. Cameras belong to no organisation (ww-backend#346), so a camera lent to another organisation's project is in both lists. `id`, `name`, `bluetooth_id`, `device_eui`, `created_at`, newest registered first (`created_at`, then `id`). `?limit=&offset=` |
| `GET /api/v1/devices/{device_eui}/telemetry` | `X-API-Key` · `telemetry:read` | The camera's `lorawan_messages` whose deployment is in one of the organisation's projects (ww-backend#323), newest first, with each message's decoded values from `lorawan_parsed_messages` (`TELEMETRY_FIELDS` in `domain/public_api.py`): `battery_level`, `battery_mv`, `sd_free_pct`, `temperature_c`, the health fields `self_test_bits`, `last_reset_reason`, `reset_count`, `hours_since_reset` and `ai_failures`, and `model_output`, null where the message did not carry one. No health state: ww-backend works it out per deployment, not per message (#427). `?date_from=&date_to=&limit=` (≤ 1,000). An EUI with none answers `[]` |
| `GET /api/v1/observations` | `X-API-Key` · `observations:read` | One verdict per live photo with at least one live observation other than its iNaturalist community ID (#123), chosen as the grid's `photoVerdict` chooses it (#170; `photo_verdict` is its port): the label fields of the observation the card shows, `is_empty`, and `human_reviewed` when any observation is reviewed. Photos in `media.created_at` then `id` order, their observations in `created_at` order. `?project_id=&deployment_id=&limit=&offset=` |
| `POST /api/v1/export/camtrapdp` | `X-API-Key` · `export:camtrapdp` | The [CamtrapDP export](#camtrapdp-export) job for the key's organisation: the same body and package, with `export-camtrap-dp` called with the Supabase secret key and `organisation_id` (ww-backend#290). 404 for a project outside the organisation, and while there is no object store for the ZIP. Returns `{ job_id }` |
| `GET /api/v1/jobs/{job_id}` | `X-API-Key` · `export:camtrapdp` | A job one of the organisation's keys started (`organisation_id` in `api_jobs.job_data`): `status`, `progress`, `message`, `error`, `result_url`. Any other job answers 404; `/api/jobs/{id}` does not serve these jobs to signed-in users |

---

## Error Codes

An `ApiError` code in the envelope comes with HTTP 200 (see Response Format at the top); this table is
the HTTP statuses.

| HTTP Code | Meaning | Retryable |
|-----------|---------|-----------|
| 400 | Bad request (invalid input) | No |
| 401 | Unauthorized (invalid or missing JWT or API key) | No |
| 403 | Forbidden: the caller's role (see [Access](#access)), the demo account, a system-admin route, or an API key's scopes | No |
| 404 | Resource not found, or not visible to the caller | No |
| 409 | Conflict (e.g., job not yet completed), or `PROJECT_ARCHIVED` in the error envelope ([Archived projects](#archived-projects)) | Yes, except `PROJECT_ARCHIVED` |
| 413 | Payload too large | No |
| 422 | Validation error (invalid request body) | No |
| 429 | Rate limit exceeded | Yes (after backoff) |
| 500 | Internal server error | Yes |
| 503 | A service the route needs is missing or down: the iNaturalist secret, the object store, GBIF | Yes, once it is back |

### Rate Limiting

There is no global limit. Limits are per route (`@limiter.limit`, `backend/app/middleware/rate_limit.py`),
keyed by the signed-in account once the route's auth dependency has verified its token, else the
client IP: `POST /api/auth/demo-session` 10, `POST /api/exif/parse` 30, `POST /api/manifest/generate` 10,
`POST /api/pipeline/run` 10, `POST /api/brain/embed/{deployment_id}` 10, `POST /api/models/train` 10,
`POST /api/media/thumbnails/{deployment_id}` 6, `POST /api/exports/camtrapdp` 5,
`GET /api/reports/gbf` 10, `POST /api/label-checks/{project_id}/recompute` 6, and since
[#794](https://github.com/wildlifeai/ww-website/issues/794) the other routes that start a job or
hand out upload addresses: `POST /api/uploads/presign` 120, `POST /api/camtrapdp/import` 5,
`POST /api/brain/reprocess/deployment/{deployment_id}` and `/project/{project_id}` 10,
`POST /api/brain/reprocess/all` 5, `POST /api/media/run-selected` 10, `POST /api/models/convert`
and `/pretrained` 10, `POST /api/inat/publish` 30, `POST /api/inat/sync` 6 and
`POST /api/jobs/status` 240 a minute. A route that stores files or starts inference also needs an
account with a confirmed email (`403` otherwise). `POST /api/auth/demo-session` also has a cap of 60 a minute
for all callers together. The counts are kept in memory, so each Lambda environment counts its own.
The `/api/v1` limits are per API key ([public API guide](public-api-guide.md)). When exceeded, a
429 in the error envelope, with `retry_after`, the seconds until the caller's next call gets
through, also sent as `Retry-After` (#647):

```json
{
  "error": {
    "code": "RATE_LIMITED",
    "message": "Too many requests (30 per 1 minute). Try again in 42 s.",
    "retryable": true,
    "retry_after": 42
  }
}
```

The browser sends an upload refused this way again after `retry_after`, the same request, up to
10 times (`frontend/src/lib/rateLimited.ts`).

### Request Tracing

Every response includes an `X-Request-ID` header and `meta.request_id` field. Include this in bug reports for log correlation.
