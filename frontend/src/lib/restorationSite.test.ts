import { beforeEach, describe, expect, it, vi } from 'vitest'
import { resetOptionalColumns } from './optionalColumns'
import { NOT_ALLOWED } from './projectDetails'
import { fetchRestorationSite, saveRestorationSite } from './restorationSite'

const NO_COLUMN = { message: 'column projects.restoration_site does not exist', code: '42703' }

function reads(...results: { data: unknown; error: unknown }[]) {
  const maybeSingle = vi.fn()
  for (const r of results) maybeSingle.mockResolvedValueOnce(r)
  const eq = vi.fn(() => ({ maybeSingle }))
  const select = vi.fn(() => ({ eq }))
  return { client: { from: vi.fn(() => ({ select })) } as never, select, eq }
}

function writes(result: { data: unknown; error: unknown }) {
  const select = vi.fn().mockResolvedValue(result)
  const eq = vi.fn(() => ({ select }))
  const update = vi.fn(() => ({ eq }))
  return { client: { from: vi.fn(() => ({ update })) } as never, update, eq }
}

beforeEach(resetOptionalColumns)

describe('fetchRestorationSite', () => {
  it('reads the switch of the project', async () => {
    const d = reads({ data: { id: 'p1', restoration_site: true }, error: null })
    await expect(fetchRestorationSite(d.client, 'p1')).resolves.toBe(true)
    expect(d.select).toHaveBeenCalledWith('id, restoration_site')
    expect(d.eq).toHaveBeenCalledWith('id', 'p1')
  })

  it('is null where the database has no column yet, or the project is not visible', async () => {
    const d = reads({ data: null, error: NO_COLUMN }, { data: { id: 'p1' }, error: null })
    await expect(fetchRestorationSite(d.client, 'p1')).resolves.toBeNull()
    expect(d.select).toHaveBeenLastCalledWith('id')
    await expect(fetchRestorationSite(reads({ data: null, error: null }).client, 'p1')).resolves.toBeNull()
  })

  it('throws any other error', async () => {
    await expect(fetchRestorationSite(reads({ data: null, error: { message: 'boom', code: '500' } }).client, 'p1')).rejects.toThrow('boom')
  })
})

describe('saveRestorationSite', () => {
  it('writes the switch and returns what is stored', async () => {
    const d = writes({ data: [{ restoration_site: false }], error: null })
    await expect(saveRestorationSite(d.client, 'p1', false)).resolves.toBe(false)
    expect(d.update).toHaveBeenCalledWith({ restoration_site: false })
    expect(d.eq).toHaveBeenCalledWith('id', 'p1')
  })

  it('says the role is needed when the policy refuses or nothing is written', async () => {
    await expect(saveRestorationSite(writes({ data: [], error: null }).client, 'p1', true)).rejects.toThrow(NOT_ALLOWED)
    await expect(saveRestorationSite(writes({ data: null, error: { message: 'denied', code: '42501' } }).client, 'p1', true)).rejects.toThrow(NOT_ALLOWED)
    await expect(saveRestorationSite(writes({ data: null, error: { message: 'boom', code: '500' } }).client, 'p1', true)).rejects.toThrow('Not saved: boom')
  })
})
