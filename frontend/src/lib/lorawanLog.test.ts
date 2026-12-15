import { describe, expect, it } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import {
  bestReception, dayBoundary, fetchMessageLog, localStamp, logCsv, logFilename, logMessageText, logRow, payloadHex,
  selfTestText, LOG_HEADERS, LOG_SELECT, type LogMessage, type LogParsed,
} from './lorawanLog'
import { PAGE_SIZE } from './liveObservations'
import { ID_CHUNK } from './realtimeReads'

type Call = [string, ...unknown[]]
type Answer = { data: unknown[] | null; error: { message: string } | null }

/** A client that records each query's calls; awaiting the chain answers it. */
function fakeDb(answer: (calls: Call[], n: number) => Answer) {
  const queries: Call[][] = []
  const db = {
    from: (table: string) => {
      const calls: Call[] = [['from', table]]
      const n = queries.length
      queries.push(calls)
      const chain: Record<string, unknown> = {}
      for (const m of ['select', 'in', 'not', 'gte', 'lt', 'order', 'range', 'overrideTypes']) {
        chain[m] = (...args: unknown[]) => { calls.push([m, ...args]); return chain }
      }
      chain.then = (resolve: (v: Answer) => void) => resolve(answer(calls, n))
      return chain
    },
  }
  return { db: db as unknown as SupabaseClient, queries }
}

const at = (min: number) => new Date(Date.parse('2026-11-26T10:00:00Z') + min * 60_000).toISOString()

const parsed = (values: Partial<LogParsed> = {}): LogParsed => ({
  kind: 'report', nn_detections: null, nn_analyses: null, nn_total_count: null, nn_positive_count: null, battery_mv: null,
  battery_level: null, sd_free_pct: null, temperature_c: null, self_test_bits: null, reset_count: null,
  last_reset_reason: null, hours_since_reset: null, ai_failures: null, op_index: null, op_value: null,
  op_error: null, ...values,
})

function message(id: string, min: number, p: LogParsed | null = parsed(), deployment = 'd1', raw: Partial<LogMessage> = {}): LogMessage {
  return {
    id, deployment_id: deployment, received_at: at(min), device_eui: null, f_port: null, f_cnt: null,
    frm_payload: null, rx_metadata: null, lorawan_parsed_messages: p ? [p] : [], ...raw,
  }
}

const names = new Map([['d1', 'WILD-SIFK']])

describe('selfTestText', () => {
  it('names each problem in the Cameras tab words', () => {
    expect(selfTestText(2)).toBe('AI processor not responding')
    expect(selfTestText((1 << 1) | (1 << 9))).toBe('AI processor not responding; HM0360 camera failed')
  })

  it('is OK for a report that found nothing, and blank for a message with no report', () => {
    expect(selfTestText(0)).toBe('OK')
    expect(selfTestText(null)).toBe('')
    expect(selfTestText(undefined)).toBe('')
  })

  it('names an unnamed bit by its number', () => {
    expect(selfTestText(1 << 7)).toBe('Self-test bit 7')
  })
})

describe('logMessageText', () => {
  it("uses the tab's words, and names a message with no decoded values", () => {
    expect(logMessageText(parsed())).toBe('Check-in')
    expect(logMessageText(parsed({ nn_detections: 2 }))).toBe('Detection +2')
    expect(logMessageText(parsed({ nn_detections: 2, nn_analyses: 12 }))).toBe('Detection +2 of 12 analyses')
    expect(logMessageText(parsed({ nn_analyses: 12 }))).toBe('Check-in, 12 analyses')
    expect(logMessageText(parsed({ kind: 'op_set', op_index: 32, op_value: 240 }))).toBe('Setting 32 set to 240')
    expect(logMessageText(undefined)).toBe('Empty message')
  })
})

describe('localStamp and logFilename', () => {
  it("writes the viewer's local time as a spreadsheet reads it", () => {
    const d = new Date(2026, 11, 1, 13, 5, 9)
    expect(localStamp(d.toISOString())).toBe('2026-12-01 13:05:09')
    expect(logFilename(d)).toBe('lorawan-log-2026-12-01.csv')
  })

  it('names one camera in the file, safely', () => {
    expect(logFilename(new Date(2026, 11, 1), 'WILD-J3PL')).toBe('lorawan-log-WILD-J3PL-2026-12-01.csv')
    expect(logFilename(new Date(2026, 11, 1), 'Kiwi cam / 2')).toBe('lorawan-log-Kiwi-cam-2-2026-12-01.csv')
  })
})

describe('dayBoundary', () => {
  it("is the local midnight of the day, or of the day after, as an instant", () => {
    expect(dayBoundary('2026-12-01')).toBe(new Date(2026, 11, 1).toISOString())
    expect(dayBoundary('2026-12-31', true)).toBe(new Date(2027, 0, 1).toISOString())
  })

  it('is null for no date', () => {
    expect(dayBoundary('')).toBeNull()
    expect(dayBoundary('1 Dec')).toBeNull()
  })
})

describe('payloadHex and bestReception', () => {
  it('turns the base64 payload into hex', () => {
    expect(payloadHex('AQID/w==')).toBe('010203ff')
    expect(payloadHex(null)).toBe('')
    expect(payloadHex('not base64!')).toBe('')
  })

  it('picks the gateway with the best SNR, and counts the gateways', () => {
    expect(bestReception([{ rssi: -80, snr: 2 }, { rssi: -110, snr: 9 }])).toEqual({ rssi: -110, snr: 9, gateways: 2 })
    expect(bestReception([{ channel_rssi: -101, snr: 1 }])).toEqual({ rssi: -101, snr: 1, gateways: 1 })
    expect(bestReception(null)).toEqual({ rssi: null, snr: null, gateways: 0 })
  })
})

describe('logRow and logCsv', () => {
  it('has a value for every header, the counters as sent', () => {
    const row = logRow(message('m1', 0, parsed({
      self_test_bits: 2, reset_count: 4, last_reset_reason: 6, hours_since_reset: 12, ai_failures: 3,
      battery_mv: 3120, battery_level: 35, sd_free_pct: 41, temperature_c: 18, nn_detections: 1, nn_analyses: 9,
      nn_total_count: 40, nn_positive_count: 7,
    })), names)
    expect(row).toHaveLength(LOG_HEADERS.length)
    expect(row.slice(1, -7)).toEqual([
      at(0), 'WILD-SIFK', 'Detection +1 of 9 analyses', 'AI processor not responding', 2, 4, 6, 12, 3, 3120, 35, 41, 18,
      1, 9, 40, 7, null, null, null,
    ])
  })

  it('ends with the raw frame: DevEUI, port, counter, payload in hex and the best gateway', () => {
    const row = logRow(message('m1', 0, parsed(), 'd1', {
      device_eui: '3b4afafeffda68d8', f_port: '2', f_cnt: '21', frm_payload: 'UwADE7g=',
      rx_metadata: [{ rssi: -112, snr: -4 }, { rssi: -97, snr: 7.5 }],
    }), names)
    expect(row.slice(-7)).toEqual(['3B4AFAFEFFDA68D8', 2, 21, '53000313b8', -97, 7.5, 2])
  })

  it('leaves the raw columns empty for a message with no frame (an empty message or a test row)', () => {
    const row = logRow(message('m1', 0, null), names)
    expect(row.slice(-7)).toEqual([undefined, null, null, '', null, null, 0])
  })

  it('fills the setting columns for a settings reply only', () => {
    const reply = logRow(message('m1', 0, parsed({ kind: 'op_get', op_index: 32, op_value: 0, op_error: 2 })), names)
    expect(reply.slice(-10, -7)).toEqual([32, 0, 2])
    expect(reply[3]).toBe('Setting 32 not read: no answer from the AI processor')
  })

  it('keeps a message with no decoded values, and an unknown deployment by its id', () => {
    const row = logRow(message('m1', 0, null, 'd9'), names)
    expect(row[2]).toBe('d9')
    expect(row[3]).toBe('Empty message')
    expect(row.slice(4, -1).every(v => v === '' || v == null)).toBe(true)
    expect(row.at(-1)).toBe(0) // no gateway heard it
  })

  it('writes CSV with a header line, quoting what needs it', () => {
    const csv = logCsv([message('m1', 0, parsed({ self_test_bits: (1 << 1) | (1 << 9) }))], new Map([['d1', '=WILD, "A"']]))
    const [head, line] = csv.trimEnd().split('\n')
    expect(head).toBe(LOG_HEADERS.join(','))
    expect(line).toContain(`"'=WILD, ""A"""`)
    expect(line).toContain('AI processor not responding; HM0360 camera failed')
    expect(csv.endsWith('\n')).toBe(true)
  })
})

describe('fetchMessageLog', () => {
  it('reads every message with its decoded values, oldest first, a page at a time', async () => {
    const full = Array.from({ length: PAGE_SIZE }, (_, i) => message(`a${i}`, i))
    const { db, queries } = fakeDb((_calls, n) => ({ data: n === 0 ? full : [message('z', PAGE_SIZE)], error: null }))
    const rows = await fetchMessageLog(db, ['d1'])
    expect(rows).toHaveLength(PAGE_SIZE + 1)
    expect(rows.at(-1)!.id).toBe('z')
    expect(queries).toHaveLength(2)
    expect(queries[0]).toEqual(expect.arrayContaining([
      ['from', 'lorawan_messages'],
      ['select', LOG_SELECT],
      ['in', 'deployment_id', ['d1']],
      ['not', 'received_at', 'is', null],
      ['order', 'received_at', { ascending: true }],
      ['order', 'id', { ascending: true }],
      ['range', 0, PAGE_SIZE - 1],
    ]))
    expect(queries[1]).toContainEqual(['range', PAGE_SIZE, 2 * PAGE_SIZE - 1])
  })

  it('keeps messages with no decoded row, and reads only the raw fields it writes', () => {
    expect(LOG_SELECT).not.toContain('!inner')
    expect(LOG_SELECT).toContain('frm_payload:raw_payload->uplink_message->>frm_payload')
    expect(LOG_SELECT).not.toMatch(/(^|, )raw_payload(,|$)/)
  })

  it('reads only the days asked for', async () => {
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    await fetchMessageLog(db, ['d1'], { from: '2026-11-30T11:00:00.000Z', to: '2026-12-01T11:00:00.000Z' })
    expect(queries[0]).toEqual(expect.arrayContaining([
      ['gte', 'received_at', '2026-11-30T11:00:00.000Z'],
      ['lt', 'received_at', '2026-12-01T11:00:00.000Z'],
    ]))
    const open = fakeDb(() => ({ data: [], error: null }))
    await fetchMessageLog(open.db, ['d1'])
    expect(open.queries[0].some(([m]) => m === 'gte' || m === 'lt')).toBe(false)
  })

  it('merges the chunks of deployments in time order', async () => {
    const ids = Array.from({ length: ID_CHUNK + 1 }, (_, i) => `d${i}`)
    const { db, queries } = fakeDb((_calls, n) => ({
      data: n === 0 ? [message('late', 5), message('later', 9)] : [message('early', 1, parsed(), `d${ID_CHUNK}`)],
      error: null,
    }))
    const rows = await fetchMessageLog(db, ids)
    expect(queries).toHaveLength(2)
    expect(rows.map(r => r.id)).toEqual(['early', 'late', 'later'])
  })

  it('throws a refused read', async () => {
    const { db } = fakeDb(() => ({ data: null, error: { message: 'permission denied' } }))
    await expect(fetchMessageLog(db, ['d1'])).rejects.toThrow('permission denied')
  })

  it('sends no request for no deployments', async () => {
    const { db, queries } = fakeDb(() => ({ data: [], error: null }))
    expect(await fetchMessageLog(db, [])).toEqual([])
    expect(queries).toHaveLength(0)
  })
})
