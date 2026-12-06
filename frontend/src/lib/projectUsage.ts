// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The monthly cost split per project and user (#585, ww-backend#417). A system admin types the
// month's hosting bill in NZ$, one amount per line, into cost_months; admin_project_usage gives
// each project's and user's measures for the UTC month, and each split line is shared out by its
// own measure: S3 storage by the originals held at the month's end, the rest of AWS by the photos
// uploaded in the month, GPU by the GPU seconds measured. The platform line is not split.
// project_usage gives one project's rows to its admins, who see the measures without dollars.
// Estimates by usage share, not invoices.
import type { SupabaseClient } from '@supabase/supabase-js'

export type CostLine = 's3_storage' | 'aws_other' | 'gpu' | 'platform'
export type SplitLine = Exclude<CostLine, 'platform'>

export const COST_LINES: CostLine[] = ['s3_storage', 'aws_other', 'gpu', 'platform']
export const SPLIT_LINES: SplitLine[] = ['s3_storage', 'aws_other', 'gpu']

export const LINE_LABEL: Record<CostLine, string> = {
  s3_storage: 'AWS S3 storage',
  aws_other: 'AWS, everything else',
  gpu: 'GPU (REANNZ)',
  platform: 'Platform',
}

/** What each split line is shared out by. */
export const LINE_MEASURE: Record<SplitLine, string> = {
  s3_storage: 'GB held',
  aws_other: 'photos',
  gpu: 'GPU minutes',
}

/** One project and user in a month: what the usage functions return. */
export interface UsageRow {
  organisation_id: string
  organisation_name: string
  project_id: string
  project_name: string
  /** Null for photos with no uploader recorded. */
  user_id: string | null
  user_name: string | null
  photos_uploaded: number
  bytes_held: number
  gpu_seconds: number
}

/** The month's amounts in NZ$, by line; a line not typed in is absent. */
export type Costs = Partial<Record<CostLine, number>>

const BYTES_PER_GB = 1024 ** 3

export const gb = (bytes: number) => bytes / BYTES_PER_GB
export const gpuMinutes = (seconds: number) => seconds / 60

/** The UTC month of `now` as the month input's value, `YYYY-MM`. */
export function currentMonth(now = new Date()): string {
  return now.toISOString().slice(0, 7)
}

/** The first day of a `YYYY-MM` month, as the functions and cost_months take it. */
export const monthStart = (month: string) => `${month}-01`

/** The database has not got the function or table yet (production before ww-backend's promotion). */
export function isUnavailable(error: { code?: string } | null | undefined): boolean {
  return ['PGRST202', 'PGRST205', '42883', '42P01'].includes(error?.code ?? '')
}

function usageRows(data: unknown): UsageRow[] {
  return ((data ?? []) as Record<string, unknown>[]).map(r => ({
    organisation_id: String(r.organisation_id),
    organisation_name: String(r.organisation_name ?? ''),
    project_id: String(r.project_id),
    project_name: String(r.project_name ?? ''),
    user_id: r.user_id == null ? null : String(r.user_id),
    user_name: r.user_name == null || r.user_name === '' ? null : String(r.user_name),
    photos_uploaded: Number(r.photos_uploaded ?? 0),
    bytes_held: Number(r.bytes_held ?? 0),
    gpu_seconds: Number(r.gpu_seconds ?? 0),
  }))
}

type Rpc = Pick<SupabaseClient, 'rpc'>

/** Every project's rows for the month, or null when the database has no such function yet. */
export async function fetchAdminProjectUsage(db: Rpc, month: string): Promise<UsageRow[] | null> {
  const { data, error } = await db.rpc('admin_project_usage', { p_month: monthStart(month) })
  if (isUnavailable(error)) return null
  if (error) throw new Error(error.message)
  return usageRows(data)
}

/** One project's rows for the month, for its admins; null when the database has no such function yet. */
export async function fetchProjectUsage(db: Rpc, projectId: string, month: string): Promise<UsageRow[] | null> {
  const { data, error } = await db.rpc('project_usage', { p_project_id: projectId, p_month: monthStart(month) })
  if (isUnavailable(error)) return null
  if (error) throw new Error(error.message)
  return usageRows(data)
}

type From = Pick<SupabaseClient, 'from'>

/** The month's amounts, or null when the database has no cost_months table yet. */
export async function fetchCostMonths(db: From, month: string): Promise<Costs | null> {
  const { data, error } = await db.from('cost_months').select('line, amount_nzd').eq('month', monthStart(month))
  if (isUnavailable(error)) return null
  if (error) throw new Error(error.message)
  const costs: Costs = {}
  for (const r of (data ?? []) as { line: CostLine; amount_nzd: number | string }[]) costs[r.line] = Number(r.amount_nzd)
  return costs
}

/** Stores the typed amounts and removes the lines left blank. */
export async function saveCostMonths(db: From, month: string, costs: Costs): Promise<void> {
  const start = monthStart(month)
  const typed = COST_LINES.filter(l => costs[l] != null)
  const blank = COST_LINES.filter(l => costs[l] == null)
  if (typed.length) {
    const rows = typed.map(line => ({ month: start, line, amount_nzd: costs[line] }))
    const { error } = await db.from('cost_months').upsert(rows, { onConflict: 'month,line' })
    if (error) throw new Error(error.message)
  }
  if (blank.length) {
    const { error } = await db.from('cost_months').delete().eq('month', start).in('line', blank)
    if (error) throw new Error(error.message)
  }
}

/** A row's measure for each split line. */
function measure(r: Pick<UsageRow, 'bytes_held' | 'photos_uploaded' | 'gpu_seconds'>, line: SplitLine): number {
  return line === 's3_storage' ? r.bytes_held : line === 'aws_other' ? r.photos_uploaded : r.gpu_seconds
}

export interface Sums {
  photos_uploaded: number
  bytes_held: number
  gpu_seconds: number
  /** NZ$ of each split line. */
  nzd: Record<SplitLine, number>
}

export interface SplitRow extends UsageRow, Sums {}

const zero = (): Sums => ({ photos_uploaded: 0, bytes_held: 0, gpu_seconds: 0, nzd: { s3_storage: 0, aws_other: 0, gpu: 0 } })

/**
 * Each row's NZ$ of each split line, by its share of the line's measure. Shared out in cents by
 * largest remainder, so a line's rows add up to its amount exactly. A line with no amount, or
 * with nothing to share it by in the month, gives every row 0.
 */
export function splitCosts(rows: UsageRow[], costs: Costs): SplitRow[] {
  const out: SplitRow[] = rows.map(r => ({ ...r, nzd: { s3_storage: 0, aws_other: 0, gpu: 0 } }))
  for (const line of SPLIT_LINES) {
    const cents = Math.round((costs[line] ?? 0) * 100)
    const total = rows.reduce((a, r) => a + measure(r, line), 0)
    if (!cents || total <= 0) continue
    const exact = rows.map(r => (cents * measure(r, line)) / total)
    const given = exact.map(Math.floor)
    let left = cents - given.reduce((a, c) => a + c, 0)
    const order = exact.map((e, i) => [e - given[i], i] as const).sort((a, b) => b[0] - a[0] || a[1] - b[1])
    for (const [, i] of order) {
      if (left <= 0) break
      given[i] += 1
      left -= 1
    }
    given.forEach((c, i) => { out[i].nzd[line] = c / 100 })
  }
  return out
}

/** Whether a line has an amount but nothing in the month to share it by. */
export function unsplit(rows: UsageRow[], costs: Costs): SplitLine[] {
  return SPLIT_LINES.filter(l => (costs[l] ?? 0) > 0 && rows.reduce((a, r) => a + measure(r, l), 0) <= 0)
}

function add(into: Sums, r: Sums): void {
  into.photos_uploaded += r.photos_uploaded
  into.bytes_held += r.bytes_held
  into.gpu_seconds += r.gpu_seconds
  for (const l of SPLIT_LINES) into.nzd[l] += r.nzd[l]
}

export const totalNzd = (s: Sums) => SPLIT_LINES.reduce((a, l) => a + s.nzd[l], 0)

/** A share of the month's measure, 0 to 1; 0 when the month has none. */
export function share(s: Sums, all: Sums, line: SplitLine): number {
  const total = measure(all, line)
  return total > 0 ? measure(s, line) / total : 0
}

export interface ProjectGroup { project_id: string; project_name: string; sums: Sums; users: SplitRow[] }
export interface OrganisationGroup { organisation_id: string; organisation_name: string; sums: Sums; projects: ProjectGroup[] }

/** The rows by organisation and project, with subtotals, in the functions' order; and the total. */
export function groupUsage(rows: SplitRow[]): { organisations: OrganisationGroup[]; all: Sums } {
  const organisations: OrganisationGroup[] = []
  const all = zero()
  for (const r of rows) {
    let org = organisations.find(o => o.organisation_id === r.organisation_id)
    if (!org) {
      org = { organisation_id: r.organisation_id, organisation_name: r.organisation_name, sums: zero(), projects: [] }
      organisations.push(org)
    }
    let project = org.projects.find(p => p.project_id === r.project_id)
    if (!project) {
      project = { project_id: r.project_id, project_name: r.project_name, sums: zero(), users: [] }
      org.projects.push(project)
    }
    project.users.push(r)
    add(project.sums, r)
    add(org.sums, r)
    add(all, r)
  }
  return { organisations, all }
}

/** A user's name as the tables show it. */
export const userLabel = (r: Pick<UsageRow, 'user_id' | 'user_name'>) =>
  r.user_name ?? (r.user_id ? `User ${r.user_id.slice(0, 8)}` : 'No uploader recorded')

const round = (n: number, places: number) => Number(n.toFixed(places))

function csvCell(v: string | number): string {
  const s = String(v)
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

/** The month's split as CSV: a line per project and user, then the platform line, unsplit. */
export function usageCsv(month: string, rows: SplitRow[], costs: Costs): string {
  const header = [
    'month', 'organisation', 'project', 'user', 'photos_uploaded', 'gb_held', 'gpu_minutes',
    's3_storage_nzd', 'aws_other_nzd', 'gpu_nzd', 'total_nzd',
  ]
  const lines = rows.map(r => [
    month, r.organisation_name, r.project_name, userLabel(r), r.photos_uploaded, round(gb(r.bytes_held), 3),
    round(gpuMinutes(r.gpu_seconds), 1), r.nzd.s3_storage.toFixed(2), r.nzd.aws_other.toFixed(2), r.nzd.gpu.toFixed(2),
    totalNzd(r).toFixed(2),
  ])
  const platform = costs.platform ?? 0
  lines.push([month, 'Platform, not split', '', '', '', '', '', '', '', '', platform.toFixed(2)])
  return [header, ...lines].map(l => l.map(csvCell).join(',')).join('\n') + '\n'
}
