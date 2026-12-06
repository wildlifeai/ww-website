/**
 * observations.ts — single source of truth for observation provenance + status.
 *
 * Milestone A (annotation-pipeline-review.md):
 *   AN-1  Every human create/edit records review provenance (review_status,
 *         reviewer_id, annotator_id) via the builders below — no surface writes
 *         these fields ad-hoc anymore.
 *   AN-2  `review_status` (then `source_type`) is the authoritative signal for the
 *         annotation badge. `isHumanReviewed` / `isAiLabel` encode that contract so
 *         MediaBrowser and MediaDetail all agree.
 *
 * Data model (ww-backend observations table):
 *   source_type            ai | human | imported | consensus   — who ORIGINATED the row
 *                          | inaturalist (the photo's iNaturalist community ID, #123: shown
 *                          apart, never a verdict; the grid's loaders move it off `observations`)
 *   review_status          unreviewed | ai_reviewed | human_reviewed
 *                          | expert_reviewed | consensus_approved — validation lifecycle
 *   classification_method  human | machine                     — who AUTHORED the label
 *   annotator_id           user FK — who first labelled
 *   reviewer_id            user FK — who verified
 */

// ── Status contract ──────────────────────────────────────────────────────────

/** Review states that mean "a human (or consensus) has validated this label". */
export const HUMAN_REVIEWED_STATES: ReadonlySet<string> = new Set([
  'human_reviewed',
  'expert_reviewed',
  'consensus_approved',
])

/** Minimal shape the status predicates need — every surface's row type satisfies it. */
export interface ObservationStatusFields {
  review_status?: string | null
  source_type?: string | null
  classification_method?: string | null
  /** Which AI layer produced an ai-sourced row: 'edge' (Camera AI) | 'cloud'. */
  ai_origin?: string | null
}

/**
 * True when a human has reviewed/validated this observation.
 * Primary signal: `review_status`. Legacy fallback (rows written before AN-1 that
 * lack a review_status): treat human-authored labels as reviewed.
 */
export function isHumanReviewed(o: ObservationStatusFields): boolean {
  if (o.review_status && HUMAN_REVIEWED_STATES.has(o.review_status)) return true
  if (!o.review_status && (o.classification_method === 'human' || o.source_type === 'human')) return true
  return false
}

/** True when this observation carries an AI-produced label (machine origin). */
export function isAiLabel(o: ObservationStatusFields): boolean {
  return (
    o.source_type === 'ai' ||
    o.classification_method === 'machine' ||
    o.review_status === 'ai_reviewed'
  )
}

/**
 * True for a row a person wrote: `source_type='human'`, or an older row with no `source_type`
 * whose label a person authored. An AI row a reviewer confirmed before UI audit decision 2 keeps
 * `source_type='ai'` and is not one. lib/humanVerdict.ts writes the photo's verdict to this row.
 */
export function isHumanRow(o: ObservationStatusFields): boolean {
  return o.source_type === 'human' || (!o.source_type && o.classification_method === 'human')
}

/** `source_type` of a photo's iNaturalist community identification (#123, ww-backend#435). */
export const INATURALIST_SOURCE = 'inaturalist'

/**
 * True for the photo's iNaturalist community identification: one row per published photo, written
 * by the sync at research grade. It is shown apart and never a verdict, and ww-backend counts it
 * nowhere. The backend's `is_inaturalist_row` (domain/public_api.py) is the same rule.
 */
export function isInatRow(o: ObservationStatusFields): boolean {
  return o.source_type === INATURALIST_SOURCE
}

/** True when the label came from the camera's on-device (edge) model. */
export function isEdgeAi(o: ObservationStatusFields): boolean {
  return isAiLabel(o) && o.ai_origin === 'edge'
}

// ── Photo verdict ────────────────────────────────────────────────────────────

/** Fields the photo verdict reads; every surface's row type satisfies it. */
export interface PresenceFields extends ObservationStatusFields {
  observation_type?: string | null
  scientific_name?: string | null
}

export interface PhotoVerdict<T> {
  /** The row whose name and confidence the card shows, or null. */
  labelObs: T | null
  /** The photo shows as Empty. */
  isEmpty: boolean
}

/**
 * Which verdict a photo's card shows (#170). A human verdict wins. Otherwise the
 * evidence-fusion consensus row (`source_type='consensus'`) decides presence: blank
 * shows Empty, anything else takes its name from the first named per-model row. With
 * neither, the first row, as before the consensus existed. A consensus row a reviewer
 * confirmed is a human verdict, but a reviewed per-model row is preferred as the label, and a
 * person's own row (`isHumanRow`) over an AI row a reviewer confirmed before decision 2.
 * An iNaturalist row (`isInatRow`) is never the verdict: the photo reads as if it had none.
 * The public API's `photo_verdict` (backend/app/domain/public_api.py) is a port: change both.
 */
export function photoVerdict<T extends PresenceFields>(rows: readonly T[]): PhotoVerdict<T> {
  const obs = rows.filter(o => !isInatRow(o))
  const reviewed = obs.filter(isHumanReviewed)
  const human = reviewed.find(isHumanRow) ?? reviewed.find(o => o.source_type !== 'consensus') ?? reviewed[0]
  const consensus = obs.find(o => o.source_type === 'consensus')
  if (!human && consensus) {
    if (consensus.observation_type === 'blank') return { labelObs: null, isEmpty: true }
    const named = obs.find(o => o.source_type !== 'consensus' && o.observation_type !== 'blank' && !!o.scientific_name)
    return { labelObs: named ?? null, isEmpty: false }
  }
  const top = human ?? obs[0] ?? null
  return { labelObs: top, isEmpty: !!top && !top.scientific_name && top.observation_type === 'blank' }
}

// ── Boxes ────────────────────────────────────────────────────────────────────

export interface ObservationBox {
  bbox_x?: number | null
  bbox_y?: number | null
  bbox_w?: number | null
  bbox_h?: number | null
}

/**
 * Boxed observations grouped by position, in input order; unboxed rows are left
 * out. The per-crop classifier writes its own row on its detection's box (#162),
 * so one animal can carry a SpeciesNet row and a classifier row with the same box:
 * a viewer draws each group once and lists every label on it.
 */
export function groupByBox<T extends ObservationBox>(obs: T[]): T[][] {
  const groups = new Map<string, T[]>()
  for (const o of obs) {
    if (o.bbox_x == null || o.bbox_y == null || o.bbox_w == null || o.bbox_h == null) continue
    const key = [o.bbox_x, o.bbox_y, o.bbox_w, o.bbox_h].map(v => v.toFixed(4)).join(',')
    const group = groups.get(key)
    if (group) group.push(o)
    else groups.set(key, [o])
  }
  return [...groups.values()]
}

// CamtrapDP observation types, as a viewer names a row that carries no species.
const TYPE_LABELS: Record<string, string> = {
  animal: 'Animal', human: 'Person', vehicle: 'Vehicle', blank: 'Blank', unknown: 'Unknown',
}

/** What a viewer calls an observation: its common name, else its species, else its type. */
export function observationLabel(o: { vernacular_name?: string | null; scientific_name: string | null; observation_type: string | null }): string {
  if (o.vernacular_name || o.scientific_name) return (o.vernacular_name || o.scientific_name) as string
  return o.observation_type ? (TYPE_LABELS[o.observation_type] ?? o.observation_type) : 'Unlabelled'
}

/**
 * Who gave this opinion, for the viewer's list: the model version for an AI row (SpeciesNet,
 * BioCLIP, the camera, the consensus), the person for a human row.
 */
export function opinionSource(o: ObservationStatusFields & {
  source_model_version?: string | null
  classified_by?: string | null
}): string {
  if (isHumanRow(o)) return o.classified_by || 'A person'
  if (isInatRow(o)) return 'iNaturalist community'
  const version = o.source_model_version
  if (o.source_type === 'consensus') return version ? `Consensus, ${version}` : 'Consensus'
  if (o.ai_origin === 'edge') return version ? `Camera AI, ${version}` : 'Camera AI'
  return version || o.classified_by || 'Cloud AI'
}

// ── Provenance builders ──────────────────────────────────────────────────────

export interface Actor {
  /** Supabase auth uid — equals public.users.id (used for annotator_id / reviewer_id). */
  userId?: string | null
  /** Email, stored in the denormalised `classified_by` text column. */
  userEmail?: string | null
}

/**
 * Fields written when a human CREATES a brand-new observation (manual annotation).
 * Stamps full human provenance: origin, author, reviewer, and lifecycle state.
 */
export function humanCreateFields(actor: Actor) {
  const now = new Date().toISOString()
  const by = actor.userEmail ?? actor.userId ?? 'unknown'
  return {
    source_type: 'human',
    review_status: 'human_reviewed',
    classification_method: 'human',
    classified_by: by,
    classification_timestamp: now,
    annotator_id: actor.userId ?? null,
    reviewer_id: actor.userId ?? null,
  } as const
}

/**
 * Fields merged into a person's own row when a person changes it (lib/humanVerdict.ts).
 * Records the reviewer and keeps the original annotator. AI rows are never edited (UI audit
 * decision 2): a correction or a confirmation is a human row beside them.
 */
export function humanReviewFields(actor: Actor) {
  return {
    review_status: 'human_reviewed',
    classification_method: 'human',
    classified_by: actor.userEmail ?? actor.userId ?? 'unknown',
    classification_timestamp: new Date().toISOString(),
    reviewer_id: actor.userId ?? null,
  } as const
}
