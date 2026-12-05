import { describe, expect, it } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import { PAGE_SIZE } from './liveObservations'
import { countPersonAgreement, parsePersonCell, readPersonAgreement, type PersonRow } from './personAgreement'

const ai = (media_id: string, ai_origin: string | null, over: Partial<PersonRow> = {}): PersonRow =>
  ({ media_id, ai_origin, source_type: 'ai', observation_type: 'human', classification_method: 'machine', ...over })
const human = (media_id: string, observation_type: string, over: Partial<PersonRow> = {}): PersonRow =>
  ({ media_id, observation_type, source_type: 'human', classification_method: 'human', ai_origin: null, ...over })

describe('countPersonAgreement', () => {
  it('splits the photos by which AI says person, counting a photo once', () => {
    const r = countPersonAgreement(10, [
      ai('p1', 'edge'), ai('p1', null), ai('p1', 'cloud'),
      ai('p2', 'edge'),
      ai('p3', 'cloud'), ai('p3', 'cloud'),
      // Not a person result: a consensus row, an animal row.
      ai('p4', null, { source_type: 'consensus' }), ai('p5', 'edge', { observation_type: 'animal' }),
    ], [])
    expect(r.cells).toEqual({ both: 1, camera: 1, cloud: 1, neither: 7 })
    expect(r).toMatchObject({ photos: 10, reviewed: 0, cameraRight: 0, cloudRight: 0 })
  })

  it("scores each AI against the person's answer on reviewed photos", () => {
    const r = countPersonAgreement(10, [ai('p1', 'edge'), ai('p1', 'cloud'), ai('p2', 'edge')], [
      human('p1', 'human'), // both right
      human('p2', 'animal'), // camera wrong, cloud right
      human('p6', 'blank', { source_type: null }), // an older human row: both right
      human('p7', 'animal'), human('p7', 'human'), // a person in one of two rows: both wrong
      human('p8', 'human', { source_type: 'ai', classification_method: 'machine' }), // not a person's answer
    ])
    expect(r).toMatchObject({ reviewed: 4, cameraRight: 2, cloudRight: 3 })
  })

  it('never counts fewer than no photos with neither', () => {
    expect(countPersonAgreement(0, [ai('p1', 'edge')], []).cells.neither).toBe(0)
  })
})

describe('parsePersonCell', () => {
  it('reads a ?person= value, ignoring anything else', () => {
    expect(parsePersonCell('camera')).toBe('camera')
    expect(parsePersonCell('Camera')).toBe('')
    expect(parsePersonCell(null)).toBe('')
  })
})

type Call = [string, ...unknown[]]
type Answer = { data?: unknown[] | null; count?: number | null; error: { message: string } | null }

/** A client that records each query's calls; `range` and `limit` end a read, and a head count
 *  awaits the query itself. */
function fakeDb(answer: (calls: Call[]) => Answer) {
  const queries: Call[][] = []
  const db = {
    from: (table: string) => {
      const calls: Call[] = [['from', table]]
      queries.push(calls)
      const chain: Record<string, unknown> = {
        then: (resolve: (v: unknown) => void) => resolve(answer(calls)),
      }
      for (const m of ['select', 'eq', 'is', 'or', 'order']) {
        chain[m] = (...args: unknown[]) => { calls.push([m, ...args]); return chain }
      }
      for (const m of ['range', 'limit']) {
        chain[m] = (...args: unknown[]) => { calls.push([m, ...args]); return Promise.resolve(answer(calls)) }
      }
      return chain
    },
  }
  return { db: db as unknown as SupabaseClient, queries }
}

const has = (calls: Call[], call: Call) => calls.some(c => JSON.stringify(c) === JSON.stringify(call))

describe('readPersonAgreement', () => {
  it('reads nothing more when the camera has written no results on the deployment', async () => {
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    expect(await readPersonAgreement(db, 'd1')).toBeNull()
    expect(queries).toHaveLength(1)
    expect(queries[0]).toEqual([
      ['from', 'observations'], ['select', 'id, media!inner(deleted_at)'], ['eq', 'deployment_id', 'd1'],
      ['eq', 'source_type', 'ai'], ['eq', 'ai_origin', 'edge'], ['is', 'deleted_at', null], ['is', 'media.deleted_at', null],
      ['limit', 1],
    ])
  })

  it('pages the person rows past 1,000 and counts the live photos', async () => {
    const edgeRows = Array.from({ length: PAGE_SIZE + 5 }, (_, i) => ({ ...ai(`m${i}`, 'edge'), media: { deleted_at: null } }))
    const { db, queries } = fakeDb(calls => {
      if (has(calls, ['from', 'media'])) return { count: 2000, error: null }
      if (has(calls, ['limit', 1])) return { data: [{ id: 'o1' }], error: null }
      if (has(calls, ['eq', 'observation_type', 'human'])) {
        const first = has(calls, ['range', 0, PAGE_SIZE - 1])
        return { data: first ? edgeRows.slice(0, PAGE_SIZE) : edgeRows.slice(PAGE_SIZE), error: null }
      }
      return { data: [{ ...human('m0', 'human'), media: { deleted_at: null } }], error: null }
    })
    const r = await readPersonAgreement(db, 'd1')
    expect(r?.cells).toEqual({ both: 0, camera: PAGE_SIZE + 5, cloud: 0, neither: 2000 - PAGE_SIZE - 5 })
    expect(r).toMatchObject({ reviewed: 1, cameraRight: 1, cloudRight: 0 })

    const aiReads = queries.filter(q => has(q, ['eq', 'observation_type', 'human']))
    expect(aiReads).toHaveLength(2)
    expect(aiReads[1]).toContainEqual(['range', PAGE_SIZE, 2 * PAGE_SIZE - 1])
    // Live rows on live photos only, as every Insights count.
    expect(aiReads[0]).toContainEqual(['is', 'deleted_at', null])
    expect(aiReads[0]).toContainEqual(['is', 'media.deleted_at', null])
    const humanRead = queries.find(q => has(q, ['or', 'source_type.eq.human,and(source_type.is.null,classification_method.eq.human)']))
    expect(humanRead).toContainEqual(['eq', 'deployment_id', 'd1'])
  })

  it('throws rather than show a false zero', async () => {
    const { db } = fakeDb(calls => (has(calls, ['limit', 1])
      ? { data: [{ id: 'o1' }], error: null }
      : { data: null, count: null, error: { message: 'denied' } }))
    await expect(readPersonAgreement(db, 'd1')).rejects.toThrow('denied')
  })
})
