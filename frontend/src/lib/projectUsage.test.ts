import { describe, expect, it, vi } from 'vitest'
import {
  currentMonth, fetchAdminProjectUsage, fetchCostMonths, fetchProjectUsage, groupUsage, saveCostMonths, share,
  splitCosts, totalNzd, unsplit, usageCsv, type UsageRow,
} from './projectUsage'

const GB = 1024 ** 3

function row(over: Partial<UsageRow>): UsageRow {
  return {
    organisation_id: 'o1', organisation_name: 'Org one', project_id: 'p1', project_name: 'Kauri',
    user_id: 'u1', user_name: 'Ana', photos_uploaded: 0, bytes_held: 0, gpu_seconds: 0, ...over,
  }
}

describe('currentMonth', () => {
  it('is the UTC month, not the local one', () => {
    expect(currentMonth(new Date('2026-11-30T12:30:00Z'))).toBe('2026-11')
    expect(currentMonth(new Date('2026-12-01T00:00:00Z'))).toBe('2026-12')
  })
})

describe('the usage reads', () => {
  const rpc = (result: { data: unknown; error: unknown }) => ({ rpc: vi.fn().mockResolvedValue(result) })

  it('ask for the first day of the month and give numbers', async () => {
    const db = rpc({ data: [{ ...row({}), photos_uploaded: '12', bytes_held: '2048', gpu_seconds: 90.5, user_name: '' }], error: null })
    const rows = await fetchAdminProjectUsage(db as never, '2026-11')
    expect(db.rpc).toHaveBeenCalledWith('admin_project_usage', { p_month: '2026-11-01' })
    expect(rows).toEqual([row({ photos_uploaded: 12, bytes_held: 2048, gpu_seconds: 90.5, user_name: null })])
    await fetchProjectUsage(db as never, 'p1', '2026-11')
    expect(db.rpc).toHaveBeenLastCalledWith('project_usage', { p_project_id: 'p1', p_month: '2026-11-01' })
  })

  it('are null on a database without the functions, and throw on anything else', async () => {
    await expect(fetchAdminProjectUsage(rpc({ data: null, error: { code: 'PGRST202', message: 'x' } }) as never, '2026-11')).resolves.toBeNull()
    await expect(fetchProjectUsage(rpc({ data: null, error: { code: '42883', message: 'x' } }) as never, 'p1', '2026-11')).resolves.toBeNull()
    const refused = rpc({ data: null, error: { code: '42501', message: 'project_usage: project admins only' } })
    await expect(fetchProjectUsage(refused as never, 'p1', '2026-11')).rejects.toThrow('project admins only')
  })
})

describe('the month amounts', () => {
  function table(result: { data?: unknown; error: unknown }) {
    const calls: { op: string; args: unknown[] }[] = []
    const chain: Record<string, unknown> = {}
    for (const op of ['select', 'eq', 'in', 'upsert', 'delete']) {
      chain[op] = (...args: unknown[]) => { calls.push({ op, args }); return chain }
    }
    chain.then = (resolve: (v: unknown) => void) => resolve(result)
    return { db: { from: vi.fn(() => chain) } as never, calls }
  }

  it('reads the lines of the month', async () => {
    const { db, calls } = table({ data: [{ line: 'gpu', amount_nzd: '120.50' }, { line: 'platform', amount_nzd: 80 }], error: null })
    await expect(fetchCostMonths(db, '2026-11')).resolves.toEqual({ gpu: 120.5, platform: 80 })
    expect(calls).toContainEqual({ op: 'eq', args: ['month', '2026-11-01'] })
    await expect(fetchCostMonths(table({ error: { code: 'PGRST205', message: 'x' } }).db, '2026-11')).resolves.toBeNull()
  })

  it('stores the typed lines and removes the blank ones', async () => {
    const { db, calls } = table({ error: null })
    await saveCostMonths(db, '2026-11', { s3_storage: 40, gpu: 0 })
    expect(calls[0]).toEqual({
      op: 'upsert',
      args: [[{ month: '2026-11-01', line: 's3_storage', amount_nzd: 40 }, { month: '2026-11-01', line: 'gpu', amount_nzd: 0 }], { onConflict: 'month,line' }],
    })
    expect(calls).toContainEqual({ op: 'in', args: ['line', ['aws_other', 'platform']] })
  })
})

describe('splitCosts', () => {
  const rows = [
    row({ user_id: 'u1', photos_uploaded: 1, bytes_held: 1 * GB, gpu_seconds: 60 }),
    row({ user_id: 'u2', photos_uploaded: 1, bytes_held: 1 * GB, gpu_seconds: 0 }),
    row({ user_id: 'u3', project_id: 'p2', project_name: 'Rimu', photos_uploaded: 1, bytes_held: 2 * GB, gpu_seconds: 0 }),
  ]

  it('shares each line by its own measure, in cents that add up to the amount', () => {
    const split = splitCosts(rows, { s3_storage: 10, aws_other: 10, gpu: 7.77, platform: 50 })
    expect(split.map(r => r.nzd.s3_storage)).toEqual([2.5, 2.5, 5])
    // 10.00 in thirds: the cent left over goes to the first of the equal remainders.
    expect(split.map(r => r.nzd.aws_other)).toEqual([3.34, 3.33, 3.33])
    expect(split.map(r => r.nzd.gpu)).toEqual([7.77, 0, 0])
    expect(split.reduce((a, r) => a + totalNzd(r), 0)).toBeCloseTo(27.77, 10)
  })

  it('leaves a line with nothing to share it by unsplit', () => {
    const none = rows.map(r => ({ ...r, gpu_seconds: 0 }))
    expect(splitCosts(none, { gpu: 30 }).map(r => r.nzd.gpu)).toEqual([0, 0, 0])
    expect(unsplit(none, { gpu: 30, s3_storage: 5 })).toEqual(['gpu'])
    expect(unsplit(none, {})).toEqual([])
  })

  it('groups by organisation and project, with subtotals and shares', () => {
    const { organisations, all } = groupUsage(splitCosts(rows, { s3_storage: 10 }))
    expect(organisations).toHaveLength(1)
    const [kauri, rimu] = organisations[0].projects
    expect(kauri.users.map(u => u.user_id)).toEqual(['u1', 'u2'])
    expect(kauri.sums.nzd.s3_storage).toBe(5)
    expect(rimu.sums.bytes_held).toBe(2 * GB)
    expect(share(kauri.sums, all, 's3_storage')).toBe(0.5)
    expect(share(kauri.sums, all, 'gpu')).toBe(1)
    expect(organisations[0].sums.photos_uploaded).toBe(3)
  })
})

describe('usageCsv', () => {
  it('has a line per project and user, then the platform line', () => {
    const split = splitCosts([row({ user_name: 'Ana, "the" ranger', photos_uploaded: 2, bytes_held: GB, gpu_seconds: 90 })], { aws_other: 4, platform: 12 })
    const lines = usageCsv('2026-11', split, { aws_other: 4, platform: 12 }).trim().split('\n')
    expect(lines[0]).toBe('month,organisation,project,user,photos_uploaded,gb_held,gpu_minutes,s3_storage_nzd,aws_other_nzd,gpu_nzd,total_nzd')
    expect(lines[1]).toBe('2026-11,Org one,Kauri,"Ana, ""the"" ranger",2,1,1.5,0.00,4.00,0.00,4.00')
    expect(lines[2]).toBe('2026-11,"Platform, not split",,,,,,,,,12.00')
  })
})
