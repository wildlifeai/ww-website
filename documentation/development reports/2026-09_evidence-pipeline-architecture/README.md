# Evidence pipeline architecture: recall, evidence preservation, cost

> **Status:** 📋 Proposal, 2026-09-29; decisions updated 2026-09-30. Items 1 to 3 of section 4
> are built in [#155](https://github.com/wildlifeai/ww-website/pull/155); the rest are tracked in
> section 17. This report owns the evidence design: layers, score, weights, bands, consensus row,
> `media_evidence`, prompt v2, burst rules. The detector false-negative analysis is sections 1 to 5
> of [2026-09_false-negatives-and-vlm-audit](../2026-09_false-negatives-and-vlm-audit/README.md);
> the Gemini experiment is section 6 of the same report (lands with #155). Google Cloud rates are in
> [2026-09_gcp-pilot-and-migration](../_archive/2026-09_gcp-pilot-and-migration/README.md) (lands with
> [#157](https://github.com/wildlifeai/ww-website/pull/157)). Schema items are proposals to
> ww-backend, never migrations here.

## Contents

1. [Decisions](#1-decisions)
2. [The six layers](#2-the-six-layers)
3. [The fourteen points](#3-the-fourteen-points)
4. [This iteration](#4-this-iteration)
5. [Burst grouper rules](#5-burst-grouper-rules)
6. [Evidence score v1](#6-evidence-score-v1)
7. [Consensus row contract](#7-consensus-row-contract)
8. [`media_evidence` contract](#8-media_evidence-contract)
9. [Gemini prompt v2: structured evidence](#9-gemini-prompt-v2-structured-evidence)
10. [Stratified benchmark](#10-stratified-benchmark)
11. [Cost model per 100,000 frames](#11-cost-model-per-100000-frames)
12. [Cost per recovered false negative](#12-cost-per-recovered-false-negative)
13. [Escalation budget](#13-escalation-budget)
14. [Disagreement matrix](#14-disagreement-matrix)
15. [False-negative dataset](#15-false-negative-dataset)
16. [Learned cascade](#16-learned-cascade)
17. [Not yet, and open items](#17-not-yet-and-open-items)

Code marked * lands with [#155](https://github.com/wildlifeai/ww-website/pull/155);
everything else is on dev. Paths are under `backend/app/` unless they start with `scripts/` or
`tests/` (under `backend/`).

## 1. Decisions

| Topic | Decision, and why |
|---|---|
| Unit of evidence | The trigger burst, not the frame, because a blank between two animal frames is evidence, not an independent verdict |
| Burst identity | Firmware sequence tag first, else EXIF timestamp gap `BURST_GAP_SECONDS`, default **10 s**, never across a deployment or folder, because today's firmware spaces burst frames 3 to 5 s apart (Colorado frames 194749, 194752, 194756) and the tag makes the gap irrelevant for new firmware |
| Burst grouper | One: `domain/burst_evidence.py::group_bursts`*, with `domain/media_registry.py::group_bursts` delegating to it, because three groupers with different gaps disagreed (section 3, point 2) |
| Final presence | One consensus observation per media (`source_type='consensus'`, `classified_by='evidence_fusion_v1'`), per-model rows untouched, so the table is the audit trail |
| Fusion rule v1 | Weighted sum, hand-set weights, threshold 0.50, suspicious band from 0.25 (section 6), because nothing is labelled enough to fit yet; the disagreement matrix replaces the weights |
| Gemini confidence | Not requested and never a fusion input, because v1 returned 1.0 on most answers |
| Prompt | v2 structured evidence (section 9), because its fields feed fusion and the strata |
| Production wiring | Gemini on every frame beside SpeciesNet; auditor-on-suspicious-blanks (section 13) only once the score has human-reviewed outcomes |
| Signal storage | New ww-backend table `media_evidence` (section 8), because `observations` has no jsonb column and `media.exif_metadata` belongs to the EXIF parser |
| Benchmark tier | Free Gemini tier, because no billing account exists yet; Batch cost is estimated from the published 50% discount |
| Vote or replacement | Neither until per-model, combined and suspicious-only recall are measured on human labels across strata |

## 2. The six layers

```text
frames from the SD card, one burst per trigger
  L1 capture / quality    burst grouping; image-quality class
  L2 fast presence        SpeciesNet (cloud); Edge AI scores from EXIF (camera)
  L3 cheap evidence       motion fraction; burst neighbour; near-threshold confidence;
                          border proximity; DINO anomaly (no model calls, no API cost)
  L4 FN recovery          evidence fusion -> consensus row; Gemini structured evidence;
                          localisation recovery
  L5 species              BioCLIP; SpeciesNet classifier; iNaturalist; human
  L6 learning / eval      human truth; FN dataset; stratified benchmark; disagreement
                          matrix; learned cascade -> weights back into L4
```

| Layer | Exists today | Rule |
|---|---|---|
| L1 | `domain/media_registry.py::group_bursts` (10 s, motion ROI only); `laplacian_variance_sharpness` (was in `domain/clustering.py`, deleted with image clustering, #453, PR #472; #164 needs it again); `domain/exif.py::parse_maker_note_fields` | Poor quality lowers trust in a blank, never asserts an animal |
| L2 | `domain/pipeline.py::build_speciesnet_observations`; `domain/edge_reflection.py::build_edge_observations` | Each source writes its own row; neither is final |
| L3 | `domain/motion_roi.py::compute_motion_roi_per_frame`; `domain/active_learning.py::combine_al_score` | No model calls |
| L4 | `domain/pipeline.py::GeminiPresenceStep`*, `EvidenceFusionStep`* | Only the consensus row carries the verdict |
| L5 | `domain/pipeline.py::BioCLIPStep` | Species classifiers never decide presence |
| L6 | `domain/active_learning.py::get_review_queue`, `qa_report`; `scripts/label_presence.py`*, `scripts/eval_presence.py`*, `scripts/eval_quality.py` | Only a human closes a case |

## 3. The fourteen points

| # | Point | Layer | Exists today | This iteration / issue |
|---|---|---|---|---|
| 1 | Explicit false-negative evidence score | L4 | `domain/active_learning.py::combine_al_score` (review order; AI vs human, not model vs model) | Item 2; weights from issue 7, then 10 |
| 2 | Burst as the unit | L1, L3 | `domain/media_registry.py::group_bursts`, `scripts/label_presence.py::group_bursts`*, `domain/events.py::_cluster_temporal` (30 min ecological event, unchanged) | Item 2; P7 |
| 3 | Never overwrite a model's verdict | L4 | `domain/pipeline.py::delete_superseded_ai_observations` honours it; `BioCLIPStep._refine_crops_per_detection` breaks it | Item 3; P5 |
| 4 | Presence, localise, species, confidence, human as separate stages | L2, L4 to L6 | `build_speciesnet_observations` decides blank from the detector only; `build_edge_observations` records nothing below threshold | Item 2 records `edge_presence = 0`; P6 |
| 5 | Localisation recovery | L4 | `domain/crop_recovery.py` ([#165](https://github.com/wildlifeai/ww-website/issues/165)): the animal-crop step records `crop_method` (section 8); a consensus-animal photo cropped from Gemini's box or the motion ROI (`generate_motion_roi_crops`, `FF_MOTION_ROI_FALLBACK_ENABLED`, off) gets BioCLIP's species row, on AWS from the embed lease ([contracts](../2026-10_aws-reannz-migration/README.md#contracts)). Needs `FF_BIOCLIP_ENABLED` and evidence fusion. No DINO attention crop | Issue 6 |
| 6 | Image-quality class before presence | L1 | `domain/image_quality.py::assess` gives a `quality_class` from pixels and EXIF, and `scripts/eval_quality.py` scores it against human labels. Media preparation writes it and `quality_sharpness` (section 8) with `FF_IMAGE_QUALITY_ENABLED`, off until the cuts meet the bar. No separate camera shift flag: preparation sees about 10 photos at a time, never a whole burst, and fusion's `motion_frac` above 0.6 is the flag ([#164](https://github.com/wildlifeai/ww-website/issues/164)) | Issue 5 |
| 7 | VLM confidence is not a probability | L4 | `services/gemini_presence.py`* prompt v1 | Item 1 (prompt v2) |
| 8 | Close the human-review loop | L6 | `domain/active_learning.py::get_review_queue`, `qa_report` | Issue 8 |
| 9 | Stratified benchmark | L6 | `scripts/eval_presence.py::metrics_by_stratum` (section 10) | Item 1; issue 4 |
| 10 | System cost budget | L6 | `services/gemini_pricing.py`*, `PipelineStepResult.cost_usd`* | Section 11; P8 |
| 11 | Escalation budget per deployment | L4 | no | Issue 9 |
| 12 | Model disagreement matrix | L6 | `domain/disagreement.py` (matrix, recall, weight fit), `scripts/disagreement_matrix.py` (section 14) | Issue 7 |
| 13 | Learned false-negative-risk classifier | L6, L4 | no | Issue 10 |
| 14 | No vote, no Gemini replacing SpeciesNet yet | all | n/a | Section 17 |

## 4. This iteration

| # | Item | Where |
|---|---|---|
| 1 | Finish the benchmark: remaining single frames, contact sheets, v2 re-run of the cached v1 verdicts, SpeciesNet dump in the dev image, per-stratum recall | September report §6.5 (how to run), §6.7 (what is left) |
| 2 | Burst evidence scoring: grouper, six v1 signals, score, `media_evidence` writer | `domain/burst_evidence.py`*, `domain/motion_roi.py::compute_motion_fractions`*, `services/media_evidence.py`* |
| 3 | Per-model rows preserved plus one consensus row | `domain/pipeline.py::EvidenceFusionStep`* |

Pipeline order (`jobs/definitions.py::build_pipeline_steps`); fusion is last because it reads
every other step's rows:

```text
MEDIA_PREP -> GEMINI_PRESENCE -> SPECIESNET -> ANIMAL_CROP -> BIOCLIP -> EVIDENCE_FUSION
```

Settings (in `/ww/<env>/` on AWS; on the Azure rollback, on the ARQ worker, not only the API):

| Variable | Default | Effect |
|---|---|---|
| `FF_GEMINI_PRESENCE_ENABLED` | false | Gemini step before SpeciesNet |
| `FF_EVIDENCE_FUSION_ENABLED` | false | Fusion step, consensus rows, `media_evidence` writes |
| `FF_IMAGE_QUALITY_ENABLED` | false | `quality_class` and `quality_sharpness` from media preparation (point 6) |
| `EVIDENCE_FUSION_THRESHOLD` | 0.5 | Consensus animal at or above |
| `BURST_GAP_SECONDS` | 10 | Gap when the sequence tag is absent; replaces `MOTION_ROI_BURST_GAP_SECONDS` (P7) |

## 5. Burst grouper rules

`domain/burst_evidence.py::group_bursts(media_rows, gap_seconds=BURST_GAP_SECONDS)`*, pure.

| Rule | Contract |
|---|---|
| Scope | One deployment and one folder (directory part of `file_path`); a burst never spans either |
| Tag first | When `exif_metadata` carries `trigger_id`: one burst per `(deployment, folder, trigger_id)`, ordered by `frame_index`, timestamps ignored; `burst_len` is the frames present, which may be fewer than `frame_count` |
| Gap otherwise | Sort by `media.timestamp`, then file name; consecutive frames at most `BURST_GAP_SECONDS` apart (default 10 s) are one burst |
| Mixed | Tagged and untagged frames never share a burst |
| No timestamp | Singleton. BMP frames in file-based tools use the 8.3 hex filename clock `(seconds << 4) + sub_second` (`scripts/label_presence.py::hex_name_seconds`*) |
| `burst_id` | `<deployment_id>:<trigger_id>`, else `<deployment_id>:<media_id of the first frame>`, stored as `value_text` |
| `burst_index` | 0-based; from the tag, `frame_index - 1` (the tag's index is 1-based) |
| Singleton | `burst_len = 1`, `burst_animal_count = 0`, `neighbour_animal` absent (not 0), so "no neighbours" differs from "neighbours were blank" |
| Representatives for a VLM call | Top 1 to 3 frames by `motion_frac`, ties broken by `laplacian_variance_sharpness`; a singleton is its own |
| Events | `domain/events.py::_cluster_temporal` keeps its 30 min per-taxon gap; a burst always lies inside one event |

## 6. Evidence score v1

### 6.1 Signals

All values in [0, 1]. Absent means not computable for the frame: no row, never 0.

| Signal | Definition | Absent when |
|---|---|---|
| `speciesnet_presence` | 1 if SpeciesNet wrote a non-blank media-level row (animal, human, vehicle, unknown), else 0 | SpeciesNet did not run |
| `speciesnet_max_conf` | Maximum detector confidence over **all** detections, recorded by `SpeciesNetStep` before the threshold filter; 0 when none | SpeciesNet did not run |
| `near_threshold` | `min(1, speciesnet_max_conf / confidence_threshold)`, threshold default 0.2 | `speciesnet_max_conf` absent |
| `gemini_presence` | 1.0 for `clear` or `partial`, 0.8 for `obscured`, 1.0 for a v1 answer, 0 when `has_animal` is false | No Gemini row |
| `motion_frac` | Changed-pixel fraction of the 320x240 grayscale mask against the burst's first frame (the first frame against the second), diff threshold 15 | Singleton, or fewer than two frames of the burst resolved |
| `motion` | `min(1, motion_frac / 0.02)`; `motion_frac > 0.6` (camera shift, light change) gives 0 and a `camera_shift` flag | `motion_frac` absent |
| `neighbour_animal` | 1 if any other frame in the burst has `speciesnet_presence = 1` or Gemini `has_animal`, else 0 | Singleton |
| `edge_presence` | 1 if an `ai_origin='edge'` animal row exists (`human` and `vehicle` rows from a type class do not count, #135); 0 if EXIF `user_comment_fields` carry NN scores and none cleared | No NN scores in EXIF |
| `edge_score` | Highest target-label score / 100 | As above |

### 6.2 Weights, threshold, bands

```python
# domain/burst_evidence.py. Hand-set guesses, replaced by the disagreement matrix.
WEIGHTS_V1 = {
    "speciesnet_presence": 0.50,
    "gemini_presence":     0.50,
    "neighbour_animal":    0.25,
    "motion":              0.15,
    "edge_presence":       0.15,
    "near_threshold":      0.10,
}
THRESHOLD_V1 = 0.50      # score >= threshold -> consensus 'animal'
SUSPICIOUS_V1 = 0.25     # [0.25, 0.50) -> blank, suspicious
WEIGHTS_VERSION = "v1"
# score = round(clamp(sum(weight * value over PRESENT signals), 0, 1), 4); absent adds nothing
```

| Signal | Weight | Why (v1 guess) |
|---|---:|---|
| `speciesnet_presence` | 0.50 | A kept detection reaches the threshold alone |
| `gemini_presence` | 0.50 | Symmetric with SpeciesNet; an `obscured` positive (0.40) needs one cheap signal |
| `neighbour_animal` | 0.25 | Alone it reaches the suspicious band and never flips a frame |
| `motion` | 0.15 | Neighbour plus motion (0.40) stays blank; plus a near-threshold box (0.50) flips |
| `edge_presence` | 0.15 | Treated like motion until its per-version precision is measured |
| `near_threshold` | 0.10 | Weak but real; a kept box already counts through `speciesnet_presence` |

Recall-biased: either fast model carries a frame alone, cheap evidence only adds, nothing
subtracts. The score is an ordering, not a probability.

| Band | Consensus | Handling |
|---|---|---|
| `score >= 0.50` | `animal` (or SpeciesNet's non-blank type) | Crop, species, event |
| `0.25 <= score < 0.50` | `blank`, suspicious | Top of the review queue; escalation candidates |
| `score < 0.25` | `blank`, confirmed | Source of the random low-risk sample (section 13) |

### 6.3 Worked example: a six-frame burst (test fixture)

Fixture for `tests/test_burst_evidence.py::test_six_frame_burst_worked_example_section_6_3`*.
SpeciesNet threshold 0.2, no edge model (`edge_presence` absent), prompt v2.

| Frame | SpeciesNet | `max_conf` | `near` | Gemini | `motion_frac` | `motion` | neighbour | Score | Consensus |
|---:|---|---:|---:|---|---:|---:|---:|---:|---|
| 1 | blank | 0.03 | 0.15 | no | 0.000 | 0.00 | 1 | 0.2650 | blank, suspicious |
| 2 | blank | 0.14 | 0.70 | yes, partial | 0.012 | 0.60 | 1 | 0.9100 | **animal** (recovered) |
| 3 | animal 0.71 | 0.71 | 1.00 | yes, clear | 0.031 | 1.00 | 1 | 1.0000 | animal |
| 4 | animal 0.66 | 0.66 | 1.00 | yes, clear | 0.028 | 1.00 | 1 | 1.0000 | animal |
| 5 | blank | 0.17 | 0.85 | no | 0.009 | 0.45 | 1 | 0.4025 | blank, suspicious |
| 6 | blank | 0.02 | 0.10 | no | 0.001 | 0.05 | 1 | 0.2675 | blank, suspicious |

## 7. Consensus row contract

One row per media, written through
`delete_superseded_ai_observations(svc, media_ids, "evidence_fusion_v1")`. Columns per
ww-backend `supabase/schemas/public/tables/35_observations.sql`:

| Column | Value | Note |
|---|---|---|
| `id` | new uuid | |
| `deployment_id`, `media_id` | the media's | composite FK |
| `observation_event_id` | NULL | `events.py` links it later |
| `observation_level` | `'media'` | |
| `observation_type` | SpeciesNet's kept non-blank type (`human`, `vehicle`, `unknown`, `animal`), else `'animal'` if `score >= 0.50`, else `'blank'` | Gemini answers only animal or blank |
| `taxon_id`, `scientific_name`, `vernacular_name` | NULL | Presence only in v1; species stays on the per-model rows (precedence human > cloud > edge, `AI-ARCHITECTURE.md`) |
| `bbox_x/y/w/h` | NULL | No box fusion in v1 |
| `classifier_category`, `crop_url`, `count`, `life_stage`, `sex`, `behavior`, `individual_id` | NULL | |
| `source_type` | `'consensus'` | |
| `ai_origin` | NULL | the CHECK allows it for consensus rows |
| `source_model_id` | NULL | no `ai_models` row for the fusion |
| `source_model_version` | `'evidence_fusion_v1'` | the replace key |
| `annotator_id`, `reviewer_id` | NULL | |
| `review_status` | `'ai_reviewed'` | **not** `'consensus_approved'`, which `active_learning.py::_HUMAN_REVIEWED` counts as human truth |
| `confidence` | the evidence score | an ordering, not a probability |
| `classification_method` | `'machine'` | |
| `classified_by` | `'evidence_fusion_v1'` | |
| `classification_timestamp` | run time, UTC ISO | |
| `classification_probability`, `embedding_run_id`, `cluster_id`, `observation_tags`, `deleted_at` | NULL | |
| `observation_comments` | `evidence_fusion_v1 score=0.91 threshold=0.50 speciesnet=0 gemini=1.0 neighbour=1 motion=0.60 edge=absent near=0.70` | audit line, under 500 characters |

Readers (#170): the Annotations card and the detection notifications follow this row's
`observation_type` for presence when no human verdict exists, and take the species from the
per-model rows (`photoVerdict`, `photo_detections`).

Uniqueness is enforced by the writer. If ww-backend wants it in the schema:
`unique (media_id) where source_type = 'consensus' and deleted_at is null` (partial index, not
part of the `media_evidence` issue).

## 8. `media_evidence` contract

Owned by ww-backend; full DDL, RLS and pgTAP in
[ww-backend#208](https://github.com/wildlifeai/ww-backend/issues/208).

```sql
media_evidence(
  id uuid pk,
  media_id uuid not null fk media,
  deployment_id uuid not null,
  signal text not null,
  value float4,
  value_text text,
  source text not null,
  source_version text,
  computed_at timestamptz not null default now(),
  run_id uuid
)
unique (media_id, signal, source, source_version)
RLS mirroring observations
```

| Rule | Contract |
|---|---|
| Re-run | Same `source_version` upserts; a new one adds rows and keeps the old |
| Values | `value` for numbers, `value_text` for identities and labels; at least one set |
| `run_id` | Not a foreign key, because the `annotation_runs` row is best-effort |
| Access | Website writes with the service role; `authenticated` reads under the `observations` deployment-to-project scope |
| Signal names | Enumerated in `services/media_evidence.py::SIGNALS` and `SOURCES`, not a CHECK, so a new signal or source is a code change, not a migration |
| Table missing | `services/media_evidence.py::write_signals`* logs `media_evidence_write_skipped` and returns 0; the consensus row and its audit line are still written |

| Signal | `value` | `value_text` | `source` (`source_version`) |
|---|---|---|---|
| `speciesnet_presence` | 0 or 1 | | `speciesnet` (`speciesnet-v4.0.1a`) |
| `speciesnet_max_conf` | 0 to 1 | | `speciesnet` |
| `gemini_presence` | 0 or 1 (`has_animal`) | | `gemini` (`<model id>:<prompt version>`, so a new prompt adds rows) |
| `gemini_visibility` | clear 1.0, partial 0.66, obscured 0.33, none 0 | label | `gemini` |
| `gemini_size` | tiny 0.25, small 0.5, medium 0.75, large 1.0, none 0 | label | `gemini` |
| `motion_frac` | 0 to 1 | | `motion` (`motion_v1`) |
| `edge_presence` | 0 or 1 | | `edge` (`evidence_fusion_v1`) |
| `edge_score` | 0 to 1 | label | `edge` |
| `burst_id` | | `<deployment_id>:<trigger or first media id>` | `bursts` (`bursts_v1`) |
| `burst_index` | 0-based | | `bursts` |
| `burst_len` | integer | | `bursts` |
| `burst_animal_count` | integer, other frames with a model positive | | `bursts` |
| `neighbour_animal` | 0 or 1 | | `bursts` |
| `evidence_score` | 0 to 1 | | `fusion` (`evidence_fusion_v1`) |
| `evidence_threshold` | 0.50 | | `fusion` |
| `evidence_weights_version` | | `v1` | `fusion` |
| `crop_method` | | `detector`, `vlm_bbox` or `motion_roi`: how the photo's animal was localised, the first of SpeciesNet's box, Gemini's box, the motion ROI | `crop` (`animal-crop-v1`) |
| `quality_class` | | `good`, `corrupted`, `dark`, `overexposed`, `underexposed`, `ir_low_contrast` or `motion_blur` (`domain/image_quality.py::assess`) | `quality` (`quality_v1`) |
| `quality_sharpness` | Laplacian variance at the preview's size; none when the frame does not decode | | `quality` |

## 9. Gemini prompt v2: structured evidence

Replaces the v1 prompt and schema in `services/gemini_presence.py`*; the contact sheet asks
the same fields per cell. The JSON schema enumerates every string, so a stray label is a parse
error.

**Not the default (2026-10-09).** Production stays on v1: on the 632 labelled frames both
answered, v2 matched v1 on wildlife (98.8% vs 98.1% recall) at about $0.35 vs $0.21 per 1,000
frames (726 vs 473 tokens per frame) and called 68 of 82 person frames an animal, so v2 stays
selectable for the eval and v3 is the next try
([September report §6.5](../2026-09_false-negatives-and-vlm-audit/README.md#65-results)).

```text
Examine this camera trap image. It may have been automatically flagged as empty. Inspect
foliage, shadows, ground textures and the frame borders for wildlife evidence: reflective
eye shine, a body outline, fur or feather texture, a partial limb, tail, ear or snout,
or a motion-blur trail. Small rodents very close to the lens on night IR frames can appear
as a dark low-contrast shape with no eye shine and no clear outline. Insects and spiders
on the lens do not count. Return JSON:
  has_animal: bool
  animal_visibility: "clear" | "partial" | "obscured" | "none"
  animal_size: "tiny" | "small" | "medium" | "large" | "none"   (share of the frame:
      under 2%, 2 to 10%, 10 to 30%, over 30%)
  animal_location: "centre" | "edge" | "corner" | "none"
  visual_conditions: list of "night_ir", "low_light", "motion_blur", "rain", "fog",
      "lens_obstruction", "overexposed", "underexposed", "vegetation", "none"
  evidence: list of "eye_shine", "body_outline", "fur_texture", "limb", "tail", "head",
      "motion_trail", "shadow", "none"
  description: one sentence
  bbox: [ymin, xmin, ymax, xmax] normalised to 0-1000 when an animal is visible, else null
```

No `confidence` is requested. The Gemini row's `observations.confidence` is computed, displayed
and **not** a fusion input (fusion reads `has_animal` and the visibility label only):

```text
gemini_confidence = clamp(visibility_weight[animal_visibility]
                          + 0.05 x min(3, len(evidence) excluding "none"), 0, 1)
visibility_weight = {clear: 0.85, partial: 0.70, obscured: 0.50, none: 0.0}
```

`animal_size` and `animal_location` feed the automatic strata of section 10.

## 10. Stratified benchmark

Recall per stratum with `n` and a 95% Wilson interval; no stratum reported as a number below
30 animal frames.

| Stratum | Derivation | How |
|---|---|---|
| day / night IR | automatic | EXIF `flash_fired` (tag 0x9209 bit 0, or MakerNote field 8: visible 1, IR 2), else the WW500 exposure, else the greyscale ratio (`domain/image_quality.py::light_of`, [#302](https://github.com/wildlifeai/ww-website/issues/302)) |
| deployment | automatic | `media.deployment_id`; in file-based tools the EXIF deployment id it is matched from, first 8 characters, plus the export folder |
| burst length | automatic | `burst_len` |
| size | automatic with a box | box area over frame area, SpeciesNet box else Gemini box, in prompt v2's four sizes (tiny under 2%, small to 10%, medium to 30%, large above) so box, model and human share one vocabulary; else `gemini_size` |
| border | automatic with a box | box within 2% of a frame edge; else `animal_location` in (`edge`, `corner`) |
| motion blur | automatic proxy, human confirms | `domain/image_quality.py::laplacian_sharpness` below a cut set from labelled frames. The cut is provisional: JPEG compression alone lowers the measure (the same WW500 scene reads about 25 as a JPEG and 68 as a BMP), and the labelled set has no human `motion_blur` labels yet, so `eval_presence.py` still leaves this stratum out |
| close / distant | human | `distance` column |
| camouflaged, partial | human | `visibility` column |
| rain, vegetation, fog, obstruction | human | `conditions` column; the quality stage (issue 5) automates these later |
| genuine blank | label | `has_animal = 0` |
| human, vehicle | human | `label` column (`person`); vehicle not labelled yet |

Columns appended to `scripts/label_presence.py`'s CSV, all optional, old CSVs still read:

| Column | Values | Status |
|---|---|---|
| `animal_size` | `tiny`, `small`, `medium`, `large` | Built |
| `visibility` | `clear`, `partial`, `obscured`, `camouflaged`, `border` | Built |
| `conditions` | comma list from prompt v2's `visual_conditions` (semicolons also read) | Built, keys for all but `overexposed`, `underexposed` |
| `subject` | `animal`, `human`, `vehicle`, `empty`, `unsure` | Not added: `label` already holds animal, empty, unsure and person |
| `distance` | `close`, `mid`, `far`, `na` | Built |
| `taxon` | free text | Not added: not a presence stratum |

**Status (2026-10-10, [#163](https://github.com/wildlifeai/ww-website/issues/163)).**
`scripts/eval_presence.py` prints every stratum above but motion blur and vehicle, with `n`, the Wilson
interval and the 30-frame floor; a human `animal_size`, `border` visibility or `night_ir`
condition overrides the automatic value. Results on the labelled set:
[September report §6.5](../2026-09_false-negatives-and-vlm-audit/README.md#65-results).

## 11. Cost model per 100,000 frames

USD. Unknown stays unknown.

| Stage | Layer | Per 100,000 frames | Status | Source |
|---|---|---|---|---|
| Gemini presence, `single`, online, prompt v1 | L4 | **$21.00** ($0.21 per 1,000) | measured 2026-09-28, 600 frames | September report §6.6 |
| Gemini presence, prompt v2 | L4 | **$35** ($0.35 per 1,000) | measured 2026-10-09, 962 frames; not the default | September report §6.5 |
| Gemini presence, Batch API | L4 | **$10.50** | estimated, published 50% discount | September report §6.3 |
| Gemini contact sheet | L4 | unknown (7 sheets scored) | unknown | September report §6.6 |
| SpeciesNet, BioCLIP, DINOv3 on the Azure T4 | L2, L3, L5 | unknown: 1 to 2 s per image, T4 per-second rate not recorded | unknown | [cloud-infrastructure.md](../../resources/cloud-infrastructure.md) |
| Same on the Cloud Run L4 job | L2, L3, L5 | **$35 to $70** (1 to 2 s per image at the L4 job rate), plus cold starts per execution | estimated; L4 speed unverified | [migration report §6.2](../_archive/2026-09_gcp-pilot-and-migration/README.md#62-the-worker-cost-per-photo) |
| Media resolve from Drive | L1 | unknown | unknown | |
| Burst grouping, motion, near-threshold | L3 | negligible, not measured (NumPy at 320x240, no extra download) | estimated | `domain/motion_roi.py` |
| Edge presence | L2 | $0 (parsed from EXIF at upload) | fact | `domain/exif.py` |
| Fusion rows | L4 | 100,000 consensus rows + about 1.6 million `media_evidence` rows, about 150 MB | estimated | 16 signals x 100 bytes |
| Human review | L6 | `100,000 x share_reviewed x t_review / 60 x rate` | unknown | |

## 12. Cost per recovered false negative

```text
recovered_FN(S) = |{ frames : SpeciesNet blank,
                              consensus animal because of S,
                              human confirms animal }|

cost_per_recovered_FN(S) = total_cost(S) / recovered_FN(S)

human_cost_per_FN = (blank_frames x t_review / 60 x rate) / FN_among_blanks
```

`total_cost(S)` from `PipelineStepResult.cost_usd` (Gemini), the GPU line (models), review time
(humans). A stage stays while `cost_per_recovered_FN(S) < human_cost_per_FN`, reported per
deployment and per stratum; unseen misses are estimated from the random sample of section 13.

## 13. Escalation budget

Target wiring once the score is calibrated; not production now.

| Rule | Contract |
|---|---|
| Budget | `B` frames per deployment per upload batch, from USD at the measured per-frame price; project setting with a default |
| Allocation | Batch blanks ranked by `evidence_score` descending, top `B` sent; at most 3 calls per burst (its representative frames) |
| Random sample | 5% of `B` drawn uniformly from `score < 0.25`; the miss rate there, with a Wilson interval, estimates what the budget never sees; recorded as `escalation_reason = budget \| random` (v2 signal) |
| Outcome | A VLM positive re-enters fusion; still suspicious goes to the review queue |
| Report per deployment | frames, blanks, escalated, recovered, random-sample miss rate, spend, `cost_per_recovered_FN` |

## 14. Disagreement matrix

`domain/disagreement.py` computes it in Python from `observations` and `media_evidence`, and
`backend/scripts/disagreement_matrix.py` writes it for chosen deployments (usage in its header).
The view below would let SQL read the same verdicts; it is an option for ww-backend, not filed.

How each verdict is read, where the Python differs from a plain non-blank test:

- **Edge** comes from `media_evidence` because edge rows exist only for positives. Without the
  signal, a camera animal row still counts as 1 (`human` and `vehicle` rows do not, #135).
- **Motion** is 1 from 0.02 to 0.6. Above that the whole frame changed, and the fusion reads it as
  no motion (section 6.1).
- **Human** is the verdict the photo's card shows (`public_api.photo_verdict`), when a person
  reviewed the photo. An iNaturalist identification is never one.

```sql
-- One verdict per source per media: 1 = animal, 0 = blank, NULL = no verdict.
create or replace view media_verdicts with (security_invoker = true) as
select
  m.id            as media_id,
  m.deployment_id,
  max(case when o.source_type = 'ai' and o.ai_origin = 'cloud'
            and o.source_model_version like 'speciesnet%'
           then (o.observation_type <> 'blank')::int end)                       as speciesnet,
  max(case when o.source_type = 'ai' and o.ai_origin = 'cloud'
            and o.source_model_version like 'gemini%'
           then (o.observation_type <> 'blank')::int end)                       as gemini,
  max(case when e.signal = 'edge_presence'    then e.value::int end)            as edge,
  max(case when e.signal = 'motion_frac'      then (e.value between 0.02 and 0.6)::int end) as motion,
  max(case when o.source_type = 'consensus'
           then (o.observation_type <> 'blank')::int end)                       as consensus,
  max(case when o.source_type = 'human'
            or o.review_status in ('human_reviewed', 'expert_reviewed', 'consensus_approved')
           then (o.observation_type <> 'blank')::int end)                       as human,
  max(case when e.signal = 'evidence_score'   then e.value end)                 as evidence_score
from media m
left join observations o
  on o.media_id = m.id and o.deleted_at is null and o.observation_level = 'media'
left join media_evidence e
  on e.media_id = m.id
where m.deleted_at is null
group by m.id, m.deployment_id;

-- The matrix for one deployment: every combination, how often, and how often a human agreed.
select speciesnet, gemini, edge, motion, consensus, human, count(*) as frames
from media_verdicts
where deployment_id = :deployment_id
group by 1, 2, 3, 4, 5, 6
order by frames desc;
```

| Metric | From the matrix |
|---|---|
| Per combination | frames, reviewed, called animal by a person, that share, and the share where the person agreed with the consensus |
| Per-model recall | `human = 1` rows split by each model's column |
| Combined recall | `human = 1` rows, `consensus` column |
| Suspicious-band recall | of the `human = 1` rows the consensus called blank, the share with `0.25 <= evidence_score < 0.50` |
| v2 weights | least squares of the score against the person's verdict over the reviewed photos, each weight in [0, 1]; a signal that says animal on under 30 reviewed photos keeps its v1 weight (section 16's guard), and so does `near_threshold`, which is not a verdict |

State on 2026-12-06: built and tested on fixed rows, not yet run on a reviewed deployment. That
deployment's matrix and the v2 weights fitted to it go here when it is, and then the weights go
into `burst_evidence.py` as `v2` (#166).

## 15. False-negative dataset

Every frame where a presence model said blank and a human said animal; append-only, dated, and
a benchmark run cites its snapshot.

```text
fn-dataset/                              (a prefix in the environment's S3 bucket)
  index.csv
  <deployment_id>/<media_id>.jpg         (the full frame, never a crop)
  snapshots/<YYYY-MM-DD>/index.csv       (frozen copies used by a benchmark run)
```

| Column | Meaning |
|---|---|
| `media_id`, `deployment_id`, `burst_id` | identity |
| `missed_by` | semicolon list of `speciesnet`, `gemini`, `edge`, `motion`, `consensus` |
| `recovered_by` | the signal or stage that flipped it, or `human` |
| `taxonomy` | `ir_low_contrast`, `camouflage`, `partial_body`, `small_subject`, `motion_blur`, `rain`, `vegetation`, `border`, `other` |
| `strata` | the automatic strata of section 10 |
| `human_label`, `labelled_by`, `labelled_at`, `notes` | as in `label_presence.py` |

```sql
select o_model.media_id, o_model.source_model_version as missed_by
from observations o_model
join observations o_human
  on o_human.media_id = o_model.media_id and o_human.deleted_at is null
 and (o_human.source_type = 'human'
      or o_human.review_status in ('human_reviewed', 'expert_reviewed', 'consensus_approved'))
 and o_human.observation_type = 'animal'
where o_model.source_type = 'ai' and o_model.observation_type = 'blank'
  and o_model.deleted_at is null;
```

**Status (6 Dec 2026, [#167](https://github.com/wildlifeai/ww-website/issues/167)).**
`backend/scripts/export_fn_dataset.py` appends the misses of the projects or deployments it is
given to `index.csv` in a folder (`--out`), with the columns above and each photo's
`file_path`, `preview_url` and `animal_crop_url`, and `--snapshot` freezes a dated copy. How a
miss and its stages are worked out is in `backend/app/domain/fn_dataset.py`. A miss is read from
the database when the export runs, not recorded when a person changes the label, so a label from
the viewer, the grid or the Wildlife Brain counts alike. A person fills in `taxonomy` and `notes`
in the index, which only gains rows, so the next export keeps them. `strata` carries what the
database gives without the image: `burst_len`, and Gemini's `size`. The folder lives under the
`fn-dataset/` prefix of the environment's S3 bucket (decided 6 Dec 2026, no ww-backend change;
the buckets are in [cloud infrastructure](../../resources/cloud-infrastructure.md)). The script
writes a local folder: sync the prefix down first (`aws s3 sync s3://<bucket>/fn-dataset/ <out>`),
so a person's columns carry over, export, then sync it back up. Not built: the full frames.

## 16. Learned cascade

Last in priority.

| | Contract |
|---|---|
| Target | Among SpeciesNet blanks, `y = 1` if a human confirmed an animal (FN dataset plus human-labelled blanks that stayed blank) |
| Inputs | `motion_frac`, `edge_score`, `burst_len`, `burst_animal_count`, `burst_index`, `speciesnet_max_conf`, DINO anomaly (`media_embeddings.is_outlier`, `cluster_confidence`), border proximity, quality class, neighbour agreement, the deployment's measured miss rate, time of day |
| Model | Logistic regression first; gradient boosting only if it wins on the stratified benchmark |
| Output | `fn_risk` in [0, 1], stored as `evidence_score` with `evidence_weights_version = 'learned_v1'` |
| Cut points | Per deployment, from the escalation budget, maximising expected recovered FN per dollar |
| Guard | A stratum with under 30 positives keeps the hand weights |
| Test set | The random low-risk sample of section 13, never trained on |

## 17. Not yet, and open items

Not yet: no vote and no Gemini replacing SpeciesNet (section 1); no auditor-only wiring; no
self-hosted VLM; no box fusion, species on the consensus row, DINO attention, quality
classifier or learned classifier in this iteration; no hand-tuning beyond the v1 guesses; no
change to `events.py`; no `observations` schema change from this repo.

Tracking. State on 2026-11-26: #163, #170, #171, ww-backend#208 (the table is ww-backend's
`47b_media_evidence.sql`) and ww-backend#209 are closed; #164 to #169 and Seeed#242 are open.

| # | Issue | Acceptance criterion |
|---|---|---|
| 4 | [#163](https://github.com/wildlifeai/ww-website/issues/163) stratified benchmark | Recall with `n` and interval for every stratum with 30 or more animal frames |
| 5 | [#164](https://github.com/wildlifeai/ww-website/issues/164) image-quality stage | Every frame has a `quality_class`; `night_ir` and `motion_blur` agree with humans on at least 90% of 200 frames |
| 6 | [#165](https://github.com/wildlifeai/ww-website/issues/165) localisation recovery | A consensus-animal frame with no detector box gets a crop and a species row naming its `crop_method` |
| 7 | [#166](https://github.com/wildlifeai/ww-website/issues/166) disagreement matrix (the `media_verdicts` view follows [ww-backend#208](https://github.com/wildlifeai/ww-backend/issues/208)) | Every verdict combination with count and human-agreement share per deployment; v2 weights recorded here |
| 8 | [#167](https://github.com/wildlifeai/ww-website/issues/167) human-review loop and FN dataset | A human flipping a blank to animal produces an `index.csv` row with `missed_by` and `taxonomy` |
| 9 | [#168](https://github.com/wildlifeai/ww-website/issues/168) escalation budget and random sample | Per-deployment report as in section 13; calls never exceed `B` |
| 10 | [#169](https://github.com/wildlifeai/ww-website/issues/169) learned FN-risk classifier | Suspicious-only recall at the same budget at or above v1's, per stratum |
| P1 | [ww-backend#208](https://github.com/wildlifeai/ww-backend/issues/208) `media_evidence` table | Table, unique constraint, RLS and pgTAP merged; the website writer's skip path no longer fires on dev |
| P2 | [Seeed#242](https://github.com/wildlifeai/Seeed_Grove_Vision_AI_Module_V2/issues/242) capture-sequence EXIF tag | Frames of one trigger carry one trigger id and their index; `exif.py` parses it; the grouper uses it |
| P3 | [ww-backend#209](https://github.com/wildlifeai/ww-backend/issues/209) `ai_models` row for the Gemini model | A Gemini-only run records `annotation_runs` without `annotation_run_record_failed` |
| P4 | done in #155 (`speciesnet_max_conf` before the threshold filter) | |
| P5 | done in #179 ([#162](https://github.com/wildlifeai/ww-website/issues/162), per-crop classification writes its own row on the detection's box) | |
| P6 | [#170](https://github.com/wildlifeai/ww-website/issues/170) badge and notifications read the consensus row | Both follow the consensus row when one exists |
| P7 | done in #155 (one burst grouper, `BURST_GAP_SECONDS` 10 s) | |
| P8 | [#171](https://github.com/wildlifeai/ww-website/issues/171) GPU seconds per frame in the run log | Every run logs seconds per frame for each GPU step |
| E | done in #178 ([#161](https://github.com/wildlifeai/ww-website/issues/161), both paths reflect Camera AI before the pipeline, and edge rows no longer make it skip a frame) | |

Open items:

- Unmeasured: the Azure T4 per-second rate, L4 seconds per image, DINOv3 time per frame,
  contact-sheet cost on real burst lengths, and the placeholder 0.02 (motion saturation).
- Cached v1 verdicts: 632 is the cache copy saved beside the September report on 2026-09-28,
  664 is the scratchpad cache after the 2026-09-29 resume; both are prompt v1, superseded by v2.
