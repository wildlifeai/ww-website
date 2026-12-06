/**
 * The Realtime page's message log (/field, Messages tab, "Download log"): the LoRaWAN messages of
 * the shown deployments, or of one camera, between two dates, as one CSV row each, oldest first,
 * with every value the server decoded from it and the raw frame The Things Network delivered.
 *
 * - Unlike the tab (lib/lorawanFeed.ts), it is not capped and keeps a message with no decoded
 *   values ("Empty message"): any message shows the camera was still heard, which is what tells
 *   when it went quiet.
 * - The camera's health counters (restarts, AI failures) are its running totals as sent, never
 *   differences: whether a rise is a warning is ww-backend's `camera_health_state`, not the log's.
 * - The raw frame comes from `lorawan_messages.raw_payload`, the webhook body lorawan-ingest keeps
 *   whole: its port, frame counter and payload (base64, written as hex), and the gateway that
 *   heard it best, by SNR as ww-backend#414 picks it, with how many heard it.
 * - The read policies are the tab's, so every role that sees the tab can download the log.
 */
import type { SupabaseClient } from '@supabase/supabase-js'
import { healthReasonText } from './cameraState'
import { messageText } from './lorawanFeed'
import { chunk, readAllPages } from './readAllPages'
import { ID_CHUNK } from './realtimeReads'

export interface LogParsed {
  kind: string
  nn_detections: number | null
  nn_analyses: number | null
  nn_total_count: number | null
  nn_positive_count: number | null
  battery_mv: number | null
  battery_level: number | null
  sd_free_pct: number | null
  temperature_c: number | null
  self_test_bits: number | null
  reset_count: number | null
  last_reset_reason: number | null
  hours_since_reset: number | null
  ai_failures: number | null
  op_index: number | null
  op_value: number | null
  op_error: number | null
}

/** One gateway's reception, from the webhook's `uplink_message.rx_metadata`. */
interface Reception {
  rssi?: number | null
  channel_rssi?: number | null
  snr?: number | null
}

export interface LogMessage {
  id: string
  deployment_id: string
  received_at: string
  device_eui: string | null
  /** From `raw_payload.uplink_message`, as PostgREST returns a `->>` path: text, or null. */
  f_port: string | null
  f_cnt: string | null
  frm_payload: string | null
  rx_metadata: Reception[] | null
  lorawan_parsed_messages: LogParsed[]
}

// No `!inner`: a message with no decoded row is in the log too. The raw fields are paths into the
// stored webhook body, so the rest of it never leaves the database.
export const LOG_SELECT =
  'id, deployment_id, received_at, device_eui, '
  + 'f_port:raw_payload->uplink_message->>f_port, f_cnt:raw_payload->uplink_message->>f_cnt, '
  + 'frm_payload:raw_payload->uplink_message->>frm_payload, rx_metadata:raw_payload->uplink_message->rx_metadata, '
  + 'lorawan_parsed_messages(kind, nn_detections, nn_analyses, nn_total_count, nn_positive_count, '
  + 'battery_mv, battery_level, sd_free_pct, temperature_c, self_test_bits, reset_count, last_reset_reason, '
  + 'hours_since_reset, ai_failures, op_index, op_value, op_error)'

/** Which messages the log holds: those received at or after `from` and before `to` (ISO instants;
 *  either may be left out). */
export interface LogRange {
  from?: string | null
  to?: string | null
}

/** The messages of the deployments in the range, oldest first, read a page at a time past PostgREST's cap. */
export async function fetchMessageLog(db: SupabaseClient, deploymentIds: string[], range: LogRange = {}): Promise<LogMessage[]> {
  const reads = await Promise.all(chunk(deploymentIds, ID_CHUNK).map(ids => readAllPages<LogMessage>(
    (from, to) => {
      let q = db.from('lorawan_messages')
        .select(LOG_SELECT)
        .in('deployment_id', ids)
        .not('received_at', 'is', null)
      if (range.from) q = q.gte('received_at', range.from)
      if (range.to) q = q.lt('received_at', range.to)
      return q
        .order('received_at', { ascending: true })
        .order('id', { ascending: true })
        .range(from, to)
        .overrideTypes<LogMessage[], { merge: false }>()
    },
  )))
  return reads.flat().sort(byOldest)
}

/** Local midnight of a `YYYY-MM-DD` date input as an ISO instant, or of the day after it with
 *  `after`; null for an empty or unreadable date. */
export function dayBoundary(date: string, after = false): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date)
  if (!m) return null
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + (after ? 1 : 0)).toISOString()
}

/** The payload as lowercase hex, from the base64 TTN sends; empty for none or unreadable. */
export function payloadHex(base64: string | null | undefined): string {
  if (!base64) return ''
  try {
    return Array.from(atob(base64), c => c.charCodeAt(0).toString(16).padStart(2, '0')).join('')
  } catch {
    return ''
  }
}

/** The gateway that heard the message best, by SNR (ww-backend#414's rule), and how many heard it. */
export function bestReception(rx: Reception[] | null | undefined): { rssi: number | null; snr: number | null; gateways: number } {
  const all = Array.isArray(rx) ? rx : []
  let best: Reception | null = null
  for (const g of all) {
    if (best === null || (g.snr ?? -Infinity) > (best.snr ?? -Infinity)) best = g
  }
  return { rssi: best?.rssi ?? best?.channel_rssi ?? null, snr: best?.snr ?? null, gateways: all.length }
}

function byOldest(a: LogMessage, b: LogMessage): number {
  const at = Date.parse(a.received_at) - Date.parse(b.received_at)
  if (at) return at
  if (a.received_at !== b.received_at) return a.received_at < b.received_at ? -1 : 1
  return a.id === b.id ? 0 : a.id < b.id ? -1 : 1
}

/**
 * The problems a health report names, in the Cameras tab's words: "OK" when it names none, an
 * empty string for a message that carries no health report.
 */
export function selfTestText(bits: number | null | undefined): string {
  if (bits == null) return ''
  const named: string[] = []
  for (let bit = 0; bit < 16; bit++) {
    if ((bits >> bit) & 1) named.push(healthReasonText(`self_test_bit_${bit}`))
  }
  return named.length ? named.join('; ') : 'OK'
}

/** The tab's words for the message: "Check-in, 12 analyses", "Detection +2 of 12 analyses", a settings reply, or "Empty message". */
export function logMessageText(p: LogParsed | undefined): string {
  if (!p) return 'Empty message'
  return messageText({
    kind: p.kind, detections: p.nn_detections, analyses: p.nn_analyses, opIndex: p.op_index, opValue: p.op_value,
    opError: p.op_error,
  })
}

const pad = (n: number) => String(n).padStart(2, '0')

/** "2026-12-01 13:05:09" in the viewer's zone, which a spreadsheet reads as a date. */
export function localStamp(iso: string): string {
  const d = new Date(iso)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/** `lorawan-log-2026-12-01.csv`, the viewer's date, or `lorawan-log-WILD-J3PL-2026-12-01.csv` for one camera. */
export function logFilename(now = new Date(), camera?: string | null): string {
  const name = camera ? `${camera.replace(/[^A-Za-z0-9_-]+/g, '-')}-` : ''
  return `lorawan-log-${name}${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}.csv`
}

export const LOG_HEADERS = [
  'Time', 'Time (UTC)', 'Camera', 'Message', 'Health', 'Self-test bits', 'Restarts', 'Last restart reason',
  'Hours since restart', 'AI failures', 'Battery (mV)', 'Battery (%)', 'SD free (%)', 'Temperature (C)',
  'Detections', 'Analyses', 'NN total', 'NN positive', 'Setting', 'Value', 'Setting error',
  'DevEUI', 'FPort', 'FCnt', 'Payload (hex)', 'RSSI (dBm)', 'SNR (dB)', 'Gateways',
]

type Cell = string | number | null | undefined

function csvCell(v: Cell): string {
  if (v == null) return ''
  if (typeof v === 'number') return String(v)
  // A leading = + - or @ would run as a formula in a spreadsheet.
  const text = /^[=+\-@]/.test(v) ? `'${v}` : v
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

/** One row per message, in `LOG_HEADERS` order; `names` gives each deployment's camera name. */
export function logRow(m: LogMessage, names: ReadonlyMap<string, string>): Cell[] {
  const p = m.lorawan_parsed_messages[0]
  const reply = p?.kind === 'op_get' || p?.kind === 'op_set'
  const heard = bestReception(m.rx_metadata)
  const int = (v: string | null) => (v == null || v === '' ? null : Number(v))
  return [
    localStamp(m.received_at), new Date(m.received_at).toISOString(), names.get(m.deployment_id) ?? m.deployment_id,
    logMessageText(p), selfTestText(p?.self_test_bits), p?.self_test_bits, p?.reset_count, p?.last_reset_reason,
    p?.hours_since_reset, p?.ai_failures, p?.battery_mv, p?.battery_level, p?.sd_free_pct, p?.temperature_c,
    p?.nn_detections, p?.nn_analyses, p?.nn_total_count, p?.nn_positive_count,
    reply ? p.op_index : null, reply ? p.op_value : null, reply ? p.op_error : null,
    m.device_eui?.toUpperCase(), int(m.f_port), int(m.f_cnt), payloadHex(m.frm_payload),
    heard.rssi, heard.snr, heard.gateways,
  ]
}

export function logCsv(messages: LogMessage[], names: ReadonlyMap<string, string>): string {
  return [LOG_HEADERS, ...messages.map(m => logRow(m, names))].map(r => r.map(csvCell).join(',')).join('\n') + '\n'
}
