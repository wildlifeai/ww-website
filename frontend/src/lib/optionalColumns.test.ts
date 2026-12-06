import { beforeEach, describe, expect, it, vi } from 'vitest'
import { isUndefinedColumn, resetOptionalColumns, withOptionalColumns } from './optionalColumns'

const NO_COLUMN = { message: 'column lorawan_messages.rssi does not exist', code: '42703' }

beforeEach(resetOptionalColumns)

describe('withOptionalColumns', () => {
  it('reads with the columns where the database has them, every time', async () => {
    const read = vi.fn(async (withColumns: boolean) => ({ data: withColumns, error: null }))
    expect(await withOptionalColumns('k', read)).toEqual({ data: true, error: null })
    expect(await withOptionalColumns('k', read)).toEqual({ data: true, error: null })
    expect(read.mock.calls).toEqual([[true], [true]])
  })

  it('reads again without them when a column does not exist, and goes straight there afterwards', async () => {
    const read = vi.fn(async (withColumns: boolean) => (withColumns ? { data: null, error: NO_COLUMN } : { data: 'rows', error: null }))
    expect(await withOptionalColumns('k', read)).toEqual({ data: 'rows', error: null })
    expect(await withOptionalColumns('k', read)).toEqual({ data: 'rows', error: null })
    expect(read.mock.calls).toEqual([[true], [false], [false]])
  })

  it('keeps each change apart, and passes any other error on', async () => {
    await withOptionalColumns('a', async w => (w ? { error: NO_COLUMN } : { error: null }))
    const other = vi.fn(async () => ({ error: { message: 'permission denied', code: '42501' } }))
    expect(await withOptionalColumns('b', other)).toEqual({ error: { message: 'permission denied', code: '42501' } })
    expect(other.mock.calls).toEqual([[true]])
  })
})

describe('isUndefinedColumn', () => {
  it('is Postgres code 42703 only', () => {
    expect(isUndefinedColumn(NO_COLUMN)).toBe(true)
    expect(isUndefinedColumn({ message: 'x', code: 'PGRST116' })).toBe(false)
    expect(isUndefinedColumn(null)).toBe(false)
  })
})
