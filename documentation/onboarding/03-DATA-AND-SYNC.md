# 03 — Data, Supabase & the Job System

How the web app reads and writes data, the security model it operates under, and how long-running
work is run as background jobs.

## Two paths to data

1. **Direct Supabase (most reads + observation writes).** The browser holds a Supabase session
   (anon key + the user's JWT → the **`authenticated`** Postgres role) and queries tables directly
   with `supabase.from('…')`. Row-Level Security (RLS) scopes every row to the user's projects.
2. **Backend API (privileged / heavy work).** EXIF parsing, the archive of originals, model conversion, the AI
   pipeline, and admin-only RPCs go through FastAPI, which uses the
   **service-role** key (bypasses RLS) where appropriate.

## The RLS + GRANT model (read this before debugging "permission denied")

Postgres checks permissions in **two layers, in order**:

1. **Table privileges (`GRANT`)** — failing this gives `permission denied for table <name>`.
2. **Row-Level Security policies** — failing this gives `new row violates row-level security policy`.

A table-level `GRANT` must exist **before** RLS policies are even consulted. A common failure mode:
a table has RLS policies for `INSERT`/`UPDATE` but only `GRANT SELECT … TO authenticated`, so writes
fail with *permission denied for table* even though the policy would have allowed the row.

> [!CAUTION]
> The schema, RLS policies, **and** table GRANTs are owned by the [`ww-backend`](https://github.com/wildlifeai/ww-backend)
> repo. The web app never alters them. To enable a new client-side write, add a `ww-backend`
> migration that grants the privilege to `authenticated` **and** a matching RLS policy.
> Example (observations): `GRANT INSERT, UPDATE ON public.observations TO authenticated;` plus a
> `FOR UPDATE … project_member` policy so reviewers — not just admins — can confirm/correct labels.

`has_project_role(uid, project, role)` is **hierarchical**: `project_admin` satisfies a
`project_member` check. Use `project_member` in policies for actions reviewers should perform.

**Schema files ≠ live database.** A GRANT present in the `ww-backend` baseline can still be missing
from an environment created before it (prod `media_assets`, Jul 2026: every Annotations query died
with *permission denied* because a PostgREST embed aborts the whole request). When debugging
permissions, verify against the **live** DB, not just the migrations.

## Core tables the web touches

| Table | Used by | Access |
|-------|---------|--------|
| `projects`, `deployments` | Insights, EXIF matching, project defaults | RLS (+ service-role) |
| `media` | Annotations grid + modal | RLS (read; uploads via backend) |
| `media_assets` | embedded in `media` queries (renditions: provider, dimensions, bytes) | RLS read — a missing GRANT aborts the **whole** embedding query (prod, Jul 2026) |
| `observations` | Annotations modal (confirm/correct/blank/box/add) | RLS — `authenticated` needs INSERT/UPDATE GRANT |
| `taxa`, view `project_species` | SpeciesPicker (local search; the projects' species before typing, ww-backend #338) | RLS read |
| `user_roles`, `project_invitations` | members panel, invitation banner; the user's own roles in Settings and the move picker | RPCs only, via `frontend/src/lib/projectMembers.ts` (see below); a user reads only their own `user_roles` rows directly |
| `media_embeddings` | Wildlife Brain | RLS read for project viewers; writes service-role |
| `embedding_runs`, `annotation_runs` | Wildlife Brain / provenance | service-role |
| `devices`, `lorawan_*`, `firmware`, `ai_models`, `api_jobs` | LoRaWAN, manifests, models, jobs | service-role |

**Project membership goes through RPCs, never direct queries.** RLS lets a user read only their
own `users` row and their own `user_roles` rows, and it turns an unauthorised UPDATE into
"0 rows changed" with no error. The members panel was built on direct queries, so it listed only
the caller, failed every add and reported removals that never happened. It now uses
`get_project_members`, `send_project_invitation`, `get_project_pending_invitations`,
`remove_project_member`, `cancel_project_invitation`, `get_my_pending_invitations` and
`respond_to_invitation`, all through `frontend/src/lib/projectMembers.ts`. Adding a member is an
invitation the invitee accepts from the banner under the nav (or in the mobile app); an admin can
cancel it while it is pending. The server compares emails case-insensitively
(ww-backend#216), and `toMembersError` maps the SQLSTATEs the RPCs raise.

`frontend/src/lib/projectMembers.integration.test.ts` runs that module against a **local**
`ww-backend` stack as real signed-in users (invite, accept, decline, cancel, remove, the refusals). Run it
whenever a `ww-backend` change touches roles, invitations or RLS; the header of the file has the
two commands. Without the `WW_TEST_*` variables it skips, so `npm test` stays offline.

**The project owns the camera's settings; the mobile app writes them to the device at
deployment.** Settings → ⚙ Defaults edits `capture_method_id`, `model_id` and the burst:
`photos_per_trigger` (1 to 10, default 3) and `photo_interval_milliseconds` (200 to 2000, default
1000), which the app writes as op5 and op6 (ww-backend#218, ww-mobile-app#317). The count is
photos as the user sees them; with the raw BMP on, the app doubles it for op5. A running
camera keeps its old values until its next deployment start. Ranges and the cost note live in
`frontend/src/lib/burstCapture.ts`.

Beside the burst, `detection_threshold_pct` (a whole percent, 50 to 99, default 57) is how
confident the on-device model must be before a photo counts as a detection; the app writes it as
op 16 (ww-backend#246, ww-mobile-app#342 and #524). What op 16 means on each firmware, and the
firmware's own default: [AI-ARCHITECTURE](../resources/AI-ARCHITECTURE.md#the-contracts-that-must-never-break).
The input clamps to the column's CHECK range, which lives in `frontend/src/lib/detectionThreshold.ts`.

The same panel edits the capture flash (ww-backend#168, written as op34, op13, op35 and op36 by
ww-mobile-app#282): `flash_mode` (default `off`, which also turns off the night IR for motion
detection), `flash_led`, and for `time_of_day` a window stored as UTC minutes
(`flash_window_start_minutes_utc`, `flash_window_minutes`, null for any other mode). The panel
shows the window in the browser's timezone beside the UTC the camera runs on; the conversion is
`frontend/src/lib/flashSettings.ts`. It also edits LoRaWAN (#524): `lorawan_required`, which the
app's LoRaWAN Required tickbox writes too, and while it is on `lorawan_ping_minutes`, the check-in
period the app writes as op 32 (ww-backend#408: 60 to 1440, default 240; ww-mobile-app#551). The
panel offers 4, 6, 8, 12 or 24 hours, kept within The Things Network's 10 downlinks a day; the
choices and the reason live in `frontend/src/lib/lorawanSettings.ts`. A save asks for the row
back, because RLS turns a non-admin's update into 0 rows with no error
(`frontend/src/lib/projectDefaults.ts`).

Settings → ✎ Details edits a project's `name`, `description` and `website` as the signed-in user,
through `frontend/src/lib/projectDetails.ts` (#288). The `projects` UPDATE policy allows a
project_admin of the project or a ww_admin, so only they see the action, and the save asks for the
row back in the same way. The columns have no length, format or uniqueness checks. S3 originals
are keyed by project and deployment id, so a rename changes nothing there.

**Archiving a project** (#657) writes `is_archived` and its inverse `is_active`, as the mobile app
does, which lists only `is_active` projects. Settings archives and unarchives ticked projects in
one update as the signed-in user (`frontend/src/lib/projectArchive.ts`), under the same UPDATE
policy as Details, so the ids missing from the answer are the ones refused. An archived project
leaves the project picker (`useProjectSelection`, which then falls back to the default project if
nothing selected is left) and Home; Settings lists it under Show archived. The API refuses new
photos and AI work in it with `409 PROJECT_ARCHIVED` ([API reference](../resources/api-reference.md#archived-projects)).
A batch job queued before the archive is completed with that message, by the cron's queue check
or at the claim, so a queue of only such jobs starts no GPU run (#682), and a job spanning projects
runs without the archived ones' deployments (`backend/app/domain/batch_lease.py`);
the nightly grouping fill-in skips archived projects (`embedding_lifecycle.ungrouped_deployments`).
A deployment cannot move into an archived project (below).

Observation provenance fields (`source_type`, `review_status`, `reviewer_id`, `annotator_id`,
`classification_method`) are written through one helper, `frontend/src/lib/observations.ts`, so
every surface records review state consistently. See [05-ANNOTATION-WORKFLOW](./05-ANNOTATION-WORKFLOW.md).

Deleting photos soft-deletes their `media` rows only; their observations stay readable, because
the `observations` read policy checks the deployment, not the photo. Every read that counts or
lists observations (the upload summary) goes through
`frontend/src/lib/liveObservations.ts`, which drops observations on a deleted photo, keeps those
with no photo unless asked not to, and pages past the 1,000-row cap (#198). Insights reads no
observations: ww-backend's `insights_observation_counts` and `deployment_daily_counts` (#334)
count them by the same rule, and `frontend/src/lib/insightsReads.ts` calls them. The exception
is the Camera AI and Cloud AI table for one deployment (#622, `frontend/src/lib/personAgreement.ts`),
which reads its person rows and reviewers' rows through `liveObservations.ts`.

**A deployment changes project only through the `move_deployment` RPC** (ww-backend#272); a
direct UPDATE of `deployments.project_id` is refused with 42501. Insights > Deployments, Move to
project, calls it from the browser as the signed-in user through
`frontend/src/lib/moveDeployment.ts`; a service-role call has no `auth.uid()` and is refused. The
rule is project_admin on both projects (or ww_admin), the same organisation, and a target that is
neither deleted nor archived. An organisation_manager can see every project but cannot move. The
picker lists only targets that pass, from the user's own `user_roles` rows, and `toMoveError` maps
the SQLSTATEs: 42501 not allowed, P0002 deployment or target not found, 22023 another organisation
or an archived target, 22004 a missing argument. Photos, observations, annotations and alerts
follow the deployment, since they reach their project through it. Originals already archived
stay where they are and later uploads go under the new project: the photos are found by their
stored references, so nothing is moved.

## Frontend ⇄ backend env mapping

`frontend/vite.config.ts` loads the **root** `.env` and exposes a subset to the browser:

| Root `.env` | Frontend `import.meta.env` |
|-------------|----------------------------|
| `SUPABASE_URL` | `VITE_SUPABASE_URL` |
| `SUPABASE_ANON_KEY` | `VITE_SUPABASE_ANON_KEY` |
| `VITE_API_BASE_URL` | `VITE_API_BASE_URL` |
| `VITE_GOOGLE_CLIENT_ID` | `VITE_GOOGLE_CLIENT_ID` (public web OAuth client ID; Cloudflare Pages sets it for Production only) |

The **service-role key is never exposed to the browser** — it stays in the backend.

## Async job system

`enqueue_job` (`backend/app/jobs/dispatch.py`) decides where each job runs. The GPU job names are
the `BATCH_JOBS` constant in that file; this guide does not copy them.

- **Local** (`WORKER_BACKEND=local`, local dev and Docker Compose): every job is an in-process
  `asyncio` task.
- **AWS** (`WORKER_BACKEND=lambda`, dev since 2026-11-26, production since 2026-11-29): the `BATCH_JOBS` wait in `api_jobs` for the REANNZ batch, and
  every other job goes to the `cpu` function, or runs in-process when `CPU_FUNCTION_NAME` is empty
  ([settings](../resources/deployment-guide.md#aws-and-the-reannz-batch)).

```
create_job() → queued → processing → completed
                              └────────→ completed_with_errors | failed
```

| Status | Meaning |
|--------|---------|
| `queued` | created, waiting for the runner |
| `processing` | actively executing |
| `completed` | success — result available |
| `completed_with_errors` | partial success (some files failed) |
| `failed` | error — details in `error` |

- **Persistence**: in-memory dict (fast path) + async sync to the Supabase `api_jobs` table (durable).
- **Stale jobs**: a `queued` or `processing` job with no update for an hour is marked `failed` by
  `reap_stale_jobs` (`jobs/store.py`), every 15 minutes from the API off Lambda and from the scheduled
  tick on Lambda. A job waiting for the REANNZ batch keeps its own limits, and so does one whose own
  next call waits for a `cpu` instance (`next_call_reap_decision`,
  [#730](https://github.com/wildlifeai/ww-website/issues/730)). Nothing is failed at boot.
- **Finished jobs**: once a day, in the hour `FINISHED_JOB_CLEANUP_HOUR_UTC`, the same run deletes a
  `completed`, `completed_with_errors` or `failed` job once its `updated_at` is
  `FINISHED_JOB_RETENTION_DAYS` (90) old, and a finished upload job after
  `FINISHED_UPLOAD_RETENTION_DAYS` (7), since an upload makes a job for every batch of photos
  (`delete_finished_jobs`, `jobs/store.py`). So Processing history goes back 90 days, and 7 for
  uploads. The retention is ww-backend's contract
  ([`DATABASE_REFERENCE.md`](https://github.com/wildlifeai/ww-backend/blob/dev/documentation/resources/DATABASE_REFERENCE.md),
  Other tables, `api_jobs`); open jobs and lock rows are never deleted.
- **Frontend**: the upload dock reads every unfinished job of the upload with one
  `POST /api/jobs/status` (up to 200 ids), 2 s after the previous answer (`lib/jobStatusPoll.ts`):
  an upload makes a job per batch of 10 photos, and a request per job ran the API out of its
  concurrent executions on a large upload. While nothing changes the wait grows to at most 30 s,
  and a hidden tab does not poll, to keep Supabase's log ingestion low. Each job carries ordered `events[]` for incremental UI
  updates; one job alone is `GET /api/jobs/{id}`. The global `UploadContext` keeps progress alive
  across navigation via `ProgressDock`.

## Image upload pipeline

Dragging camera images into the website runs this end-to-end. There is one upload surface: the
`/upload-data` page (`UploadDataPage` → `components/upload/UploadFlow.tsx`). The header **Upload**
button, Home and the three-step guide all link there. (Until Sep 2026 two uploaders coexisted, a
modal opened from the header and the older `AnalyseImages` page behind `/upload-data`; they had
drifted, and the modal was too small for the triage step, so both were folded into the page.)
**Images are always archived**, the old "Sync to Google Drive" toggle was removed: to S3 in
`S3_BUCKET`, as dev and production on AWS do. A backend without `S3_BUCKET` parses uploads only. AI analysis runs after upload by default and can be switched off per
upload (`run_ai`); for CamtrapDP imports it is opt-in. Thumbnails are the AI pipeline's first step,
so an upload whose AI does not run soon (switched off, no AI configured, or waiting for the next GPU
run on AWS) makes them in each upload job, for that batch's own photos, newest first
(`make_batch_thumbnails`, ww-website#620). The deployment-wide backfill (`start_thumbnail_backfill`)
is the grid's Retry and automatic retry.

> [!IMPORTANT]
> Media rows are created **inside the upload job, only for files bound to a deployment**. Two
> consequences drive the client design below: photos without a deployment are never stored anywhere,
> and a disabled or broken archive (no `S3_BUCKET`, or a failed write) means *nothing* is stored. The planned fix is
> [decoupled-upload-pipeline-spec](../development%20reports/decoupled-upload-pipeline-spec.md)
> (media rows at ingest + resumable backup sync).

### In the browser (`UploadFlow` → `UploadContext`)

The staged selection (files, card paths, EXIF ids) is page state: it lives in `UploadFlow` until
`startUpload` takes it, so leaving or reloading the page drops it. A `beforeunload` guard warns
before a reload does, and **Change selection** is the explicit way out. Reading the EXIF heads of a
large card takes a moment; the page shows a "Reading photos… N of M" count under the summary tiles
and the Upload button waits for it (the deployment count resolves by card folder until then). It also
waits, as "Loading deployments…", until the list of deployments the user can upload to has loaded for
their writable projects: judging the selection against a half-loaded list sent every photo to triage,
where creating its deployment collided with the row the list was about to show.

1. **Deployment resolution, EXIF first.** Every WW500 frame carries the full deployment UUID in
   EXIF tag `0xF200`; the browser reads it from each file's head (`lib/exifDeploymentId.ts`) and
   matches it exactly against the user's deployments. Only when a frame carries no tag does the
   card folder (`MEDIA/<8-hex>/`, a prefix of the same id) decide. The folder can be wrong: it is
   created at boot, before the deployment id is configured, so a frame under `MEDIA/00000000/`
   can carry the real id in its EXIF (ww-website#140). A WW500 frame (EXIF `Make` "Wildlife.ai")
   with no id, or the all-zero one, is a **test photo** taken before a deployment was set on the
   camera: it leaves the selection as soon as the EXIF read lands, whatever its folder, and the page
   says "N test photos skipped" (`withoutTestPhotos`, ww-website#287). A file with no EXIF keeps the
   folder fallback.

   The deployments matched against are those of the projects the user can write to
   (`useProjectRoles().canWrite`; viewers do not upload, decision 1 of the
   [2026-10 UI audit](../development%20reports/2026-10_ui-audit/README.md)), read in pages past the
   1,000-row cap (`lib/uploadTargets.ts`). A claim that matches none of them and that
   `/api/deployments/validate` calls `valid` is in a project the user only views (`read_only`); those
   frames and the `no_access` ones are named in "Where these photos will go" as skipped, never
   offered in triage and never sent. A line under the list names the signed-in account and the way
   out (`accessNote`, ww-website#621), and `/validate` logs the skipped photo counts
   (`upload_skipped_for_access`, see the [API reference](../resources/api-reference.md)).
   Every other line has a tick box and **Details**: an unticked line's frames are left out of
   the upload and out of triage (`fileIndicesWithKeys`), and the details show the deployment's
   project, name, location, start and id, the card's capture times (`captureRange`) and a link to
   its photos in Media.
   **Already uploaded?** Once the EXIF read and the deployment list have landed, the page asks
   which of the matched photos are already in their deployment (`lib/alreadyUploaded.ts`,
   `useAlreadyUploaded`, ww-website#749). Each photo's key is the upload's own dedup key,
   `media.file_hash` (SHA-256 of its bytes then its deployment id), computed in the browser.
   It hashes a sample of 20 photos spread across the selection and sends those to
   `POST /api/uploads/already-uploaded`; only when the sample finds some does it hash the rest and
   ask about them, one request of at most 500 hashes at a time (the route takes 5,000, but on dev,
   whose database is far from the API, 5,000 outlasted the gateway's 30 s and the whole answer was
   lost, so a card already in its deployment read as 85 of 5,085). The route reads 50 hashes per
   query on `idx_media_file_hash`, scoped to the deployment (`domain/upload_precheck.py`), never a
   whole deployment. Only when some are found does a notice appear ("N of M photos are already
   uploaded", with **Skip them**, on by default, which leaves them out of `selectForUpload`);
   otherwise the screen is unchanged. While the check runs, a line under the list says so, with the
   count found so far, and the Upload button reads "Checking for photos already uploaded…" and waits
   (`uploadButtonState`): a large card takes a minute or more on dev, and a screen with no notice
   read as "none uploaded yet". Each request ends within the gateway's 30 s, so the wait always
   ends. Raw BMP frames are not checked (the server re-encodes them), and a failed request finds
   nothing, so the check can only undercount: the upload job's dedup still runs.
2. **Triage of unassigned photos** (`UnassignedTriage`). Files that resolve to no deployment are
   grouped into **capture sessions** — same EXIF id, else same card folder, gaps under 6 h
   (`unassignedSessions.ts`) — and shown with sample thumbnails, time-span stats and, when the
   camera stamped one, the deployment id it named. Per session the user assigns an existing
   deployment, creates one from the photos (`POST /api/deployments`, **under the stamped id**
   when there is one, so the phone that configured the camera converges on the same row when it
   syncs), or skips it. **Skipped photos are not uploaded** and the screen says so; before triage
   existed they were silently dropped (Jul 2026), and since Oct 2026 they are not even sent
   (`selectForUpload`). Undecided sessions render as a grid of cards (`components/upload/upload.css`,
   96 px thumbnails); a decided one folds to a line with **Change**. The deployment picker is grouped
   by project and searchable above ten options (`DeploymentPicker`). With two or more sessions left,
   **Assign all** binds every undecided session to one deployment and **Create one deployment per
   session** makes one each, one per stamped id when sessions share it (`planBulkCreate`).

   Triage is the **only** way photos get assigned. The older blanket "assign everything to one
   deployment" form is gone: it was gated on the `/validate` verdict for **card-folder prefixes**,
   which the EXIF-first resolution had already made irrelevant, so a card whose frames all matched
   by their stamped id still demanded a project and a deployment because the folder
   (`MEDIA/00000000/`) matched nothing. Answering it created a real, orphaned deployment row that
   no photo then used. Whether a photo needs assigning is now one question, asked in one place:
   `unresolvedFileIndices` in `unassignedSessions.ts`.
3. **Batch planning** (`selectForUpload`, `UploadContext.startUpload`). Files are sent in the review
   grid's order, newest capture time first and undated last (`compareNewest` in
   `lib/gridFilters.ts`), so the grid's first page fills first (ww-website#620). The browser reads
   the capture time as the server will store it: EXIF `DateTime`, else the time a hex file name
   encodes (`captureTimeOf`). Ties keep the selection order. Files are cut into batches of ≤ 10
   that **never span two triage-assigned deployments**, so a batch's `assigned_deployment_id`
   cannot mislabel a mixed batch. Triaged photos join the optimistic Annotations grid and the
   post-upload redirect filter like folder-resolved ones. The redirect carries every deployment
   the upload touched (`?deployment=a,b,c`), so the deployment pill reads "N deployments" rather
   than focusing the first.
4. Each batch → `POST /api/exif/parse`; job polling and the dock live in `UploadContext`. A batch
   the API refuses for its rate limit waits and goes again (`lib/rateLimited.ts`), and so does one
   whose connection drops, on the way to the bucket or to the route: no readable answer, or a
   gateway 502 to 504, sends it again after 5, 15 and 45 s before it counts as failed
   (`lib/droppedRequest.ts`). The route skips photos it already registered, so a batch the server
   took before the answer was lost costs nothing the second time. A CamtrapDP import or a model
   conversion is never sent twice. The
   dock folds to its pill once every batch is sent and opens again on the result, with one next
   step: the results on Insights, or the failed job's row in Processing history
   (`/processing?job=<id>`).
5. **Optimistic cards** (`lib/pendingCards.ts`). The Annotations grid shows a local preview per
   uploaded file until its media row exists. The server renames frames on the way in
   (`A9BC8A30.JPG` becomes `20260905194608_01.jpg`), so a name match never retires a card;
   instead each real row created since the upload started retires one card of the same
   deployment, the first sent first. Cards are not counted as media or as "no image" in the header stats. The previews
   themselves (`lib/localPreviewStore.ts`) are held for at most 200 files: the first files to be
   sent when the upload starts, then each batch as it is sent, and a preview goes once its photo's
   own thumbnail exists. A real row finds its preview by the name the file was sent with, which
   `/api/exif/parse` keeps in `exif_metadata.original_file_name` (ww-website#620).

### Failure surfacing (no false success)

`derivePhase` returns **`failed`** — the dock can no longer end green when nothing was stored:

- a batch request throws → `failedFiles` + `uploadError` (per-batch catch in `startUpload`);
- the server refuses storage → the response's `upload_job.enabled === false`
  (nowhere to archive, `settings.archive_enabled` false because `S3_BUCKET` is unset →
  `reason: "server_disabled"`) is logged as an error and
  fails the run. Production ran exactly this way for weeks while the dock showed a green tick
  (Jul 2026), the incident this branch guards against;
- the server took the batch but could not start its upload job → `upload_job.status === "error"`
  counts the whole batch as failed and surfaces the reason in the dock. On the 2026-09-05 bench
  run a batch lost its job to a dropped Supabase connection and only a log line said so.

Two server-side retries cover transient failures: an S3 write uses boto3's standard retries
(`object_store.new_s3_client`), and the upload job enqueue is retried once with a fresh Supabase
client after an HTTP/2 `ConnectionTerminated` (`domain/upload_intake.py`).

### On the server

```
POST /api/exif/parse  → parse EXIF, drop WW500 test photos (domain/exif.py is_test_photo,
                        counted as `test_photos_skipped` in the response and the job summary),
                        bind deployment (EXIF Deployment_ID, else card-folder prefix;
                        `deployment_id_source` says which), buffer bytes in the object store
                        (OBJECT_STORE_BACKEND), enqueue upload_images_job
upload_images_job:
  DOWNLOAD → PREPROCESS (name each photo by its capture time)
  → GPS              for a project with record_gps_in_images on and a deployment with coordinates,
                      the deployment's point (and altitude, when set) into each photo whose EXIF GPS
                      is missing, 0,0 or more than 1 m away (domain/exif_gps.py, #582); only the GPS
                      bytes change, and media.exif_metadata keeps the camera's values
  → ARCHIVE          the archive (object_store.archive_service): S3 under originals/, a key that
                      already exists is skipped
  → REGISTER MEDIA   insert `media` rows (file_path = s3://..., file_hash) so images
                      appear in the Media grid and the pipeline has something to run on
                      (EXIF timestamps are normalised "YYYY:MM:DD HH:MM:SS" → ISO before insert —
                       raw EXIF is rejected by Postgres and would silently create 0 media rows)
  → CLEANUP          delete the buffered objects
  → AI PIPELINE      run it in this job when no GPU offload is configured, else reserve or join the
                      deployment's `ai_pipeline` job and hand it on (the REANNZ batch under
                      WORKER_BACKEND=lambda); see 04-AI-PIPELINE
  → DONE             the final message ends with what the AI did, also the job's `result`
                      (upload_ai_outcome, #432): "AI analysis complete" (ran in this job),
                      "AI analysis queued (job <id>)", on the batch "AI analysis queued for the next
                      GPU run, in about <hours> (job <id>)" with the dock's wait (batchWait.ts),
                      or "AI not run (<reason>)": turned off for this upload, no photo matched a
                      deployment, or no AI step enabled. An archive or AI error ends "Done with issues"
```

### Backend environment requirements (per environment)

| Var | Notes |
|-----|-------|
| `S3_BUCKET` | The archive. Unset means the API parses EXIF, stores **nothing**, and reports `enabled: false`. The AWS template sets it ([AWS settings](../resources/deployment-guide.md#aws-and-the-reannz-batch)); the `.env` from `scripts/fetch-env.sh` writes the dev bucket. |

**A later correction** ([#582](https://github.com/wildlifeai/ww-website/issues/582)): the photos
archived before a deployment's location is corrected carry the old point. `set_deployment_location`
stamps `deployments.location_changed_at`, from the website or the app, and the tick (every 5
minutes in production, 15 on dev; the reaper loop locally) queues `rewrite_gps_job` for each
deployment of a GPS-recording project corrected in the last 30 days since its last rewrite, an
`api_jobs` row of kind `gps_rewrite` (`domain/gps_rewrite.py`). The job reads each of the
deployment's originals in its own S3 folder and writes back, at the same key, the photos whose GPS
is off, in calls of at most 10 minutes, each queuing the next; a second tick finds nothing to do.
Every original is in S3 since [#465](https://github.com/wildlifeai/ww-website/issues/465) copied those on Google Drive; a path anywhere else, or in
another deployment's folder, is left and counted as `not_in_s3` in the job's result. A failed job is tried again an hour later, three times per
correction. Overwriting an original moved to Glacier Instant Retrieval (after 90 days) costs its
retrieval and the rest of its 90-day minimum there.

**Idempotency guards** (so re-uploads / partial uploads are safe):
- **Guard 1, media dedup + self-heal:** an original's S3 key is its content hash
  (`archive_names.compute_file_hash`, with the deployment id), so a key that already exists is
  skipped. The hash is of the photo as the camera wrote it, before the GPS step, so a photo keeps
  one key and one `media.file_hash` whatever its GPS. Media registration then dedups by `media.file_hash` **or** archived path (no duplicate
  rows), and **back-fills a `media` row for any image that's in the archive but has no DB row
  yet**, so re-uploading recovers stranded images.
- **Guard 2, annotate only un-annotated media:** the auto-trigger runs `only_unannotated=true`, so
  it processes only images without a Cloud AI observation (see [04-AI-PIPELINE](./04-AI-PIPELINE.md)).

> **Local dev gotcha:** the **dev** compose builds the ML image, so always start the API with both files:
> `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d`. Starting with only the
> base compose runs the lean image, without the AI packages.

## Timezones & capture time

Camera EXIF timestamps are **UTC**, and `media.timestamp` (a `timestamptz`) stores that exact UTC
instant — never local wall-clock. To show users "the time where the photo was taken", we format that
instant in the **deployment's** timezone at display time.

- **`deployments.timezone`** — an IANA zone name (e.g. `Pacific/Auckland`), owned by the `ww-backend`
  schema (display-only; `media.timestamp` stays UTC). It is **app-populated** (no DB trigger):
  `resolve_timezone(lat, lon)` in [`domain/photo_preprocessing.py`](../../backend/app/domain/photo_preprocessing.py)
  derives it from the deployment's GPS via `timezonefinder`. CamtrapDP import sets it automatically.
  The app creates deployments without one, so the Insights and Media pages fill it on first view:
  `useFilledTimezones` sends the shown deployments that have none to
  `POST /api/deployments/fill-timezones`, which stores the zone of each one the caller can see that
  has coordinates, and merges the answer in (#309). `POST /api/deployments/backfill-timezones` does
  every deployment at once (idempotent, system admins only). Editing a deployment's location (`PATCH /api/deployments/{id}/location`)
  recomputes it from the new coordinates, and clears it when they are removed.
- **Display** — [`frontend/src/lib/time.ts`](../../frontend/src/lib/time.ts) (`formatCaptureTime`,
  `DAY_START_HOUR`) renders the UTC instant in the deployment zone (with a label like
  `10:44 am NZST`) and sets which hours are day. The review grid's day/night filter reads
  `media.local_hour`, the capture hour in this zone, which ww-backend's triggers keep (#335).
  **Store the IANA name, not a fixed offset**, so DST is handled automatically (NZ is +12 in
  winter, +13 in summer).
- **Per-day counts**: Insights > Reports counts detections per day by `media.timestamp` in this zone,
  never by `observations.created_at` (the label time); those without one are counted under the chart.
  The database dates them (`deployment_daily_counts`, ww-backend #334), in the browser's zone when
  the deployment has none.
- **Graceful fallback** — when `timezone` is `NULL` (or the column isn't deployed yet) the UI falls
  back to the **viewer's browser** zone, i.e. the previous behaviour. Deployment queries fetch the
  column defensively (retry without it) so the app keeps working during the schema rollout.

> **Why not store local time in the DB?** A `timestamptz` is an absolute instant; putting local
> wall-clock in it loses the instant, breaks cross-deployment sorting, mishandles DST, and corrupts
> CamtrapDP / Darwin Core export. One source of truth (UTC) + a per-deployment zone is the correct model.

## Supabase resources expected

- **Storage buckets**: `firmware`, `ai-models` (private). Thumbnails, previews and crops are in S3 behind CloudFront ([#688](https://github.com/wildlifeai/ww-website/issues/688), see [04-AI-PIPELINE](./04-AI-PIPELINE.md)).
- **Auth providers**: GitHub + Google OAuth.
- **Realtime**: `lorawan_messages` and `lorawan_parsed_messages` in the `supabase_realtime` publication (ww-backend migration `20260711043000`), for the website's Realtime page.
