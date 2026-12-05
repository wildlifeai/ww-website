// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Camera AI and Cloud AI on one deployment (#622): per photo, does each say person, and, where a
// person has reviewed the photo, was each right. The review grid filters each cell by the same
// rules (the person filter of gridFilterPlan in lib/gridFilters), so a count opens exactly its
// photos.
//
// - Camera AI says person: a row with source_type 'ai', ai_origin 'edge' and observation_type
//   'human'. The camera writes one only at or above the label's threshold (edge_reflection.py).
// - Cloud AI says person: the same with ai_origin 'cloud', or null on rows older than the column.
//   Consensus rows (source_type 'consensus') do not count.
// - The person's answer: the photo's human rows (isHumanRow); a person says person when one of
//   them is of type 'human'.
//
// The reads go through the observations read policy, as Insights does, and page past PostgREST's
// 1,000-row cap (fetchLiveObservations).
import type { SupabaseClient } from '@supabase/supabase-js'
import { countDeploymentPhotos } from './insightsReads'
import { fetchLiveObservations } from './liveObservations'
import { isHumanRow, type ObservationStatusFields } from './observations'

/** A cell of the table, and the grid filter that opens its photos. */
export type PersonCell = 'both' | 'camera' | 'cloud' | 'neither'

export const PERSON_CELLS: readonly PersonCell[] = ['both', 'camera', 'cloud', 'neither']

export const PERSON_CELL_LABELS: Record<PersonCell, string> = {
  both: 'Both AIs say person',
  camera: 'Only Camera AI says person',
  cloud: 'Only Cloud AI says person',
  neither: 'Neither AI says person',
}

/** The observation type a person class becomes, on the camera (label_map.py) and in the cloud. */
export const PERSON_TYPE = 'human'

/** A `?person=` value, or '' when it is not a cell. */
export function parsePersonCell(value: string | null | undefined): PersonCell | '' {
  return PERSON_CELLS.find(c => c === value) ?? ''
}

/** Camera AI's rows are ai_origin 'edge'; every other AI row is the Cloud AI's. */
export const isCameraOrigin = (aiOrigin: string | null | undefined) => aiOrigin === 'edge'

export interface PersonRow extends ObservationStatusFields {
  media_id: string
  observation_type: string | null
}

export interface PersonAgreement {
  /** Live photos in the deployment. */
  photos: number
  cells: Record<PersonCell, number>
  /** Photos with a person's answer. */
  reviewed: number
  /** Reviewed photos where the AI's answer (person or not) matches the person's. */
  cameraRight: number
  cloudRight: number
}

/** The table from the deployment's live photo count, its AI person rows and its human rows. */
export function countPersonAgreement(
  photos: number, aiRows: readonly PersonRow[], humanRows: readonly PersonRow[],
): PersonAgreement {
  const camera = new Set<string>()
  const cloud = new Set<string>()
  for (const r of aiRows) {
    if (r.source_type !== 'ai' || r.observation_type !== PERSON_TYPE) continue
    ;(isCameraOrigin(r.ai_origin) ? camera : cloud).add(r.media_id)
  }

  const cells: Record<PersonCell, number> = { both: 0, camera: 0, cloud: 0, neither: 0 }
  const either = new Set([...camera, ...cloud])
  for (const id of either) {
    if (camera.has(id) && cloud.has(id)) cells.both++
    else if (camera.has(id)) cells.camera++
    else cells.cloud++
  }
  cells.neither = Math.max(0, photos - either.size)

  // Photo id to whether the person says person.
  const answers = new Map<string, boolean>()
  for (const r of humanRows) {
    if (!isHumanRow(r)) continue
    answers.set(r.media_id, answers.get(r.media_id) === true || r.observation_type === PERSON_TYPE)
  }
  let cameraRight = 0
  let cloudRight = 0
  for (const [id, person] of answers) {
    if (camera.has(id) === person) cameraRight++
    if (cloud.has(id) === person) cloudRight++
  }

  return { photos, cells, reviewed: answers.size, cameraRight, cloudRight }
}

const PERSON_ROW_COLUMNS = 'media_id, observation_type, source_type, classification_method, ai_origin'
/** isHumanRow as a PostgREST filter. */
const HUMAN_ROW = 'source_type.eq.human,and(source_type.is.null,classification_method.eq.human)'

/**
 * The table for one deployment, or null when the camera has written no results there (no model
 * with a label map, or photos from before it), so there is nothing to compare. A failed read
 * throws, so it never shows as a false zero.
 */
export async function readPersonAgreement(db: SupabaseClient, deploymentId: string): Promise<PersonAgreement | null> {
  // One live Camera AI row on a live photo, by fetchLiveObservations' rule, is enough to know.
  const edge = await db.from('observations').select('id, media!inner(deleted_at)')
    .eq('deployment_id', deploymentId).eq('source_type', 'ai').eq('ai_origin', 'edge')
    .is('deleted_at', null).is('media.deleted_at', null)
    .limit(1)
  if (edge.error) throw new Error(edge.error.message)
  if (!edge.data?.length) return null

  const [ai, human, photos] = await Promise.all([
    fetchLiveObservations<PersonRow>(db, {
      columns: PERSON_ROW_COLUMNS, requirePhoto: true,
      filter: q => q.eq('deployment_id', deploymentId).eq('source_type', 'ai').eq('observation_type', PERSON_TYPE),
    }),
    fetchLiveObservations<PersonRow>(db, {
      columns: PERSON_ROW_COLUMNS, requirePhoto: true,
      filter: q => q.eq('deployment_id', deploymentId).or(HUMAN_ROW),
    }),
    countDeploymentPhotos(db, deploymentId),
  ])
  const failed = ai.error ?? human.error
  if (failed) throw new Error(failed.message)
  return countPersonAgreement(photos, ai.data ?? [], human.data ?? [])
}
