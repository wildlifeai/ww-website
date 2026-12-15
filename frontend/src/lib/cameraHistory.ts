/**
 * The picked camera's history on the Realtime page (/field, #580): its LoRaWAN messages over the
 * last 7 or 30 days, drawn by components/data/CameraHistory.tsx as when each one arrived (a gap
 * longer than its check-in period stands out), the signal of each, and what its AI model counted
 * each day.
 *
 * - One read of the deployment's messages since the window's first midnight, oldest first, paged
 *   past PostgREST's cap; at a 4-hour check-in, 30 days is about 180. Any message counts for the
 *   gaps, an empty frame too, so the decoded values are embedded without `!inner`.
 * - The read policies are those of `lorawan_messages` and `lorawan_parsed_messages`, the
 *   deployment's project (project_viewer and up) and ww_admin, so every role that sees the camera
 *   sees its history.
 * - Days are the viewer's, as on the rest of the page. The window is today and the days before it.
 */
import type { SupabaseClient } from '@supabase/supabase-js'
import { FRESH_HOURS } from './cameraState'
import { readAllPages } from './readAllPages'

export const HISTORY_DAYS = [7, 30] as const
export type HistoryDays = (typeof HISTORY_DAYS)[number]

export interface HistoryMessage {
  /** The `lorawan_messages` id. */
  id: string
  /** When it arrived, ms since the epoch. */
  at: number
  /** The best gateway's RSSI (dBm) and SNR (dB); null when no gateway list came with it. */
  rssi: number | null
  snr: number | null
  /** What the AI model counted since the previous message (ww-backend#415); null for none. */
  detections: number | null
  analyses: number | null
}

interface HistoryRow {
  id: string
  received_at: string
  rssi: number | null
  snr: number | null
  lorawan_parsed_messages: { nn_detections: number | null; nn_analyses: number | null }[]
}

export const HISTORY_SELECT = 'id, received_at, rssi, snr, lorawan_parsed_messages(nn_detections, nn_analyses)'

const DAY_MS = 24 * 3_600_000

/** Local midnight `days - 1` days before `now`'s day: the window holds today and the days before it. */
export function windowStart(now: Date, days: number): Date {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate() - (days - 1))
}

/** The local midnights from the window's start to the end of today: `days + 1` of them. */
export function dayEdges(now: Date, days: number): number[] {
  const start = windowStart(now, days)
  return Array.from({ length: days + 1 }, (_, i) =>
    new Date(start.getFullYear(), start.getMonth(), start.getDate() + i).getTime())
}

function toHistoryMessage(m: HistoryRow): HistoryMessage {
  const p = m.lorawan_parsed_messages[0]
  return {
    id: m.id, at: Date.parse(m.received_at), rssi: m.rssi, snr: m.snr,
    detections: p?.nn_detections ?? null, analyses: p?.nn_analyses ?? null,
  }
}

export interface CameraHistoryData {
  /** Oldest first. */
  messages: HistoryMessage[]
  /** When they were read, ms: the graph's now, so its window does not move between renders. */
  readAt: number
}

/** The deployment's messages in the window. */
export async function fetchCameraHistory(
  db: SupabaseClient, deploymentId: string, days: HistoryDays, now = new Date(),
): Promise<CameraHistoryData> {
  const rows = await readAllPages((from, to) => db
    .from('lorawan_messages')
    .select(HISTORY_SELECT)
    .eq('deployment_id', deploymentId)
    .gte('received_at', windowStart(now, days).toISOString())
    .order('received_at', { ascending: true })
    .order('id')
    .range(from, to))
  return { messages: (rows as unknown as HistoryRow[]).map(toHistoryMessage), readAt: now.getTime() }
}

/**
 * The longest a camera goes without a message before the graph marks a gap: one and a half
 * check-in periods, so one missed message shows; a day with no period recorded, when the page
 * calls a camera Stale; none for a camera deployed with LoRaWAN off.
 */
export function gapLimitMs(pingMinutes: number | null): number | null {
  if (pingMinutes === 0) return null
  if (pingMinutes == null) return FRESH_HOURS * 3_600_000
  return 1.5 * pingMinutes * 60_000
}

export interface Gap {
  from: number
  to: number
}

/**
 * The spans longer than `limitMs` with no message, between `start` and `end`: before the first
 * message, between two, and after the last, for a camera that has gone quiet. `times` is in order.
 */
export function findGaps(times: number[], start: number, end: number, limitMs: number | null): Gap[] {
  if (limitMs == null || end <= start) return []
  const gaps: Gap[] = []
  let last = start
  for (const t of [...times.filter(t => t > start && t < end), end]) {
    if (t - last > limitMs) gaps.push({ from: last, to: t })
    last = Math.max(last, t)
  }
  return gaps
}

export interface DayCounts {
  /** The day's local midnight, ms. */
  day: number
  analyses: number
  detections: number
}

/** Analyses and detections per day of the window, oldest first, a day with none at 0. */
export function countsPerDay(messages: HistoryMessage[], edges: number[]): DayCounts[] {
  const days = edges.slice(0, -1).map(day => ({ day, analyses: 0, detections: 0 }))
  for (const m of messages) {
    const i = edges.findIndex((edge, k) => k < days.length && m.at >= edge && m.at < edges[k + 1])
    if (i < 0) continue
    days[i].analyses += Math.max(0, m.analyses ?? 0)
    days[i].detections += Math.max(0, m.detections ?? 0)
  }
  return days
}

/** The lowest and highest of the values, spread to at least `minSpan` so a flat line sits mid-row. */
export function valueRange(values: (number | null)[], minSpan = 2): [number, number] | null {
  const known = values.filter((v): v is number => v != null)
  if (known.length === 0) return null
  const lo = Math.min(...known)
  const hi = Math.max(...known)
  const pad = Math.max(0, minSpan - (hi - lo)) / 2
  return [lo - pad, hi + pad]
}

/** "45 min", "9 h", "3 days": how long a gap lasted. */
export function durationText(ms: number): string {
  const mins = Math.round(ms / 60_000)
  if (mins < 60) return `${mins} min`
  const hours = Math.round(ms / 3_600_000)
  if (hours < 48) return `${hours} h`
  return `${Math.round(ms / DAY_MS)} days`
}

/** "3 messages · 23 analyses · 2 detections · 1 gap over 6 h", the history in a line. */
export function historySummary(
  messages: HistoryMessage[], gaps: Gap[], limitMs: number | null,
): string {
  const sum = (key: 'analyses' | 'detections') => messages.reduce((n, m) => n + Math.max(0, m[key] ?? 0), 0)
  const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`
  const parts = [
    plural(messages.length, 'message', 'messages'),
    plural(sum('analyses'), 'analysis', 'analyses'),
    plural(sum('detections'), 'detection', 'detections'),
  ]
  if (limitMs != null) {
    parts.push(gaps.length === 0 ? 'no gaps' : `${plural(gaps.length, 'gap', 'gaps')} over ${durationText(limitMs)}`)
  }
  return parts.join(' · ')
}
