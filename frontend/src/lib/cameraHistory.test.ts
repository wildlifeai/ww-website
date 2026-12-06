import { describe, expect, it } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import {
  countsPerDay, dayEdges, durationText, fetchCameraHistory, findGaps, gapLimitMs, historySummary, valueRange,
  windowStart, HISTORY_SELECT, type HistoryMessage,
} from './cameraHistory'
import { PAGE_SIZE } from './liveObservations'

type Call = [string, ...unknown[]]
type Answer = { data: unknown[] | null; error: { message: string } | null }

/** A client that records each query's calls; `range` answers it. */
function fakeDb(answer: (n: number) => Answer) {
  const queries: Call[][] = []
  const db = {
    from: (table: string) => {
      const calls: Call[] = [['from', table]]
      const n = queries.length
      queries.push(calls)
      const chain: Record<string, unknown> = {}
      for (const m of ['select', 'eq', 'gte', 'order']) {
        chain[m] = (...args: unknown[]) => { calls.push([m, ...args]); return chain }
      }
      chain.range = (...args: unknown[]) => { calls.push(['range', ...args]); return Promise.resolve(answer(n)) }
      return chain
    },
  }
  return { db: db as unknown as SupabaseClient, queries }
}

const H = 3_600_000
const msg = (at: number, values: Partial<HistoryMessage> = {}): HistoryMessage =>
  ({ id: `m${at}`, at, rssi: null, snr: null, detections: null, analyses: null, ...values })

describe('windowStart and dayEdges', () => {
  it('starts at local midnight days - 1 before today, and ends at the end of today', () => {
    const now = new Date(2026, 11, 6, 15, 30)
    expect(windowStart(now, 7)).toEqual(new Date(2026, 10, 30))
    expect(windowStart(now, 30)).toEqual(new Date(2026, 10, 7))
    const edges = dayEdges(now, 7)
    expect(edges).toHaveLength(8)
    expect(edges[0]).toBe(new Date(2026, 10, 30).getTime())
    expect(edges.at(-1)).toBe(new Date(2026, 11, 7).getTime())
  })
})

describe('fetchCameraHistory', () => {
  it("reads the deployment's messages since the window's first midnight, oldest first", async () => {
    const now = new Date(2026, 11, 6, 15, 30)
    const rows = [
      { id: 'a', received_at: '2026-12-01T00:00:00Z', rssi: -101, snr: 6.5, lorawan_parsed_messages: [{ nn_detections: 2, nn_analyses: 12 }] },
      // An empty frame: no decoded row, still a message.
      { id: 'b', received_at: '2026-12-01T04:00:00Z', rssi: null, snr: null, lorawan_parsed_messages: [] },
    ]
    const { db, queries } = fakeDb(() => ({ data: rows, error: null }))
    expect(await fetchCameraHistory(db, 'd1', 7, now)).toEqual({
      messages: [
        { id: 'a', at: Date.parse('2026-12-01T00:00:00Z'), rssi: -101, snr: 6.5, detections: 2, analyses: 12 },
        { id: 'b', at: Date.parse('2026-12-01T04:00:00Z'), rssi: null, snr: null, detections: null, analyses: null },
      ],
      readAt: now.getTime(),
    })
    expect(queries[0]).toEqual([
      ['from', 'lorawan_messages'],
      ['select', HISTORY_SELECT],
      ['eq', 'deployment_id', 'd1'],
      ['gte', 'received_at', new Date(2026, 10, 30).toISOString()],
      ['order', 'received_at', { ascending: true }],
      ['order', 'id'],
      ['range', 0, PAGE_SIZE - 1],
    ])
    expect(HISTORY_SELECT).not.toContain('!inner')
  })

  it('pages past 1,000 messages, and throws a refused read', async () => {
    const row = { id: 'a', received_at: '2026-12-01T00:00:00Z', rssi: null, snr: null, lorawan_parsed_messages: [] }
    const { db, queries } = fakeDb(n => ({ data: n === 0 ? Array.from({ length: PAGE_SIZE }, () => row) : [row], error: null }))
    expect((await fetchCameraHistory(db, 'd1', 30)).messages).toHaveLength(PAGE_SIZE + 1)
    expect(queries).toHaveLength(2)
    const refused = fakeDb(() => ({ data: null, error: { message: 'permission denied' } }))
    await expect(fetchCameraHistory(refused.db, 'd1', 7)).rejects.toThrow('permission denied')
  })
})

describe('gapLimitMs', () => {
  it('is one and a half check-in periods, a day with none recorded, and none with LoRaWAN off', () => {
    expect(gapLimitMs(240)).toBe(6 * H)
    expect(gapLimitMs(null)).toBe(24 * H)
    expect(gapLimitMs(0)).toBeNull()
  })
})

describe('findGaps', () => {
  const limit = 6 * H

  it('finds no gap when the messages come every period', () => {
    expect(findGaps([4 * H, 8 * H, 12 * H, 16 * H], 0, 20 * H, limit)).toEqual([])
  })

  it('marks a missed message between two, the silence before the first and after the last', () => {
    expect(findGaps([4 * H, 16 * H], 0, 20 * H, limit)).toEqual([{ from: 4 * H, to: 16 * H }])
    expect(findGaps([10 * H, 14 * H], 0, 16 * H, limit)).toEqual([{ from: 0, to: 10 * H }])
    expect(findGaps([2 * H], 0, 20 * H, limit)).toEqual([{ from: 2 * H, to: 20 * H }])
  })

  it('makes the whole window a gap with no message, and none with no limit', () => {
    expect(findGaps([], 0, 48 * H, limit)).toEqual([{ from: 0, to: 48 * H }])
    expect(findGaps([], 0, 48 * H, null)).toEqual([])
  })

  it('leaves out messages outside the window and two at the same time', () => {
    expect(findGaps([-5 * H, 3 * H, 3 * H, 7 * H, 30 * H], 0, 10 * H, limit)).toEqual([])
  })
})

describe('countsPerDay', () => {
  it("adds each day's analyses and detections in the viewer's days, a quiet day at 0", () => {
    const edges = dayEdges(new Date(2026, 11, 6, 15), 7)
    const counts = countsPerDay([
      msg(new Date(2026, 11, 1, 0, 0).getTime(), { analyses: 12, detections: 2 }),
      msg(new Date(2026, 11, 1, 23, 59).getTime(), { analyses: 5, detections: null }),
      msg(new Date(2026, 11, 2, 0, 0).getTime(), { analyses: null, detections: null }),
      msg(new Date(2026, 11, 6, 8, 0).getTime(), { analyses: 3, detections: 1 }),
      // Before the window: not counted.
      msg(new Date(2026, 10, 29, 12).getTime(), { analyses: 99 }),
    ], edges)
    expect(counts).toHaveLength(7)
    expect(counts.map(c => [new Date(c.day).getDate(), c.analyses, c.detections])).toEqual([
      [30, 0, 0], [1, 17, 2], [2, 0, 0], [3, 0, 0], [4, 0, 0], [5, 0, 0], [6, 3, 1],
    ])
  })
})

describe('valueRange', () => {
  it('spans the known values, at least minSpan wide, or none', () => {
    expect(valueRange([-118, null, -97])).toEqual([-118, -97])
    expect(valueRange([-100, -100], 10)).toEqual([-105, -95])
    expect(valueRange([null, null])).toBeNull()
  })
})

describe('durationText and historySummary', () => {
  it('says how long a gap lasted', () => {
    expect(durationText(45 * 60_000)).toBe('45 min')
    expect(durationText(9 * H)).toBe('9 h')
    expect(durationText(72 * H)).toBe('3 days')
  })

  it('sums the window in a line, with the gaps when the camera has a limit', () => {
    const messages = [msg(1, { analyses: 20, detections: 1 }), msg(2, { analyses: 3, detections: 1 }), msg(3)]
    expect(historySummary(messages, [{ from: 0, to: 1 }], 6 * H)).toBe('3 messages · 23 analyses · 2 detections · 1 gap over 6 h')
    expect(historySummary([msg(1, { analyses: 1, detections: 1 })], [], 6 * H)).toBe('1 message · 1 analysis · 1 detection · no gaps')
    expect(historySummary([], [], null)).toBe('0 messages · 0 analyses · 0 detections')
  })
})
