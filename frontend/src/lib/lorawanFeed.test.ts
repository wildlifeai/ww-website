import { describe, expect, it } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import {
  batteryText, byNewest, cameraSignalHover, fetchFeedMessage, fetchFeedPage, gatewaysText, isFeedKind, isNew, isSettingsReply,
  mergeFeed, messageText, olderLimit, sdFreeText, signalText, toFeedRow, withLiveRow, withNewestPage, withOlderPage,
  FEED_CAP, FEED_PAGE, FEED_SELECT, type FeedRow, type FeedState, type MessageRow,
} from './lorawanFeed'
import { ID_CHUNK } from './realtimeReads'

type Call = [string, ...unknown[]]
type Answer = { data: unknown[] | null; error: { message: string; code?: string } | null }

/** A client that records each query's calls; awaiting the chain answers it. */
function fakeDb(answer: (calls: Call[], n: number) => Answer) {
  const queries: Call[][] = []
  const db = {
    from: (table: string) => {
      const calls: Call[] = [['from', table]]
      const n = queries.length
      queries.push(calls)
      const chain: Record<string, unknown> = {}
      for (const m of ['select', 'in', 'eq', 'not', 'or', 'order', 'limit']) {
        chain[m] = (...args: unknown[]) => { calls.push([m, ...args]); return chain }
      }
      chain.then = (resolve: (v: Answer) => void) => resolve(answer(calls, n))
      return chain
    },
  }
  return { db: db as unknown as SupabaseClient, queries }
}

/** A message `min` minutes after 10:00 on 26 Nov 2026, with one decoded row. */
function message(id: string, min: number, parsed: Partial<MessageRow['lorawan_parsed_messages'][number]> = {}): MessageRow {
  return {
    id, deployment_id: 'd1', received_at: at(min), rssi: null, snr: null, gateway_count: null,
    lorawan_parsed_messages: [{
      kind: 'report', nn_detections: null, nn_analyses: null, battery_mv: null, battery_level: null, sd_free_pct: null, self_test_bits: null,
      op_index: null, op_value: null, op_error: null, ...parsed,
    }],
  }
}
const at = (min: number) => new Date(Date.parse('2026-11-26T10:00:00Z') + min * 60_000).toISOString()
const row = (id: string, min: number): FeedRow => toFeedRow(message(id, min))!
/** Rows newest first: ids r<n> at minute n, for n from `newest` down to `oldest`. */
const rows = (newest: number, oldest: number) =>
  Array.from({ length: newest - oldest + 1 }, (_, i) => row(`r${newest - i}`, newest - i))
const state = (rs: FeedRow[], extra: Partial<FeedState> = {}): FeedState =>
  ({ rows: rs, hasOlder: false, openedAt: rs[0]?.receivedAt ?? null, ...extra })

describe('toFeedRow and its texts', () => {
  it('is a Check-in without a detection, and Detection +N with one', () => {
    expect(messageText(toFeedRow(message('m', 0))!)).toBe('Check-in')
    expect(messageText(toFeedRow(message('m', 0, { nn_detections: 0 }))!)).toBe('Check-in')
    expect(messageText(toFeedRow(message('m', 0, { nn_detections: 3 }))!)).toBe('Detection +3')
  })

  it('says how many photos the AI model checked, when the message counts them (#579)', () => {
    expect(messageText(toFeedRow(message('m', 0, { nn_analyses: 12 }))!)).toBe('Check-in, 12 analyses')
    expect(messageText(toFeedRow(message('m', 0, { nn_analyses: 1 }))!)).toBe('Check-in, 1 analysis')
    expect(messageText(toFeedRow(message('m', 0, { nn_analyses: 0 }))!)).toBe('Check-in, 0 analyses')
    expect(messageText(toFeedRow(message('m', 0, { nn_detections: 2, nn_analyses: 12 }))!)).toBe('Detection +2 of 12 analyses')
    // A first count, or firmware that sends no total, has no analyses.
    expect(messageText(toFeedRow(message('m', 0, { nn_detections: 2, nn_analyses: null }))!)).toBe('Detection +2')
  })

  it('leaves a settings reply as it was, whatever the counts', () => {
    expect(messageText({ kind: 'op_set', detections: null, analyses: 4, opIndex: 16, opValue: 18, opError: null }))
      .toBe('Setting 16 set to 18')
  })

  it('shows volts from battery_mv, else the percentage, else a dash', () => {
    expect(batteryText(toFeedRow(message('m', 0, { battery_mv: 5432, battery_level: 72 }))!)).toBe('5.4 V')
    expect(batteryText(toFeedRow(message('m', 0, { kind: 'legacy', battery_level: 87 }))!)).toBe('87%')
    expect(batteryText(toFeedRow(message('m', 0))!)).toBe('-')
  })

  it('shows SD free, and a dash when the camera reports it unknown', () => {
    expect(sdFreeText(toFeedRow(message('m', 0, { sd_free_pct: 41 }))!)).toBe('41%')
    expect(sdFreeText(toFeedRow(message('m', 0, { sd_free_pct: 0 }))!)).toBe('0%')
    expect(sdFreeText(toFeedRow(message('m', 0, { sd_free_pct: null }))!)).toBe('-')
  })

  it('maps the message and its decoded values', () => {
    expect(toFeedRow(message('m1', 0, {
      nn_detections: 2, nn_analyses: 9, battery_mv: 5600, battery_level: 76, sd_free_pct: 41, self_test_bits: 2,
    }))).toEqual({
      id: 'm1', deploymentId: 'd1', receivedAt: at(0), kind: 'report', detections: 2, analyses: 9, batteryMv: 5600, batteryPct: 76,
      sdFreePct: 41, selfTestBits: 2, opIndex: null, opValue: null, opError: null, rssi: null, snr: null, gatewayCount: null,
    })
  })

  it('maps the signal, and a message no gateway list came with as having none', () => {
    const heard = { ...message('m1', 0), rssi: -97, snr: 7.5, gateway_count: 2 }
    expect(toFeedRow(heard)).toMatchObject({ rssi: -97, snr: 7.5, gatewayCount: 2 })
    expect(toFeedRow(message('m1', 0))).toMatchObject({ rssi: null, snr: null, gatewayCount: null })
  })

  it('shows the signal as RSSI and SNR, either alone, or a dash', () => {
    expect(signalText({ rssi: -97, snr: 7.5 })).toBe('-97 dBm, 7.5 dB')
    expect(signalText({ rssi: -118, snr: -12.26 })).toBe('-118 dBm, -12.3 dB')
    expect(signalText({ rssi: -97, snr: null })).toBe('-97 dBm')
    expect(signalText({ rssi: null, snr: 0 })).toBe('0 dB')
    expect(signalText({ rssi: null, snr: null })).toBe('-')
  })

  it('says how many gateways heard it, and how old a camera\'s signal is when not its newest message', () => {
    expect(gatewaysText({ gatewayCount: 1 })).toBe('Heard by 1 gateway')
    expect(gatewaysText({ gatewayCount: 3 })).toBe('Heard by 3 gateways')
    expect(gatewaysText({ gatewayCount: null })).toBeUndefined()
    const now = Date.parse(at(180))
    expect(cameraSignalHover({ gatewayCount: 2, signalAt: at(0), lastSeen: at(0) }, now)).toBe('Heard by 2 gateways')
    expect(cameraSignalHover({ gatewayCount: 2, signalAt: at(0), lastSeen: at(120) }, now))
      .toBe('Heard by 2 gateways, from its message 3h ago')
    expect(cameraSignalHover({ gatewayCount: null, signalAt: null, lastSeen: at(0) }, now)).toBeUndefined()
  })

  it('shows check-ins and settings replies, and leaves any other kind out', () => {
    for (const kind of ['report', 'legacy', 'op_get', 'op_set']) expect(isFeedKind(kind)).toBe(true)
    expect(isFeedKind('something_new')).toBe(false)
    expect(toFeedRow(message('m', 0, { kind: 'something_new' }))).toBeNull()
  })

  it('words a settings reply: read, set, or not, with the reason', () => {
    const reply = (kind: string, op_index: number, op_value: number | null, op_error: number | null = null) =>
      messageText(toFeedRow(message('m', 0, { kind, op_index, op_value, op_error }))!)
    expect(reply('op_get', 16, 18)).toBe('Setting 16 read: 18')
    expect(reply('op_set', 16, 18)).toBe('Setting 16 set to 18')
    expect(reply('op_get', 32, 0)).toBe('Setting 32 read: 0')
    expect(reply('op_set', 16, null, 1)).toBe('Setting 16 not changed: rejected by the AI processor')
    expect(reply('op_set', 16, null, 2)).toBe('Setting 16 not changed: no answer from the AI processor')
    expect(reply('op_get', 16, null, 1)).toBe('Setting 16 not read: rejected by the AI processor')
    expect(reply('op_set', 16, null, 9)).toBe('Setting 16 not changed: error 9')
  })

  it('tells a settings reply from a check-in', () => {
    expect(isSettingsReply(row('m', 0))).toBe(false)
    expect(isSettingsReply(toFeedRow(message('m', 0, { kind: 'op_set', op_index: 16, op_value: 18 }))!)).toBe(true)
  })

  it('needs a deployment and a time', () => {
    expect(toFeedRow({ ...message('m', 0), deployment_id: null })).toBeNull()
    expect(toFeedRow({ ...message('m', 0), received_at: null })).toBeNull()
  })
})

describe('byNewest', () => {
  it('orders by time, then by the full timestamp within a millisecond, then by id', () => {
    const r = (id: string, receivedAt: string) => ({ ...row(id, 0), receivedAt })
    const sorted = [
      r('a', '2026-11-26T10:00:00.1234+00:00'),
      r('b', '2026-11-26T10:00:01+00:00'),
      r('c', '2026-11-26T10:00:00.1239+00:00'),
      r('d', '2026-11-26T10:00:00.1239+00:00'),
    ].sort(byNewest)
    expect(sorted.map(x => x.id)).toEqual(['b', 'd', 'c', 'a'])
  })
})

describe('mergeFeed', () => {
  it('keeps one row per message, newest first', () => {
    const updated = { ...row('r2', 2), detections: 4 }
    const merged = mergeFeed([row('r3', 3), row('r2', 2)], [row('r5', 5), updated, row('r1', 1)])
    expect(merged.rows.map(r => r.id)).toEqual(['r5', 'r3', 'r2', 'r1'])
    expect(merged.rows[2].detections).toBe(4)
    expect(merged.dropped).toBe(false)
  })

  it(`keeps the newest ${FEED_CAP}`, () => {
    const merged = mergeFeed(rows(FEED_CAP, 1), [row('new', FEED_CAP + 1)])
    expect(merged.rows).toHaveLength(FEED_CAP)
    expect(merged.rows[0].id).toBe('new')
    expect(merged.rows.at(-1)?.id).toBe('r2')
    expect(merged.dropped).toBe(true)
  })
})

describe('withNewestPage', () => {
  it('opens with the first read, which is not new', () => {
    const s = withNewestPage(undefined, { rows: rows(60, 11), full: true })
    expect(s.rows).toHaveLength(50)
    expect(s.hasOlder).toBe(true)
    expect(s.openedAt).toBe(at(60))
    expect(s.rows.some(r => isNew(s, r))).toBe(false)
  })

  it('treats every row after an empty first read as new', () => {
    const s = withNewestPage(undefined, { rows: [], full: false })
    expect(s).toEqual({ rows: [], hasOlder: false, openedAt: null })
    expect(isNew(withLiveRow(s, row('r1', 1)), row('r1', 1))).toBe(true)
  })

  it('merges a catch-up that overlaps, keeping the older rows loaded', () => {
    const before = state(rows(20, 1), { hasOlder: true })
    const s = withNewestPage(before, { rows: rows(25, 10), full: false })
    expect(s.rows.map(r => r.id)).toEqual(rows(25, 1).map(r => r.id))
    expect(s.hasOlder).toBe(true)
    expect(s.openedAt).toBe(at(20))
    expect(s.rows.filter(r => isNew(s, r)).map(r => r.id)).toEqual(['r25', 'r24', 'r23', 'r22', 'r21'])
  })

  it('starts again from a full catch-up page that leaves a gap', () => {
    const before = state(rows(20, 1))
    const s = withNewestPage(before, { rows: rows(120, 71), full: true })
    expect(s.rows.map(r => r.id)).toEqual(rows(120, 71).map(r => r.id))
    expect(s.hasOlder).toBe(true)
    expect(s.openedAt).toBe(at(20))
  })
})

describe('withLiveRow', () => {
  it('adds a live message on top, tinted, and leaves the first read untinted', () => {
    const s = withLiveRow(state(rows(3, 1)), row('live', 10))
    expect(s.rows.map(r => r.id)).toEqual(['live', 'r3', 'r2', 'r1'])
    expect(s.rows.filter(r => isNew(s, r)).map(r => r.id)).toEqual(['live'])
  })

  it('ignores a message it already holds', () => {
    const s = withLiveRow(state(rows(3, 1)), row('r3', 3))
    expect(s.rows).toHaveLength(3)
  })

  it(`drops the oldest at ${FEED_CAP} rows, so older ones can be read again`, () => {
    const s = withLiveRow(state(rows(FEED_CAP, 1)), row('live', FEED_CAP + 1))
    expect(s.rows).toHaveLength(FEED_CAP)
    expect(s.hasOlder).toBe(true)
  })
})

describe('withOlderPage and olderLimit', () => {
  it('adds the page at the end', () => {
    const s = withOlderPage(state(rows(60, 11), { hasOlder: true }), { rows: rows(10, 1), full: false })
    expect(s.rows.map(r => r.id)).toEqual(rows(60, 1).map(r => r.id))
    expect(s.hasOlder).toBe(false)
  })

  it(`asks for a page, or what is left under ${FEED_CAP}`, () => {
    expect(olderLimit(state(rows(50, 1)))).toBe(FEED_PAGE)
    expect(olderLimit(state(rows(FEED_CAP - 20, 1)))).toBe(20)
    expect(olderLimit(state(rows(FEED_CAP, 1)))).toBe(0)
  })
})

describe('fetchFeedPage', () => {
  it('reads the newest messages with decoded check-ins and detections, newest first', async () => {
    const { db, queries } = fakeDb(() => ({ data: [message('m2', 2), message('m1', 1)], error: null }))
    const page = await fetchFeedPage(db, ['d1', 'd2'])
    expect(page).toEqual({ rows: [row('m2', 2), row('m1', 1)], full: false })
    expect(queries).toEqual([[
      ['from', 'lorawan_messages'],
      ['select', FEED_SELECT],
      ['in', 'deployment_id', ['d1', 'd2']],
      ['in', 'lorawan_parsed_messages.kind', ['report', 'legacy', 'op_get', 'op_set']],
      ['not', 'received_at', 'is', null],
      ['order', 'received_at', { ascending: false }],
      ['order', 'id', { ascending: false }],
      ['limit', FEED_PAGE],
    ]])
  })

  it('reads each message with its signal and both counts', () => {
    for (const column of ['rssi', 'snr', 'gateway_count', 'nn_detections', 'nn_analyses']) expect(FEED_SELECT).toContain(column)
  })

  it('reads before a row, the same time broken by id', async () => {
    const before = row('m5', 5)
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    expect(await fetchFeedPage(db, ['d1'], { before, limit: 20 })).toEqual({ rows: [], full: false })
    const t = `"${at(5)}"`
    expect(queries[0]).toContainEqual(['or', `received_at.lt.${t},and(received_at.eq.${t},id.lt.m5)`])
    expect(queries[0]).toContainEqual(['limit', 20])
  })

  it('takes the newest of every chunk of deployments', async () => {
    const ids = Array.from({ length: ID_CHUNK + 1 }, (_, i) => `d${i}`)
    const { db, queries } = fakeDb((_, n) => ({
      data: n === 0 ? [message('a3', 3), message('a1', 1)] : [message('b2', 2)], error: null,
    }))
    const page = await fetchFeedPage(db, ids, { limit: 2 })
    expect(queries).toHaveLength(2)
    expect(page.rows.map(r => r.id)).toEqual(['a3', 'b2'])
    expect(page.full).toBe(true)
  })

  it('sends no request for no deployments', async () => {
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    expect(await fetchFeedPage(db, [])).toEqual({ rows: [], full: false })
    expect(queries).toHaveLength(0)
  })

  it('throws a refused read', async () => {
    const { db } = fakeDb(() => ({ data: null, error: { message: 'permission denied' } }))
    await expect(fetchFeedPage(db, ['d1'])).rejects.toThrow('permission denied')
  })
})

describe('fetchFeedMessage', () => {
  it('reads one message as a feed row', async () => {
    const { db, queries } = fakeDb(() => ({ data: [message('m1', 1, { nn_detections: 2 })], error: null }))
    expect(await fetchFeedMessage(db, 'm1')).toEqual({ ...row('m1', 1), detections: 2 })
    expect(queries[0]).toContainEqual(['eq', 'id', 'm1'])
    expect(queries[0]).toContainEqual(['in', 'lorawan_parsed_messages.kind', ['report', 'legacy', 'op_get', 'op_set']])
  })

  it('is null when the message does not show', async () => {
    const { db } = fakeDb(() => ({ data: [], error: null }))
    expect(await fetchFeedMessage(db, 'm1')).toBeNull()
  })
})
