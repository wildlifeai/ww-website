# 04 — AI Pipeline & Wildlife Brain

How AI annotations are produced. Two tracks: the **SpeciesNet inference pipeline** (detect +
classify) and the **Wildlife Brain** (DINOv3 embeddings → clustering).

> **This is the *cloud* AI pipeline** — server-side models that run when images are uploaded
> to the website. It is distinct from the **on-device (embedded) model** that runs on the camera
> itself; for that — custom model upload, conversion, deployment, and how its predictions return
> via EXIF — see [AI Model Pipeline](../resources/ai-model-pipeline.md) and the
> [Embedded Model Lifecycle](../resources/embedded-model-lifecycle.md). The two are complementary:
> a given image can carry both an on-device prediction and a cloud SpeciesNet result.

> **Running it locally** (the heavy ML deps live in the `dev` Docker image, feature flags, model
> weights, HF token) → see [Running the AI/ML pipeline locally](../../readme.md#running-the-aiml-pipeline-locally).

> **Where it runs in the cloud.** Under `WORKER_BACKEND=lambda` (the AWS path, dev since
> 2026-11-26, production since 2026-11-29) the GPU jobs wait in `api_jobs` for the REANNZ batch,
> *not* in the Lambda functions, whose image has no ML deps
> (`backend/app/jobs/dispatch.py`, [settings](../resources/deployment-guide.md#aws-and-the-reannz-batch)).
> Flags must be set wherever the pipeline runs: in the `/ww/<env>/` SSM parameters on AWS. See
> [cloud-infrastructure](../resources/cloud-infrastructure.md).

## SpeciesNet inference pipeline

Lives in [`backend/app/domain/pipeline.py`](../../backend/app/domain/pipeline.py), triggered by
`POST /api/pipeline/run` and **auto-run (async) at the end of every image upload** via
`auto_annotate_deployments` (the step set is built from the enabled per-step flags by
`build_pipeline_steps`; a set with no model step, media prep alone, counts as no AI, and the upload
makes its thumbnails in their own job). Steps run in order:

| Step (`PipelineStepType`) | What it does | Flag |
|---|---|---|
| `MEDIA_PREP` | Generate thumbnail + preview renditions and write them to `renditions/` in the environment's bucket, served by CloudFront at `RENDITIONS_BASE_URL` ([#688](https://github.com/wildlifeai/ww-website/issues/688); without it, as in CI, none is written), recording the URLs on `media_assets` so the grid never reads an original. Originals stay in the archive, S3. No observations. A photo whose `media_assets` already holds both renditions keeps them unless the run is forced, so a REANNZ results part's ingest remakes none (#641). Each photo is tried three times (1 s, then 2 s apart); a permission error (`42501`) is logged once as `media_prep_refused` and stops the step, since every other photo would be refused too. Photos left without a thumbnail are made later by the backfill (`POST /api/media/thumbnails/{deployment_id}`), which the grid starts once by itself per deployment and browser session, and again on **Retry** (#175). With its flag it also writes each photo's image quality, `quality_class` and `quality_sharpness`, to `media_evidence`, and fills them in for a photo it keeps the renditions of ([#164](https://github.com/wildlifeai/ww-website/issues/164)). | none, always first (quality: `FF_IMAGE_QUALITY_ENABLED`) |
| `GEMINI_PRESENCE` | Asks Gemini whether each frame holds an animal and writes its own `animal`/`blank` row beside SpeciesNet's, with prompt v1 (`PROMPT_VERSION` in `backend/app/services/gemini_presence.py`), because on the labelled set v2 matched v1's wildlife recall (98.8% vs 98.1% on 632 frames) at $0.35 vs $0.21 per 1,000 frames and called 68 of 82 person frames an animal; v2 and v3 stay selectable for `backend/scripts/eval_presence.py` ([false-negatives report §6](../development%20reports/2026-09_false-negatives-and-vlm-audit/README.md)). On AWS it stops sending calls `GEMINI_PRESENCE_RESERVE_SECONDS` before the `cpu` invocation's deadline, so the steps after it still run and a results part is ingested, and a follow-up job asks the photos it left unasked once the job is finalised ([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)). | `FF_GEMINI_PRESENCE_ENABLED` |
| `SPECIESNET` | **The core model.** Resolves each image to a temp file, runs the **SpeciesNet ensemble** (detector + species classifier in one pass), and writes media-level `observations` with bbox, detection `confidence`, species `classification_probability`, and `scientific_name`/`vernacular_name`. By default SpeciesNet classifies **one species per image**, so multiple detection boxes of the same type are collapsed into **one** observation carrying a `count` (number of boxes) + the highest-confidence box as the representative bbox, not N duplicate rows. **With `FF_PER_CROP_CLASSIFY_ENABLED` on** this collapse is skipped: each kept detection becomes its own observation (`count = 1`, its own bbox), refined per crop by the classify stage: see [Per-detection classification](#per-detection-classification-ff_per_crop_classify_enabled) below. The species is **taxonomically rolled up** by confidence (`rollup_taxon`): below `SPECIES_CONFIDENCE` (0.5) it backs off to genus, below `GENUS_CONFIDENCE` (0.35) to the most specific available higher rank, so a shaky 0.4 "Apteryx mantelli" is recorded as "Apteryx", not a false species claim. SpeciesNet's `no cv result`, its label for a box its classifier can't name, counts as no name at every rank, so the row stays an animal with no species, shown as "Animal" ([#741](https://github.com/wildlifeai/ww-website/issues/741)). **With `FF_SPECIESNET_GEOFENCE_ENABLED` on** each photo gets its country, worked out offline from its deployment's coordinates, so SpeciesNet's geofence rolls an answer that country does not have up to the first rank it does: a mongoose in New Zealand becomes its family. New Zealand's possums, wallabies, rabbits and hares, deer, chamois, mice, kiore, mustelids and Canada geese, which the pinned release leaves out of `NZL`, are allowed when the model loads (`services/speciesnet_geofence.py`, [#714](https://github.com/wildlifeai/ww-website/issues/714)). A deployment without coordinates runs without a country; photos already labelled keep their labels until a forced rerun. | `FF_SPECIESNET_ENABLED` (+ `FF_SPECIESNET_GEOFENCE_ENABLED`) |
| `ANIMAL_CROP` | Crops the best animal detection into `media_assets.animal_crop_url` for DINOv3 / BioCLIP, Gemini's box when SpeciesNet has none, and records how the photo was localised (`crop_method`). No observations. A photo only Gemini's box or the motion ROI localised, with a consensus of animal, gets BioCLIP's species row after the pipeline, on AWS from the embed lease ([localisation recovery](../development%20reports/2026-09_evidence-pipeline-architecture/README.md#3-the-fourteen-points), [#165](https://github.com/wildlifeai/ww-website/issues/165)) | — |
| `BIOCLIP` | **Classify stage, pluggable.** Runs a classifier on the animal crop and adds a *second* `animal` observation tagged with the classifier's `source_model_version`, a complement / second opinion to SpeciesNet, strong for taxa outside SpeciesNet's ~2k label set. The classifier is resolved from a registry (`domain/classifiers.py`): [Imageomics BioCLIP](https://imageomics.github.io/pybioclip/) (`bioclip-2`) by default, or whatever `config['classifier']` selects. A crop scored below its own floor, [`BIOCLIP_MIN_SCORE`](../resources/deployment-guide.md#full-pipeline-config-checklist-per-subsystem) (0.5), gets no row; the run's `confidence_threshold` is SpeciesNet's and does not apply. | `FF_BIOCLIP_ENABLED` |
| `EVIDENCE_FUSION` | Runs last: one `source_type='consensus'` row per frame from the rows above, the edge rows and burst motion; what the grid shows when no person has ruled ([Which verdict a photo shows](#how-blank--empty-images-are-handled)). Settings: the [flag table](./01-TECHNOLOGY-STACK.md#feature-flags) | `FF_EVIDENCE_FUSION_ENABLED` |

### Detector → Crop → Classify (the inference tree)

The pipeline is a decision tree — **detect** (where are the animals?) → **crop** → **classify**
(what species?).

**Detection is global.** Every photo, in every project, is detected by the same SpeciesNet ensemble
(the `SPECIESNET` step). There is **no per-project detector** — finding the animal and filtering
blanks works the same everywhere.

**Classification is global by default, with an optional per-project override.** The default classify
path is also the same for everyone: SpeciesNet's own species guess, plus an optional BioCLIP second
opinion. What's pluggable is *only* the classify stage: it's a swappable contract
(`domain/classifiers.py`) where a `Classifier` takes animal-crop paths and returns one
`ClassifierResult` each, resolved from a registry by id at run time. Today only `bioclip` is
registered, so nothing changes unless you opt in. The point of the seam is that a project working on
taxa the general models handle poorly (e.g. NZ geckos/wētā) *could* register a **custom species
model** and select it via `config['classifier']` — without touching detection or the rest of the
pipeline. A lighter-weight alternative is constraining BioCLIP to a custom label set with
`bioclip_labels`. `ClassifierResult` is field-compatible with BioCLIP's `CropPrediction`, so any
classifier flows through the same observation builder unchanged.

> **Status:** the classifier registry + routing is wired and tested; per-project selection currently
> rides the `config['classifier']` run override, and persisting the choice on the project row is the
> remaining wiring. A parallel `Detector` contract (so detection could also vary) is a *possible*
> future step, **not** something in use — detection stays global.

### Per-detection classification (`FF_PER_CROP_CLASSIFY_ENABLED`)

A frame holding a cat *and* a rat gets **one** species by default, because SpeciesNet's classifier is
image-level even though its detector is multi-box. With the flag on, the collapse in
`build_speciesnet_observations` is skipped and BioCLIP classifies **each crop**, so every animal gets
its own species:

```
SpeciesNet DETECT → one observation per detection (its own species, count=1)
  → generate_observation_crops → crop_url per observation
  → classify_crops (BioCLIP per crop) → one BioCLIP row per detection, on the same bbox
  → DINOv3 embeddings on crops → clustering / similarity
```

The BioCLIP row sits **beside** the SpeciesNet row and never edits it, so each model keeps its own
verdict (#162); it carries the detection's box and confidence and no `crop_url`
(`build_crop_classification_observation`). The photo viewer draws a shared box once and lists both
labels (`groupByBox` in `frontend/src/lib/observations.ts`). A crop BioCLIP scores under
`BIOCLIP_MIN_SCORE` adds no row, so its box keeps SpeciesNet's label only: the step keeps BioCLIP's
top species and its score, not a genus score, so it cannot roll up the way `rollup_taxon` does. The
floor was the run's 0.2 detector threshold until #433, which let a dog crop through as a mite
(*Demodex canis*) at 0.21; the floor is 0.5, SpeciesNet's species bar (Victor, 27 Nov 2026). A re-run replaces BioCLIP's earlier rows only on the photos it writes a new row for,
so a photo whose crops all fall under the floor keeps its old ones. With the
flag on, `count` becomes **human-only** ("N individuals" annotations) since AI rows are 1-per-detection.
Requires the GPU (the REANNZ batch on AWS); set it in `/ww/<env>/` on AWS, and reprocess a deployment to migrate existing rows
(`delete_superseded_ai_observations` makes re-runs replace, not append). Design detail:
[per-crop-classification-spec](../development%20reports/_archive/per-crop-classification-spec.md).

**Idempotent + incremental (Guard 2):** by default `run_pipeline(only_unannotated=True)` fetches only
media that **don't already have a cloud `source_type='ai'` observation**, so re-running (or
re-uploading) a deployment processes only the *new* images. Camera AI rows (`ai_origin='edge'`)
don't count: they are reflected before the pipeline runs, on the upload job and in
`auto_annotate_deployments` alike (#161). The manual endpoint accepts `only_unannotated=false`
to force a full re-run. A later try of a REANNZ results part's ingest is the exception: it keeps
out only the photos a person has ruled on
([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)).
Each run records an `annotation_runs` row (steps, threshold, observation
count, `created_by`) for provenance. Every read pages past PostgREST's 1,000-row cap.

**A human verdict is final (#284).** A photo with a live `human_reviewed`, `expert_reviewed` or
`consensus_approved` row is skipped by every run except a `force` one, and each step that writes
rows (Gemini, SpeciesNet, BioCLIP, evidence fusion) checks again just before it writes
(`without_human_verdicts`), so a photo reviewed while the model was working gets no machine row
beside the verdict. A `force` run (CamtrapDP import) keeps the verdict and adds no row of the model
whose own row the reviewer ruled on. Nothing spans the check and the insert, so a review landing in
those milliseconds can still race.

**One run per deployment at a time (#284).** `run_pipeline` holds a per-deployment lock
(`services/locks.py`) while it reads the media and runs the steps, so a second run waits and then
sees what the first one wrote. An ingest of a REANNZ results part does not wait inside its
invocation: it parks the part, and the ingest that lets go sends it
([ingest retries](../development%20reports/2026-10_aws-reannz-migration/README.md#contracts)). The lock spans processes and has a renewed 10-minute TTL: a lease row in `api_jobs`
(`status = 'lock'`, #323), which covers runs in different processes, the API and the Lambda `cpu`
function. When Supabase is unreachable it is an in-process lock only;
the module docstring has the exact guarantee.
The upload job joins a **queued** `ai_pipeline` job on the deployment (under a lock, so chunks that
arrive together make one); the job stays queued while it is deferred and while it waits for the
lock, and turns `processing` only when it reads its media. A deployment whose job is already
`processing` gets one follow-up job, which later chunks join.
`POST /api/pipeline/run` and the grid's *Run AI again* (`POST /api/media/run-selected`, the
selected photos only) answer at once with a job of kind `ai_run`: `annotate_deployments_job` with
the request's steps and settings as its `pipeline` argument and the photos as its `media_ids`
(`jobs/pipeline_run.py`, #452), so on AWS it waits for the REANNZ batch, whose lease and ingest
read the same settings. After the steps the request picks, the run adds the other steps an
upload's run builds from the flags (`build_pipeline_steps`: Gemini presence and evidence fusion,
never media prep), evidence fusion last, so a re-run photo ends with an uploaded photo's rows; they
are resolved when the job is queued and ride in its `pipeline` argument. Each answers `PIPELINE_BUSY` while an `ai_pipeline` or `ai_run` job is
queued or running on one of its deployments, and an upload never joins an `ai_run` job, whose steps
may not be the upload's.

> **History:** the earlier `MegaDetectorStep`, `SpeciesNetClassifierStub`, and `EmptyFrameStep`
> placeholders were **removed** — the SpeciesNet ensemble subsumes detection, classification, and
> blank handling. The steps are now the table above (`PipelineStepType` in
> `backend/app/schemas/pipeline.py`).

### How blank / empty images are handled

A blank frame is a **positive result, not missing data**. When SpeciesNet keeps no detections above
the confidence threshold, it writes **one observation with `observation_type='blank'`** (no bbox,
`source_type='ai'`, `review_status='ai_reviewed'`). Two more rules drop boxes first, because the
detector answers empty night scenes with a whole-frame "vehicle" (#285): a box over
`SPECIESNET_WHOLE_FRAME_AREA` (0.9) of the frame needs `SPECIESNET_WHOLE_FRAME_MIN_CONFIDENCE` (0.5)
whatever its class, and `SPECIESNET_DROP_VEHICLES` (on) drops every vehicle. The run's config can
override each; the `annotation_runs` row and the evidence fusion audit comment record the values
used, and a box these rules drop adds nothing to the fusion score. The distinction:

- **Blank** = processed, no animal → has a `blank` AI observation → shows the teal **AI** badge.
- **Unprocessed** = no observations at all → shows the neutral grey **⧗ Processing** badge (still
  working through the pipeline). The red **✕ Issue** badge is reserved for an explicit pipeline
  error (see `frontend/src/components/ui/StatusBadge.tsx`).

Blanks are excluded from species charts but counted in the observation-type breakdown and the
deployment **false-trigger rate**.

**Which verdict a photo shows (#170).** The Annotations card's Empty or species label and the
detection notifications read a human verdict first, then the evidence fusion consensus row
(`source_type='consensus'`), then the per-model rows as before: `photoVerdict` in
`frontend/src/lib/observations.ts` and `photo_detections` in `backend/app/services/notifications_service.py`.
A consensus animal no model named is notified as "Unidentified animal". A photo's iNaturalist
community ID (`source_type='inaturalist'`, #123) is never the verdict: the viewer shows it apart.

## Wildlife Brain (embeddings → clustering)

A second, deeper track (`domain/wildlife_brain.py`, which also runs HDBSCAN, and
`embedding_lifecycle.py`), surfaced through the `/api/brain/*` router. The Brain has no flag (#563).
After each run, and nightly, the label checks compare each label with the fingerprints around it
(`domain/label_checks.py`, behind `FF_LABEL_CHECKS_ENABLED`; design and contract:
[label checks](../development%20reports/2026-11_label-checks.md)). With that flag on, a box a person
draws gets its crop file at once (`media_registry.write_box_crop`), and the Brain fingerprints a
photo's latest such crop in place of the AI's hero crop (`wildlife_brain._fetch_crops`).

```
animal crop ──DINOv3──▶ media_embeddings ──HDBSCAN──▶ clusters (+ outliers)
```

- **Embeddings**: DINOv3 vectors per animal crop → `media_embeddings` / `embedding_runs`. The vector
  store is **`pgvector` in Supabase** — vectors live in `media_embeddings.embedding`, searched via the
  `match_media_embeddings` RPC; the former Qdrant container has been **removed** (see
  [deployment guide → Vector Store](../resources/deployment-guide.md#vector-store--pgvector-supabase)).
  **Auto-run:** after the annotation pipeline finishes, `auto_annotate_deployments` chains
  `auto_embed_deployment`, and on the REANNZ batch finalising an annotate job queues the grouping
  (#572), so embeddings/clusters exist without a manual `POST /api/brain/embed/{id}` trigger; the
  UI offers none. A deployment left with crops and no grouping is picked up by the nightly fill-in
  (`jobs/grouping_fill_in.py`, #652), one lease's worth of crops a night. A process that can't embed (no ML stack,
  no `HF_TOKEN` for the gated weights, or `EMBEDDING_DEVICE=cuda` without a GPU) skips the step
  before writing a run (`services/dinov3.py` `unavailable_reason`). What it needs:
  [deployment guide](../resources/deployment-guide.md#wildlife-brain).
- **Clustering**: HDBSCAN groups visually similar crops; outliers flagged. The Annotations grid's
  **Group by → Cluster** reads the page's `media_id → cluster_id` map from `POST /api/brain/clusters/multi`;
  clusters are confirmed in `ClusterReviewPage` (`/clusters/:id`, reached from the grid's
  **Review** tab with one deployment in view), which bulk-writes labels with cluster provenance. For small deployments the HDBSCAN `min_cluster_size` is scaled down to the
  dataset (`prepare_cluster_input` / `cluster_hdbscan`) so they still form real clusters instead of
  collapsing into one group.

## Observation data model (shared by both tracks)

| Field | Values | Purpose |
|-------|--------|---------|
| `source_type` | `ai · human · imported · consensus · inaturalist` | who originated the row; `inaturalist` is a photo's iNaturalist community ID, never a verdict (#123) |
| `review_status` | `unreviewed · ai_reviewed · human_reviewed · expert_reviewed · consensus_approved` | validation lifecycle |
| `classification_method` | `human · machine` | who authored the label |
| `confidence`, `classification_probability` | 0–1 | detection vs classification certainty |
| `bbox_x/y/w/h` | 0–1 | normalised box (media-level only) |
| `embedding_run_id`, `cluster_id` | FK / int | deep provenance back to the Brain run |
| `taxon_id` | FK → `taxa` | canonical taxonomy link |

Human review is recorded via `frontend/src/lib/observations.ts` — see
[05-ANNOTATION-WORKFLOW](./05-ANNOTATION-WORKFLOW.md).

## Model conversion (separate)

Edge Impulse model ZIPs are converted for the camera's Ethos-U NPU via the **Vela** CLI
(`services/vela.py`, `domain/model.py`, `POST /api/models/convert`) and registered in `ai_models`.
See [AI Model Pipeline](../resources/ai-model-pipeline.md). Each class in the model's `label_map`
predicts a taxon or a type (a person class is `human`), which is what its Camera AI rows carry;
only animal rows count as Camera AI presence in evidence fusion:
[what a class predicts](../resources/ai-model-pipeline.md#what-a-class-predicts-lm-10).
