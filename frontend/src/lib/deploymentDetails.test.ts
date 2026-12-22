import { describe, expect, it } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import {
  fetchDeploymentDetails, fetchDeploymentRecent, noteRows, toNotes, NOTES_SELECT, RECENT_MESSAGES,
} from './deploymentDetails'
import { FEED_SELECT } from './lorawanFeed'

type Call = [string, ...unknown[]]
type Answer = { data: unknown; error: { message: string } | null }

/** A client that records each query's calls; `answer` gives the reply for a table or function. */
function fakeDb(answer: (target: string, calls: Call[]) => Answer) {
  const queries: Call[][] = []
  const start = (kind: string, target: string, args?: unknown) => {
    const calls: Call[] = args === undefined ? [[kind, target]] : [[kind, target, args]]
    queries.push(calls)
    const chain: Record<string, unknown> = {}
    for (const m of ['select', 'in', 'eq', 'is', 'or', 'order', 'gt', 'gte', 'not', 'limit']) {
      chain[m] = (...a: unknown[]) => { calls.push([m, ...a]); return chain }
    }
    const reply = () => Promise.resolve(answer(target, calls))
    chain.range = (...a: unknown[]) => { calls.push(['range', ...a]); return reply() }
    chain.maybeSingle = () => { calls.push(['maybeSingle']); return reply() }
    chain.then = (resolve: (v: Answer) => void) => resolve(answer(target, calls))
    return chain
  }
  const db = { from: (t: string) => start('from', t), rpc: (f: string, args: unknown) => start('rpc', f, args) }
  return { db: db as unknown as SupabaseClient, queries }
}

const NOTES = {
  name: 'Ridge line 3', start_deployment_comments: ' Strapped to a beech, facing the track. ',
  end_deployment_comments: null, location_description: '', habitat: 'Beech forest', feature_type: 'roadTrail',
  bait_use: 'none', camera_height: 0.6, ai_models: { name: 'Possum detector', version: '1.2' },
}

describe('toNotes and noteRows', () => {
  it('trims the text, drops empty notes and puts CamtrapDP values in words', () => {
    const notes = toNotes(NOTES)
    expect(notes.setupNotes).toBe('Strapped to a beech, facing the track.')
    expect(notes.model).toBe('Possum detector 1.2')
    expect(noteRows(notes)).toEqual([
      { label: 'Setup notes', value: 'Strapped to a beech, facing the track.' },
      { label: 'Habitat', value: 'Beech forest' },
      { label: 'Feature', value: 'Road or trail' },
      { label: 'Bait', value: 'None' },
      { label: 'Camera height', value: '0.6 m' },
      { label: 'AI model', value: 'Possum detector 1.2' },
    ])
  })

  it('has no model when the model cannot be read', () => {
    expect(toNotes({ ...NOTES, ai_models: null }).model).toBeNull()
  })

  it('has no rows for a deployment with nothing written', () => {
    expect(noteRows(toNotes({
      ...NOTES, start_deployment_comments: null, habitat: null, feature_type: null, bait_use: null,
      camera_height: null, ai_models: null,
    }))).toEqual([])
  })
})

describe('fetchDeploymentDetails', () => {
  it("reads the deployment's notes and counts its uploaded photos' labels by species", async () => {
    const { db, queries } = fakeDb(target => target === 'deployments'
      ? { data: NOTES, error: null }
      : {
        data: [
          { deployment_id: 'd1', scientific_name: 'Trichosurus vulpecula', observation_type: 'animal', n: '7' },
          { deployment_id: 'd1', scientific_name: 'Rattus rattus', observation_type: 'animal', n: 2 },
          { deployment_id: 'd1', scientific_name: null, observation_type: 'blank', n: 5 },
        ],
        error: null,
      })
    const got = await fetchDeploymentDetails(db, { id: 'd1', project_id: 'p1' })
    expect(got.notes?.habitat).toBe('Beech forest')
    expect(got.observations).toBe(14)
    expect(got.species.map(s => [s.label, s.count])).toEqual([['Trichosurus vulpecula', 7], ['Rattus rattus', 2]])
    expect(queries[0]).toEqual([['from', 'deployments'], ['select', NOTES_SELECT], ['eq', 'id', 'd1'], ['maybeSingle']])
    expect(queries[1][0]).toEqual(['rpc', 'insights_observation_counts', { p_project_ids: ['p1'], p_deployment_ids: ['d1'] }])
  })

  it('throws a refused read', async () => {
    const { db } = fakeDb(target => target === 'deployments'
      ? { data: null, error: { message: 'permission denied' } }
      : { data: [], error: null })
    await expect(fetchDeploymentDetails(db, { id: 'd1', project_id: 'p1' })).rejects.toThrow('permission denied')
  })
})

describe('fetchDeploymentRecent', () => {
  const message = (id: string, at: string, detections: number | null, analyses: number | null) => ({
    id, deployment_id: 'd1', received_at: at, rssi: null, snr: null, gateway_count: null,
    lorawan_parsed_messages: [{
      kind: 'report', nn_detections: detections, nn_analyses: analyses, battery_mv: 3900, battery_level: null,
      sd_free_pct: 80, self_test_bits: 0, op_index: null, op_value: null, op_error: null,
    }],
  })

  it('sums the counts since deployment start and reads the newest messages', async () => {
    const { db, queries } = fakeDb((_, calls) => calls.some(c => c[0] === 'gte')
      ? { data: [message('m1', '2026-12-19T10:00:00Z', 2, 30), message('m2', '2026-12-19T14:00:00Z', 1, 12)], error: null }
      : { data: [message('m2', '2026-12-19T14:00:00Z', 1, 12)], error: null })
    const got = await fetchDeploymentRecent(db, 'd1', '2026-12-01T00:00:00Z')
    expect(got.totals).toEqual({ detections: 3, analyses: 42 })
    expect(got.messages.map(m => m.id)).toEqual(['m2'])
    expect(queries[0]).toContainEqual(['gte', 'received_at', '2026-12-01T00:00:00Z'])
    expect(queries[1]).toContainEqual(['select', FEED_SELECT])
    expect(queries[1]).toContainEqual(['limit', RECENT_MESSAGES])
  })

  it('counts nothing for a deployment with no start on record', async () => {
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    expect((await fetchDeploymentRecent(db, 'd1', null)).totals).toEqual({ detections: 0, analyses: 0 })
    expect(queries).toHaveLength(1)
  })
})
