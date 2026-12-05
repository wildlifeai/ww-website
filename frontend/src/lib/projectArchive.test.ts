import { describe, expect, it, vi } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import {
  archiveActions, archiveNotice, camerasDeployed, fetchOpenDeploymentCounts, setProjectsArchived, type ArchivableProject,
} from './projectArchive'

const kiwi: ArchivableProject = { id: 'p-kiwi', name: 'Kiwi', is_archived: false }
const rats: ArchivableProject = { id: 'p-rats', name: 'Ridge rats', is_archived: false }
const old: ArchivableProject = { id: 'p-old', name: 'Old survey', is_archived: true }

/** A query builder that records its calls and resolves to each answer in turn. */
function fakeDb(...answers: { data: unknown; error: unknown }[]) {
  const calls: unknown[][] = []
  let n = 0
  const builder: Record<string, unknown> = {
    then: (resolve: (v: unknown) => unknown, reject: (e: unknown) => unknown) =>
      Promise.resolve(answers[Math.min(n++, answers.length - 1)]).then(resolve, reject),
  }
  for (const m of ['select', 'update', 'in', 'is', 'order', 'range']) {
    builder[m] = (...args: unknown[]) => { calls.push([m, ...args]); return builder }
  }
  const from = vi.fn((table: string) => { calls.push(['from', table]); return builder })
  return { db: { from } as unknown as SupabaseClient, calls }
}

describe('archiveActions', () => {
  const adminOf = (...ids: string[]) => (id: string) => ids.includes(id)

  it('offers Archive for the active projects and Unarchive for the archived ones', () => {
    expect(archiveActions([kiwi, old, rats], adminOf('p-kiwi'))).toEqual({ archive: [kiwi, rats], unarchive: [old] })
  })

  it('offers nothing unless the user is a project admin of one of them', () => {
    expect(archiveActions([kiwi, old], adminOf('p-other'))).toEqual({ archive: [], unarchive: [] })
    expect(archiveActions([], adminOf('p-kiwi'))).toEqual({ archive: [], unarchive: [] })
  })
})

describe('setProjectsArchived', () => {
  it('writes both columns in one update as the user and asks for the changed ids back', async () => {
    const { db, calls } = fakeDb({ data: [{ id: 'p-kiwi' }, { id: 'p-rats' }], error: null })
    await expect(setProjectsArchived(db, ['p-kiwi', 'p-rats'], true)).resolves.toEqual({ changed: ['p-kiwi', 'p-rats'], refused: [] })
    expect(calls).toEqual([
      ['from', 'projects'],
      ['update', { is_archived: true, is_active: false }],
      ['in', 'id', ['p-kiwi', 'p-rats']],
      ['select', 'id'],
    ])
  })

  it('unarchives by reversing both columns', async () => {
    const { db, calls } = fakeDb({ data: [{ id: 'p-old' }], error: null })
    await setProjectsArchived(db, ['p-old'], false)
    expect(calls).toContainEqual(['update', { is_archived: false, is_active: true }])
  })

  it('counts an id missing from the answer as refused, since RLS answers 0 rows with no error', async () => {
    const { db } = fakeDb({ data: [{ id: 'p-rats' }], error: null })
    await expect(setProjectsArchived(db, ['p-kiwi', 'p-rats'], true)).resolves.toEqual({ changed: ['p-rats'], refused: ['p-kiwi'] })
  })

  it('throws the database error as a message, and writes nothing for no ids', async () => {
    await expect(setProjectsArchived(fakeDb({ data: null, error: { message: 'boom' } }).db, ['p-kiwi'], true))
      .rejects.toThrow('Not archived: boom')
    const { db, calls } = fakeDb({ data: [], error: null })
    await expect(setProjectsArchived(db, [], true)).resolves.toEqual({ changed: [], refused: [] })
    expect(calls).toEqual([])
  })
})

describe('archiveNotice', () => {
  const nameOf = (id: string) => ({ 'p-kiwi': 'Kiwi', 'p-rats': 'Ridge rats', 'p-old': 'Old survey' })[id] ?? id

  it('says how many changed', () => {
    expect(archiveNotice(true, { changed: ['p-kiwi', 'p-rats', 'p-old'], refused: [] }, nameOf)).toBe('Archived 3 projects.')
    expect(archiveNotice(false, { changed: ['p-old'], refused: [] }, nameOf)).toBe('Unarchived 1 project.')
  })

  it('names what was not changed and why', () => {
    expect(archiveNotice(true, { changed: ['p-kiwi'], refused: ['p-rats'] }, nameOf))
      .toBe('Archived 1 project. 1 not archived (Ridge rats): needs a project admin.')
    expect(archiveNotice(false, { changed: [], refused: ['p-old'] }, nameOf))
      .toBe('1 not unarchived (Old survey): needs a project admin.')
  })

  it('names three and counts the rest', () => {
    expect(archiveNotice(true, { changed: [], refused: ['a', 'b', 'c', 'd', 'e'] }, id => id.toUpperCase()))
      .toBe('5 not archived (A, B, C and 2 more): needs a project admin.')
  })
})

describe('fetchOpenDeploymentCounts', () => {
  it('counts each project\'s live deployments with no end', async () => {
    const { db, calls } = fakeDb({ data: [{ project_id: 'p-kiwi' }, { project_id: 'p-kiwi' }, { project_id: 'p-rats' }], error: null })
    await expect(fetchOpenDeploymentCounts(db, ['p-kiwi', 'p-rats', 'p-old'])).resolves.toEqual({ 'p-kiwi': 2, 'p-rats': 1 })
    expect(calls).toContainEqual(['from', 'deployments'])
    expect(calls).toContainEqual(['in', 'project_id', ['p-kiwi', 'p-rats', 'p-old']])
    expect(calls).toContainEqual(['is', 'deployment_end', null])
    expect(calls).toContainEqual(['is', 'deleted_at', null])
  })

  it('reads past the 1,000-row cap and asks nothing for no projects', async () => {
    const full = Array.from({ length: 1000 }, () => ({ project_id: 'p-kiwi' }))
    const { db } = fakeDb({ data: full, error: null }, { data: [{ project_id: 'p-kiwi' }], error: null })
    await expect(fetchOpenDeploymentCounts(db, ['p-kiwi'])).resolves.toEqual({ 'p-kiwi': 1001 })
    const none = fakeDb({ data: [], error: null })
    await expect(fetchOpenDeploymentCounts(none.db, [])).resolves.toEqual({})
    expect(none.calls).toEqual([])
  })

  it('throws the database error', async () => {
    await expect(fetchOpenDeploymentCounts(fakeDb({ data: null, error: { message: 'denied' } }).db, ['p-kiwi'])).rejects.toThrow('denied')
  })
})

describe('camerasDeployed', () => {
  it('words the warning line', () => {
    expect(camerasDeployed(1)).toBe('1 camera still deployed')
    expect(camerasDeployed(2)).toBe('2 cameras still deployed')
  })
})
