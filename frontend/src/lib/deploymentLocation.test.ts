import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'

const { patch } = vi.hoisted(() => ({ patch: vi.fn() }))
vi.mock('./apiClient', () => ({ apiClient: { patch } }))

import {
  accuracyIsStale, buildLocationPayload, changedLabel, coordinatesMoved, distanceMetres, farFromSaved, fetchDeploymentLocation,
  formFromLocation, formFromPhoneFix, formPoint, formWithPoint, parseOptionalNumber, phoneFix,
  saveDeploymentLocation, validateLocation, type DeploymentLocation, type LocationForm,
} from './deploymentLocation'
import { resetOptionalColumns } from './optionalColumns'

const stored: DeploymentLocation = {
  id: 'dep-1',
  project_id: 'proj-1',
  location_name: 'Ridge track',
  location_description: null,
  latitude: -41.29,
  longitude: 174.78,
  altitude: 120,
  accuracy: 8,
  timezone: 'Pacific/Auckland',
}

const form = (patch: Partial<LocationForm> = {}): LocationForm => ({ ...formFromLocation(stored), ...patch })

describe('parseOptionalNumber', () => {
  it('reads blank as null and junk as NaN', () => {
    expect(parseOptionalNumber('  ')).toBeNull()
    expect(parseOptionalNumber(' -41.5 ')).toBe(-41.5)
    expect(parseOptionalNumber('abc')).toBeNaN()
    expect(parseOptionalNumber('Infinity')).toBeNaN()
  })
})

describe('formFromLocation', () => {
  it('shows nulls as empty fields', () => {
    expect(form()).toEqual({
      name: 'Ridge track', description: '', latitude: '-41.29', longitude: '174.78', altitude: '120', accuracy: '8',
    })
  })
})

describe('validateLocation', () => {
  it('accepts the stored location', () => {
    expect(validateLocation(form())).toEqual({})
  })

  it('requires a name', () => {
    expect(validateLocation(form({ name: '   ' })).name).toBeTruthy()
  })

  it('keeps coordinates in range', () => {
    expect(validateLocation(form({ latitude: '90.1' })).latitude).toBeTruthy()
    expect(validateLocation(form({ longitude: '-180.5' })).longitude).toBeTruthy()
    expect(validateLocation(form({ latitude: '-90', longitude: '180' }))).toEqual({})
  })

  it('wants both coordinates or neither', () => {
    expect(validateLocation(form({ longitude: '' })).longitude).toMatch(/both/)
    expect(validateLocation(form({ latitude: '' })).latitude).toMatch(/both/)
    expect(validateLocation(form({ latitude: '', longitude: '' }))).toEqual({})
  })

  it('rejects text in number fields and a negative accuracy', () => {
    expect(validateLocation(form({ latitude: '41S' })).latitude).toBeTruthy()
    expect(validateLocation(form({ altitude: 'high' })).altitude).toBeTruthy()
    expect(validateLocation(form({ accuracy: '-1' })).accuracy).toBeTruthy()
    expect(validateLocation(form({ altitude: '-3' }))).toEqual({})
  })
})

describe('coordinatesMoved', () => {
  it('compares numbers, not text', () => {
    expect(coordinatesMoved(form({ latitude: '-41.290' }), stored)).toBe(false)
    expect(coordinatesMoved(form({ latitude: '-41.3' }), stored)).toBe(true)
    expect(coordinatesMoved(form({ latitude: '', longitude: '' }), stored)).toBe(true)
  })
})

describe('buildLocationPayload', () => {
  it('trims text and sends blanks as null', () => {
    expect(buildLocationPayload(form({ name: ' Ridge ', description: '  ', altitude: '' }), stored)).toEqual({
      location_name: 'Ridge', location_description: null, latitude: -41.29, longitude: 174.78, altitude: null, accuracy: 8,
    })
  })

  it('keeps the accuracy when the point stays put', () => {
    expect(buildLocationPayload(form({ name: 'Renamed' }), stored).accuracy).toBe(8)
  })

  it('clears the old accuracy when the point moves', () => {
    expect(buildLocationPayload(form({ latitude: '-41.3' }), stored).accuracy).toBeNull()
  })

  it('keeps a new accuracy given with the new point', () => {
    expect(buildLocationPayload(form({ latitude: '-41.3', accuracy: '4' }), stored).accuracy).toBe(4)
  })
})

describe('the map point', () => {
  it('writes a dragged point to six places and reads it back', () => {
    const f = formWithPoint(form(), { latitude: -41.2912345678, longitude: 174.5 })
    expect(f.latitude).toBe('-41.291235')
    expect(f.longitude).toBe('174.5')
    expect(formPoint(f)).toEqual({ latitude: -41.291235, longitude: 174.5 })
  })

  it('has no point while a field is blank, junk or out of range', () => {
    expect(formPoint(form({ latitude: '' }))).toBeNull()
    expect(formPoint(form({ longitude: 'east' }))).toBeNull()
    expect(formPoint(form({ latitude: '91' }))).toBeNull()
  })
})

describe('distanceMetres', () => {
  it('measures a great circle', () => {
    // 0.01 degree of latitude is about 1.11 km anywhere.
    expect(distanceMetres({ latitude: -41.29, longitude: 174.78 }, { latitude: -41.3, longitude: 174.78 })).toBeCloseTo(1112, -1)
    expect(distanceMetres({ latitude: 0, longitude: 0 }, { latitude: 0, longitude: 0 })).toBe(0)
  })
})

describe('farFromSaved', () => {
  it('warns beyond 500 m, not within', () => {
    // About 445 m and 556 m north of the saved point.
    expect(farFromSaved(form({ latitude: '-41.286' }), stored)).toBe(false)
    expect(farFromSaved(form({ latitude: '-41.285' }), stored)).toBe(true)
  })

  it('does not warn without a saved point or a valid new one', () => {
    expect(farFromSaved(form({ latitude: '-40' }), { ...stored, latitude: null, longitude: null })).toBe(false)
    expect(farFromSaved(form({ latitude: 'x' }), stored)).toBe(false)
  })
})

describe('phoneFix', () => {
  const fix = { latitude: -41.3, longitude: 174.7, altitude: 0, accuracy: 12, timestamp: 1733400000000 }

  it("reads the app's GPSLocation as an object or as its JSON text", () => {
    expect(phoneFix(fix)).toEqual({ latitude: -41.3, longitude: 174.7, altitude: 0, accuracy: 12 })
    expect(phoneFix(JSON.stringify(fix))).toEqual({ latitude: -41.3, longitude: 174.7, altitude: 0, accuracy: 12 })
  })

  it('reads a coords object and leaves out what is not a number', () => {
    expect(phoneFix({ coords: { latitude: -41.3, longitude: 174.7, altitude: null } }))
      .toEqual({ latitude: -41.3, longitude: 174.7, altitude: null, accuracy: null })
  })

  it('has no fix for nothing, junk, a missing coordinate or 0,0', () => {
    for (const raw of [null, undefined, '', 'not json', 42, {}, { latitude: -41.3 }, { latitude: '-41.3', longitude: '174.7' },
      { latitude: 0, longitude: 0 }, { latitude: 100, longitude: 0 }]) {
      expect(phoneFix(raw)).toBeNull()
    }
  })

  it('fills the point as recorded, altitude and accuracy, and keeps the name', () => {
    const f = formFromPhoneFix(form({ name: 'Moved' }), { latitude: -41.30000012, longitude: 174.7, altitude: null, accuracy: 12 })
    expect(f).toEqual({ ...form({ name: 'Moved' }), latitude: '-41.30000012', longitude: '174.7', altitude: '', accuracy: '12' })
  })

  it("keeps the fix's accuracy on the way back to it, though it equals the stored one", () => {
    const corrected = { ...stored, latitude: -41.2, accuracy: 12, location_data: fix }
    const back = formFromPhoneFix(formFromLocation(corrected), phoneFix(fix)!)
    expect(accuracyIsStale(back, corrected)).toBe(false)
    expect(buildLocationPayload(back, corrected).accuracy).toBe(12)
    // Moved anywhere else, the same accuracy is stale.
    expect(accuracyIsStale({ ...back, latitude: '-41.25' }, corrected)).toBe(true)
  })
})

describe('changedLabel', () => {
  it('names who changed it when known', () => {
    expect(changedLabel('2026-12-06T01:00:00Z', 'Ana Smith')).toMatch(/^Changed by Ana Smith on .*2026$/)
    expect(changedLabel('2026-12-06T01:00:00Z', null)).toMatch(/^Changed on .*2026$/)
  })

  it('says nothing without a valid time', () => {
    expect(changedLabel(null, 'Ana')).toBeNull()
    expect(changedLabel('soon', 'Ana')).toBeNull()
  })
})

describe('fetchDeploymentLocation', () => {
  function db(answers: { data: unknown; error: { code?: string; message: string } | null }[]) {
    const selects: string[] = []
    const client = {
      from: () => ({
        select: (columns: string) => {
          selects.push(columns)
          const answer = answers.shift()
          const chain = { eq: () => chain, is: () => chain, maybeSingle: () => Promise.resolve(answer) }
          return chain
        },
      }),
    }
    return { client: client as unknown as SupabaseClient, selects }
  }

  beforeEach(resetOptionalColumns)

  it('reads who changed it where the database has the columns', async () => {
    const row = { ...stored, location_changed_by: 'u-1', location_changed_at: '2026-12-06T01:00:00Z' }
    const { client, selects } = db([{ data: row, error: null }])
    expect(await fetchDeploymentLocation(client, 'dep-1')).toEqual(row)
    expect(selects).toHaveLength(1)
    expect(selects[0]).toContain('location_changed_by, location_changed_at')
  })

  it('reads without them where the database has none, and stops asking', async () => {
    const { client, selects } = db([
      { data: null, error: { code: '42703', message: 'column deployments.location_changed_by does not exist' } },
      { data: stored, error: null },
      { data: stored, error: null },
    ])
    expect(await fetchDeploymentLocation(client, 'dep-1')).toEqual(stored)
    expect(await fetchDeploymentLocation(client, 'dep-1')).toEqual(stored)
    expect(selects).toHaveLength(3)
    expect(selects[1]).not.toContain('location_changed')
    expect(selects[2]).not.toContain('location_changed')
  })

  it('throws any other error', async () => {
    const { client } = db([{ data: null, error: { code: '42501', message: 'permission denied' } }])
    await expect(fetchDeploymentLocation(client, 'dep-1')).rejects.toThrow('permission denied')
  })
})

describe('saveDeploymentLocation', () => {
  const payload = buildLocationPayload(form({ name: 'Ridge' }), stored)

  beforeEach(() => patch.mockReset())

  it('sends the payload and answers what was stored', async () => {
    const row = { id: 'dep-1', location_name: 'Ridge', location_changed_by: 'u-1', location_changed_at: '2026-12-06T01:00:00Z', applied: true }
    patch.mockResolvedValue({ success: true, data: row })
    expect(await saveDeploymentLocation('dep-1', payload)).toEqual(row)
    expect(patch).toHaveBeenCalledWith('/api/deployments/dep-1/location', payload)
  })

  it('reports a later correction that stands', async () => {
    patch.mockResolvedValue({ success: true, data: { id: 'dep-1', location_name: 'Later', applied: false } })
    expect((await saveDeploymentLocation('dep-1', payload)).applied).toBe(false)
  })

  it('counts an answer without the flag (an older API) as applied', async () => {
    patch.mockResolvedValue({ success: true, data: { id: 'dep-1' } })
    expect((await saveDeploymentLocation('dep-1', payload)).applied).toBe(true)
  })
})
