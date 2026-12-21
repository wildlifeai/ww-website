/**
 * The picked camera's deployment on the Realtime page (/field): what the person who set it up
 * wrote, the camera's own counts since it went out, its newest messages, and what its uploaded
 * photos were labelled. Drawn by components/data/DeploymentDetails.tsx.
 *
 * - The notes are the deployment's own columns (ww-backend `deployments`): the comments written
 *   at setup and at collection, the location description, habitat, feature, bait and camera
 *   height, and the AI model it was deployed with (`ai_models`, embedded by `ai_model_id`; null
 *   when the viewer cannot read the model). Every role that sees the camera reads its deployment.
 * - The counts since deployment are the sums of `nn_analyses` and `nn_detections` over its
 *   messages since `deployment_start` (`fetchLorawanCountsSince`), so the first count, which has
 *   no rise to report, is left out, as on the Cameras tab. The camera sends no count of motion
 *   triggers or of photos taken over LoRaWAN, only what its AI model checked and found.
 * - Species come from the deployment's live observations (`insights_observation_counts`, as on
 *   Insights), which exist only once photos have been uploaded from the SD card.
 * - The newest messages are the Messages tab's read (`fetchFeedPage`) for this camera alone.
 */
import type { SupabaseClient } from '@supabase/supabase-js'
import { fetchLorawanCountsSince, type NnCounts } from './realtimeReads'
import { fetchFeedPage, type FeedRow } from './lorawanFeed'
import { fetchObservationCounts } from './insightsReads'
import { summariseObservations, type CountRow } from './observationSummary'

/** Messages shown under the notes. */
export const RECENT_MESSAGES = 5

export interface DeploymentNotes {
  name: string | null
  setupNotes: string | null
  collectionNotes: string | null
  locationDescription: string | null
  habitat: string | null
  featureType: string | null
  baitUse: string | null
  /** Metres. */
  cameraHeight: number | null
  /** "Possum detector 1.2", or null when none was recorded or it cannot be read. */
  model: string | null
}

export interface DeploymentDetails {
  notes: DeploymentNotes | null
  /** Labelled observations of its uploaded photos, by species, most first. */
  species: CountRow[]
  /** Every live observation, named or not. */
  observations: number
}

export interface DeploymentRecent {
  /** What the camera counted since it was deployed. */
  totals: NnCounts
  /** Newest first, at most `RECENT_MESSAGES`. */
  messages: FeedRow[]
}

interface NotesRow {
  name: string | null
  start_deployment_comments: string | null
  end_deployment_comments: string | null
  location_description: string | null
  habitat: string | null
  feature_type: string | null
  bait_use: string | null
  camera_height: number | null
  ai_models: { name: string; version: string | null } | null
}

export const NOTES_SELECT = 'name, start_deployment_comments, end_deployment_comments, location_description, '
  + 'habitat, feature_type, bait_use, camera_height, ai_models(name, version)'

/** Trimmed text, or null for none. */
function text(v: string | null | undefined): string | null {
  const t = v?.trim()
  return t ? t : null
}

export function toNotes(r: NotesRow): DeploymentNotes {
  const model = r.ai_models ? [text(r.ai_models.name), text(r.ai_models.version)].filter(Boolean).join(' ') : ''
  return {
    name: text(r.name),
    setupNotes: text(r.start_deployment_comments),
    collectionNotes: text(r.end_deployment_comments),
    locationDescription: text(r.location_description),
    habitat: text(r.habitat),
    featureType: text(r.feature_type),
    baitUse: text(r.bait_use),
    cameraHeight: r.camera_height,
    model: model || null,
  }
}

/** CamtrapDP's `featureType` and `baitUse` values in words. */
const WORDS: Record<string, string> = {
  roadTrail: 'Road or trail', waterSource: 'Water source', burrow: 'Burrow', nestSite: 'Nest site',
  none: 'None', scent: 'Scent', food: 'Food', visual: 'Visual', acoustic: 'Acoustic', other: 'Other',
}

/** The notes as label and value, in the order shown; empty ones left out. */
export function noteRows(n: DeploymentNotes): { label: string; value: string }[] {
  const rows: [string, string | null][] = [
    ['Setup notes', n.setupNotes],
    ['Collection notes', n.collectionNotes],
    ['Location', n.locationDescription],
    ['Habitat', n.habitat],
    ['Feature', n.featureType && (WORDS[n.featureType] ?? n.featureType)],
    ['Bait', n.baitUse && (WORDS[n.baitUse] ?? n.baitUse)],
    ['Camera height', n.cameraHeight == null ? null : `${n.cameraHeight} m`],
    ['AI model', n.model],
  ]
  return rows.flatMap(([label, value]) => (value ? [{ label, value }] : []))
}

/** The deployment's notes and its uploaded photos' species: read once when the camera is picked. */
export async function fetchDeploymentDetails(
  db: SupabaseClient, deployment: { id: string; project_id: string },
): Promise<DeploymentDetails> {
  const [notesRead, counts] = await Promise.all([
    db.from('deployments').select(NOTES_SELECT).eq('id', deployment.id).maybeSingle(),
    fetchObservationCounts(db, [deployment], true),
  ])
  if (notesRead.error) throw new Error(notesRead.error.message)
  const summary = summariseObservations(counts)
  return {
    notes: notesRead.data ? toNotes(notesRead.data as unknown as NotesRow) : null,
    species: summary.species,
    observations: summary.total,
  }
}

/**
 * The camera's counts since `deploymentStart` and its newest messages: read again when it sends
 * a message (hooks/useFieldLive.ts). With no start on record the counts are zero.
 */
export async function fetchDeploymentRecent(
  db: SupabaseClient, deploymentId: string, deploymentStart: string | null,
): Promise<DeploymentRecent> {
  const [counts, page] = await Promise.all([
    deploymentStart ? fetchLorawanCountsSince(db, [deploymentId], deploymentStart) : Promise.resolve({}),
    fetchFeedPage(db, [deploymentId], { limit: RECENT_MESSAGES }),
  ])
  return {
    totals: (counts as Record<string, NnCounts>)[deploymentId] ?? { analyses: 0, detections: 0 },
    messages: page.rows,
  }
}
