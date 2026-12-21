/**
 * The reads behind the Realtime page (/field): the deployments it shows, each one's newest LoRaWAN
 * check-in, and what its camera's AI model counted in the last 48 hours, the photos it checked and
 * those with a detection. The Messages tab's reads are in `lorawanFeed.ts`.
 *
 * - The page shows LoRaWAN cameras only (`isLorawanCamera`): deployed with LoRaWAN on, or heard
 *   from. A camera deployed with no ping period recorded that has never sent a message is taken
 *   not to use LoRaWAN, so it is left out (Victor, 27 Nov 2026). The header's Realtime tab opens
 *   on the same rule for the selected projects (`hasLorawanCameras`).
 *
 * - Deployments page past PostgREST's 1,000-row cap (`readAllPages`).
 * - Deployment ids go to the database in chunks of `ID_CHUNK`, so an `in.(...)` list stays well
 *   inside the URL limit however many cameras are out.
 * - Each deployment comes with its ping period (`lorawan_ping_minutes`, ww-backend#372) and the
 *   versions of the firmware it started with (`ble_firmware_id`, `himax_firmware_id`, read from
 *   `firmware`, which every signed-in user may read).
 * - Telemetry is one read of the view `deployment_latest_lorawan` per chunk: one row per
 *   deployment with the time of its newest message, the latest battery and SD free space, the
 *   temperature and health state and reasons (ww-backend #333, #358, #381), so a chatty camera
 *   cannot crowd a quiet one out (UI audit 04 #10). The view runs as the caller, so
 *   `lorawan_messages`' read policy decides which deployments come back.
 * - The view also gives the signal of the newest message that has one (`rssi`, `snr`,
 *   `gateway_count`, `signal_received_at`, ww-backend#414).
 * - A new message re-reads only its own deployment (`fetchDeploymentUpdate`).
 */
import type { SupabaseClient } from '@supabase/supabase-js'
import { chunk, readAllPages } from './readAllPages'
import { toHealthState, type HealthState } from './cameraState'

export interface FieldDeployment {
  id: string
  project_id: string
  device_id: string | null
  location_name: string | null
  latitude: number | null
  longitude: number | null
  deployment_start: string | null
  deployment_end: string | null
  /** Minutes between the camera's pings: 0 is LoRaWAN off, null not recorded. */
  lorawan_ping_minutes: number | null
  project_name: string
  device_name: string
  /**
   * The camera is on record with no LoRaWAN DevEUI, so lorawan-ingest cannot link its messages
   * (#525). False when the camera cannot be read (the demo account reads no devices).
   */
  no_dev_eui: boolean
  /** The versions of the firmware the deployment started with. */
  ble_firmware: string | null
  himax_firmware: string | null
}

export interface Telemetry {
  /** The newest message of any kind. */
  lastSeen: string | null
  batteryMv: number | null
  /** Percent of the battery byte's scale, for older firmware with no `batteryMv`. */
  batteryPct: number | null
  sdFreePct: number | null
  /** The camera's Bluetooth chip, degrees C, sent with its health report (new firmware only). */
  temperatureC: number | null
  health: HealthState | null
  /** `health_reasons` codes, worst first. */
  healthReasons: string[]
  /** The signal of the newest message that has one: the best gateway's RSSI (dBm) and SNR (dB). */
  rssi: number | null
  snr: number | null
  /** How many gateways heard that message. */
  gatewayCount: number | null
  /** That message's time, which may be older than `lastSeen`. */
  signalAt: string | null
}

/** A deployment with no message yet. */
export const NO_MESSAGE: Telemetry = {
  lastSeen: null, batteryMv: null, batteryPct: null, sdFreePct: null, temperatureC: null, health: null,
  healthReasons: [], rssi: null, snr: null, gatewayCount: null, signalAt: null,
}

/** Deployment ids per request. */
export const ID_CHUNK = 100
export const DETECTION_HOURS = 48

/** The query keys of the page's reads; a live update writes into the same entries. */
export const realtimeKeys = {
  all: ['realtime'] as const,
  deployments: (userId: string | undefined, projectIds: string[] | null) =>
    ['realtime', 'deployments', userId, projectIds] as const,
  telemetry: (ids: string[]) => ['realtime', 'telemetry', ids] as const,
  counts: (ids: string[]) => ['realtime', 'counts', ids] as const,
  feed: (ids: string[]) => ['realtime', 'feed', ids] as const,
  /** A picked camera's settings request and check-in period (lib/lorawanDownlinks.ts). */
  checkIn: (deploymentId: string) => ['realtime', 'check-in', deploymentId] as const,
  /** A picked camera's last 7 or 30 days (lib/cameraHistory.ts); without `days`, both. */
  history: (deploymentId: string, days?: number) =>
    (days == null ? ['realtime', 'history', deploymentId] : ['realtime', 'history', deploymentId, days]) as readonly unknown[],
  /** A picked camera's deployment notes, AI model and labelled photos (lib/deploymentDetails.ts). */
  details: (deploymentId: string) => ['realtime', 'details', deploymentId] as const,
  /** A picked camera's counts since it was deployed, and its newest messages (lib/deploymentDetails.ts). */
  recent: (deploymentId: string) => ['realtime', 'recent', deploymentId] as const,
}

type DeploymentRow = Omit<FieldDeployment, 'project_name' | 'device_name' | 'no_dev_eui' | 'ble_firmware' | 'himax_firmware'> & {
  projects: { name: string } | null
  devices: { name: string; device_eui: string | null } | null
  ble: { version: string } | null
  himax: { version: string } | null
}

/** Two keys from `deployments` to `firmware`, so each embed names its own. */
const FIELD_DEPLOYMENT_COLUMNS = 'id, project_id, device_id, location_name, latitude, longitude, deployment_start, '
  + 'deployment_end, lorawan_ping_minutes, projects(name), devices(name, device_eui), '
  + 'ble:firmware!deployments_ble_firmware_id_fkey(version), himax:firmware!deployments_himax_firmware_id_fkey(version)'

/** "BLE 0.30.62 · Himax 1.2.0", whichever the deployment recorded; a dash for neither. */
export function firmwareText(d: Pick<FieldDeployment, 'ble_firmware' | 'himax_firmware'>): string {
  const parts = [d.ble_firmware && `BLE ${d.ble_firmware}`, d.himax_firmware && `Himax ${d.himax_firmware}`]
  return parts.filter(Boolean).join(' · ') || '-'
}

/** "16 °C"; a dash for none. */
export function temperatureText(t: Pick<Telemetry, 'temperatureC'>): string {
  return t.temperatureC == null ? '-' : `${t.temperatureC} °C`
}

/** Midnight at the start of `now`'s day, in the viewer's zone. */
export function startOfLocalDay(now: Date): Date {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate())
}

/** No end date, or one today or later: the deployments the page shows, as a PostgREST `or`. */
function currentFilter(now: Date): string {
  return `deployment_end.is.null,deployment_end.gte.${startOfLocalDay(now).toISOString()}`
}

/** A camera the page shows: deployed with LoRaWAN on (a ping period over 0), or heard from. */
export function isLorawanCamera(
  d: Pick<FieldDeployment, 'lorawan_ping_minutes'>, t: Pick<Telemetry, 'lastSeen'> | undefined,
): boolean {
  return (d.lorawan_ping_minutes ?? 0) > 0 || t?.lastSeen != null
}

/**
 * Whether the projects have a camera the page would show: a deployment shown today with a ping
 * period over 0, or one with a message. Two reads of one row each; a read the database refuses
 * counts as none.
 */
export async function hasLorawanCameras(
  db: SupabaseClient, projectIds: string[], now = new Date(),
): Promise<boolean> {
  if (projectIds.length === 0) return false
  const current = currentFilter(now)
  const [pinging, heard] = await Promise.all([
    db.from('deployments')
      .select('id')
      .is('deleted_at', null)
      .in('project_id', projectIds)
      .gt('lorawan_ping_minutes', 0)
      .or(current)
      .limit(1),
    db.from('lorawan_messages')
      .select('id, deployments!inner(project_id, deployment_end, deleted_at)')
      .in('deployments.project_id', projectIds)
      .is('deployments.deleted_at', null)
      .or(current, { referencedTable: 'deployments' })
      .limit(1),
  ])
  const found = (r: { data: unknown[] | null; error: unknown }) => !r.error && (r.data?.length ?? 0) > 0
  return found(pinging) || found(heard)
}

/**
 * The deployments the page may show: no end date, or one that falls today (the viewer's day) or
 * later. One that ended today stays on the page as Finished; older ones do not show. The page
 * keeps the LoRaWAN cameras among them (`isLorawanCamera`) once their telemetry has answered.
 */
export async function fetchFieldDeployments(
  db: SupabaseClient, projectIds: string[], now = new Date(),
): Promise<FieldDeployment[]> {
  // No projects, no request, as the chunked reads below do.
  if (projectIds.length === 0) return []
  const current = currentFilter(now)
  const rows = await readAllPages((from, to) => db
    .from('deployments')
    .select(FIELD_DEPLOYMENT_COLUMNS)
    .is('deleted_at', null)
    .or(current)
    .in('project_id', projectIds)
    .order('deployment_start', { ascending: true })
    .order('id')
    .range(from, to))
  return (rows as unknown as DeploymentRow[]).map(({ projects, devices, ble, himax, ...d }) => ({
    ...d, project_name: projects?.name ?? '-', device_name: devices?.name ?? '-',
    no_dev_eui: devices != null && !devices.device_eui?.trim(),
    ble_firmware: ble?.version ?? null, himax_firmware: himax?.version ?? null,
  }))
}

interface LatestMessageRow {
  deployment_id: string
  received_at: string
  battery_level: number | null
  battery_mv: number | null
  sd_free_pct: number | null
  temperature_c: number | null
  health_state: string | null
  health_reasons: string[] | null
  rssi: number | null
  snr: number | null
  gateway_count: number | null
  signal_received_at: string | null
}

export const TELEMETRY_COLUMNS = 'deployment_id, received_at, battery_level, battery_mv, sd_free_pct, temperature_c, '
  + 'health_state, health_reasons, rssi, snr, gateway_count, signal_received_at'

function toTelemetry(m: LatestMessageRow): Telemetry {
  return {
    lastSeen: m.received_at, batteryMv: m.battery_mv, batteryPct: m.battery_level, sdFreePct: m.sd_free_pct,
    temperatureC: m.temperature_c, health: toHealthState(m.health_state), healthReasons: m.health_reasons ?? [],
    rssi: m.rssi, snr: m.snr, gatewayCount: m.gateway_count, signalAt: m.signal_received_at,
  }
}

/** The newest check-in of each deployment that has one. */
export async function fetchLatestTelemetry(
  db: SupabaseClient, deploymentIds: string[],
): Promise<Record<string, Telemetry>> {
  const reads = await Promise.all(chunk(deploymentIds, ID_CHUNK).map(ids => db
    .from('deployment_latest_lorawan')
    .select(TELEMETRY_COLUMNS)
    .in('deployment_id', ids)))
  const out: Record<string, Telemetry> = {}
  for (const { data, error } of reads) {
    if (error) throw new Error(error.message)
    for (const m of (data ?? []) as unknown as LatestMessageRow[]) {
      out[m.deployment_id] = toTelemetry(m)
    }
  }
  return out
}

/** What a camera's AI model counted: the photos it checked, and those it found something in. */
export interface NnCounts {
  analyses: number
  detections: number
}

interface CountMessageRow {
  deployment_id: string
  lorawan_parsed_messages: { nn_detections: number | null; nn_analyses: number | null }[]
}

/**
 * Detections and analyses per deployment: the sums of `nn_detections` and `nn_analyses` over its
 * messages. A deployment none of whose messages counted anything has no entry.
 */
export function sumCounts(rows: CountMessageRow[]): Record<string, NnCounts> {
  const out: Record<string, NnCounts> = {}
  for (const m of rows) {
    for (const p of m.lorawan_parsed_messages) {
      const detections = Math.max(0, p.nn_detections ?? 0)
      const analyses = Math.max(0, p.nn_analyses ?? 0)
      if (!detections && !analyses) continue
      const counts = out[m.deployment_id] ?? { analyses: 0, detections: 0 }
      out[m.deployment_id] = { analyses: counts.analyses + analyses, detections: counts.detections + detections }
    }
  }
  return out
}

/**
 * What each deployment's camera counted in the last `DETECTION_HOURS`, from its LoRaWAN messages,
 * both set by ww-backend's trigger: `lorawan_parsed_messages.nn_detections`, the rise in the AI
 * processor's positive count, and `nn_analyses`, the rise in its total count, the photos it
 * checked (ww-backend#415). Each is NULL for a deployment's first count. Only messages that
 * counted something are read.
 */
export async function fetchLorawanCounts(
  db: SupabaseClient, deploymentIds: string[], now = Date.now(),
): Promise<Record<string, NnCounts>> {
  return fetchLorawanCountsSince(db, deploymentIds, new Date(now - DETECTION_HOURS * 3_600_000).toISOString())
}

/** As `fetchLorawanCounts`, over the messages received at `since` or later. */
export async function fetchLorawanCountsSince(
  db: SupabaseClient, deploymentIds: string[], since: string,
): Promise<Record<string, NnCounts>> {
  const reads = await Promise.all(chunk(deploymentIds, ID_CHUNK).map(ids => readAllPages((from, to) => db
    .from('lorawan_messages')
    .select('id, deployment_id, lorawan_parsed_messages!inner(nn_detections, nn_analyses)')
    .in('deployment_id', ids)
    .gte('received_at', since)
    .or('nn_detections.gt.0,nn_analyses.gt.0', { referencedTable: 'lorawan_parsed_messages' })
    .order('id')
    .range(from, to))))
  return sumCounts(reads.flat() as unknown as CountMessageRow[])
}

export interface DeploymentUpdate {
  telemetry: Telemetry | undefined
  counts: NnCounts | undefined
}

/** One deployment's newest check-in and recent counts, read again after it sends a message. */
export async function fetchDeploymentUpdate(
  db: SupabaseClient, deploymentId: string, now = Date.now(),
): Promise<DeploymentUpdate> {
  const [telemetry, counts] = await Promise.all([
    fetchLatestTelemetry(db, [deploymentId]),
    fetchLorawanCounts(db, [deploymentId], now),
  ])
  return { telemetry: telemetry[deploymentId], counts: counts[deploymentId] }
}

/** `map` with `id` set to `value`, or without `id` when `value` is undefined. */
export function withEntry<T>(map: Record<string, T>, id: string, value: T | undefined): Record<string, T> {
  const next = { ...map }
  if (value === undefined) delete next[id]
  else next[id] = value
  return next
}

/**
 * `map` with deployment `id`'s last message at `receivedAt`, when that is newer. Any message counts,
 * an empty frame too, which has no decoded values for a re-read to find.
 */
export function withLastSeen(
  map: Record<string, Telemetry>, id: string, receivedAt: string,
): Record<string, Telemetry> {
  const at = Date.parse(receivedAt)
  const old = map[id]
  if (Number.isNaN(at) || (old?.lastSeen && Date.parse(old.lastSeen) >= at)) return map
  return { ...map, [id]: { ...(old ?? NO_MESSAGE), lastSeen: receivedAt } }
}
