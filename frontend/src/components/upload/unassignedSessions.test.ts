import { describe, expect, it } from 'vitest'
import {
  accessNote, BREAKDOWN_SHOWN, buildSessions, canSkipRow, captureRange, defaultDeploymentName, fileIndicesWithKeys,
  fileIndicesWithStatus, foldBreakdown, liveSessions, rowKey,
  photoCountsByKey, planBulkCreate, resolutionBreakdown, selectForUpload, SESSION_GAP_MS, unresolvedFileIndices,
  uploadButtonState, withoutTestPhotos,
} from './unassignedSessions'
import type { ResolutionRow, TriageSession } from './unassignedSessions'

const T0 = Date.UTC(2026, 6, 20, 8, 0, 0) // 20 Jul 2026 08:00Z

function file(name: string, lastModified: number): File {
  return new File([], name, { type: 'image/jpeg', lastModified })
}

function fixture(entries: { path: string; ms: number }[]) {
  const files = entries.map((e, i) => file(e.path.split('/').pop() ?? `f${i}.jpg`, e.ms))
  const paths = entries.map((e) => e.path)
  return { files, paths }
}

describe('buildSessions', () => {
  it('returns nothing when nothing is unresolved', () => {
    const { files, paths } = fixture([{ path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 }])
    expect(buildSessions(files, paths, [])).toEqual([])
  })

  it('groups files of one card folder within the gap into one session', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 60_000 },
      { path: 'MEDIA/AABBCCDD/A0003.JPG', ms: T0 + 120_000 },
    ])
    const sessions = buildSessions(files, paths, [0, 1, 2])
    expect(sessions).toHaveLength(1)
    expect(sessions[0].indices).toEqual([0, 1, 2])
    expect(sessions[0].cardFolder).toBe('AABBCCDD')
    expect(sessions[0].firstMs).toBe(T0)
    expect(sessions[0].lastMs).toBe(T0 + 120_000)
  })

  it('splits a folder into two sessions across a > 6 h gap', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + SESSION_GAP_MS + 1 },
    ])
    const sessions = buildSessions(files, paths, [0, 1])
    expect(sessions).toHaveLength(2)
    expect(sessions[0].indices).toEqual([0])
    expect(sessions[1].indices).toEqual([1])
  })

  it('keeps a gap of exactly the threshold in one session', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + SESSION_GAP_MS },
    ])
    expect(buildSessions(files, paths, [0, 1])).toHaveLength(1)
  })

  it('separates different card folders even at identical times', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/EEFF0011/B0001.JPG', ms: T0 },
    ])
    const sessions = buildSessions(files, paths, [0, 1])
    expect(sessions).toHaveLength(2)
    expect(new Set(sessions.map((s) => s.cardFolder))).toEqual(new Set(['AABBCCDD', 'EEFF0011']))
  })

  it('normalises folder case and accepts backslash paths', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA\\aabbccdd\\A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
    ])
    const sessions = buildSessions(files, paths, [0, 1])
    expect(sessions).toHaveLength(1)
    expect(sessions[0].cardFolder).toBe('AABBCCDD')
  })

  it('collects loose files (no MEDIA folder) with a null cardFolder', () => {
    const { files, paths } = fixture([{ path: 'IMG_0001.JPG', ms: T0 }])
    const sessions = buildSessions(files, paths, [0])
    expect(sessions).toHaveLength(1)
    expect(sessions[0].cardFolder).toBeNull()
  })

  it('sorts sessions chronologically and orders indices by time within one', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/EEFF0011/B0001.JPG', ms: T0 + 3_600_000 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 60_000 },
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
    ])
    const sessions = buildSessions(files, paths, [0, 1, 2])
    expect(sessions.map((s) => s.cardFolder)).toEqual(['AABBCCDD', 'EEFF0011'])
    expect(sessions[0].indices).toEqual([2, 1]) // time order, not input order
  })

  it('only considers the requested unresolved indices', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
    ])
    const sessions = buildSessions(files, paths, [1])
    expect(sessions).toHaveLength(1)
    expect(sessions[0].indices).toEqual([1])
  })

  describe('with EXIF deployment ids (ww-website#140)', () => {
    const DEP = 'e10f7c43-9b90-4f59-bef5-f35b8e698517'

    it('groups by the EXIF id across different card folders', () => {
      // The 2026-09-05 bench run: one frame under MEDIA/00000000/ (folder made
      // before the id was set) carried the same EXIF id as the run's own folder.
      const { files, paths } = fixture([
        { path: 'MEDIA/00000000/IMAGES.000/A9B7AEB0.JPG', ms: T0 },
        { path: 'MEDIA/E10F7C43/IMAGES.000/A9B7AF10.JPG', ms: T0 + 60_000 },
        { path: 'MEDIA/E10F7C43/IMAGES.000/A9B7B560.JPG', ms: T0 + 120_000 },
      ])
      const sessions = buildSessions(files, paths, [0, 1, 2], [DEP, DEP, DEP])
      expect(sessions).toHaveLength(1)
      expect(sessions[0].indices).toEqual([0, 1, 2])
      expect(sessions[0].exifDeploymentId).toBe(DEP)
      // The folder most of the run sits in, not the first one written to.
      expect(sessions[0].cardFolder).toBe('E10F7C43')
      expect(sessions[0].folderCount).toBe(2)
    })

    it('counts one folder for a run that never strayed', () => {
      const { files, paths } = fixture([
        { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
        { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
      ])
      const sessions = buildSessions(files, paths, [0, 1], [DEP, DEP])
      expect(sessions[0].cardFolder).toBe('AABBCCDD')
      expect(sessions[0].folderCount).toBe(1)
    })

    it('separates different EXIF ids inside one folder', () => {
      const other = '11111111-2222-4333-8444-555555555555'
      const { files, paths } = fixture([
        { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
        { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
      ])
      const sessions = buildSessions(files, paths, [0, 1], [DEP, other])
      expect(sessions).toHaveLength(2)
      expect(new Set(sessions.map((s) => s.exifDeploymentId))).toEqual(new Set([DEP, other]))
    })

    it('falls back to the folder for frames with no EXIF id', () => {
      const { files, paths } = fixture([
        { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
        { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
      ])
      const sessions = buildSessions(files, paths, [0, 1], [null, null])
      expect(sessions).toHaveLength(1)
      expect(sessions[0].exifDeploymentId).toBeNull()
      expect(sessions[0].cardFolder).toBe('AABBCCDD')
    })

    it('keeps a frame without an id apart from the run it sits beside', () => {
      const { files, paths } = fixture([
        { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
        { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + 1000 },
      ])
      const sessions = buildSessions(files, paths, [0, 1], [DEP, null])
      expect(sessions).toHaveLength(2)
    })

    it('still splits an EXIF group across a > 6 h gap', () => {
      const { files, paths } = fixture([
        { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
        { path: 'MEDIA/AABBCCDD/A0002.JPG', ms: T0 + SESSION_GAP_MS + 1 },
      ])
      expect(buildSessions(files, paths, [0, 1], [DEP, DEP])).toHaveLength(2)
    })

    it('treats a missing exifIds array as no ids', () => {
      const { files, paths } = fixture([{ path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 }])
      expect(buildSessions(files, paths, [0])[0].exifDeploymentId).toBeNull()
    })
  })
})

describe('unresolvedFileIndices', () => {
  const KNOWN = '01e03d10-b53a-4d95-b60e-3f2ec26b96ee'
  const deployments = [{ id: KNOWN }]

  it('resolves a frame by its EXIF id even when the card folder matches nothing', () => {
    // The bug behind the "Assign a deployment" panel appearing for four already
    // matched photos: the frames sat in MEDIA/00000000/ (written before the id
    // was configured) while their EXIF named a deployment that does exist.
    const { files, paths } = fixture([
      { path: 'MEDIA/00000000/A0001.JPG', ms: T0 },
      { path: 'MEDIA/00000000/A0002.JPG', ms: T0 + 1000 },
    ])
    expect(unresolvedFileIndices(files, paths, [KNOWN, KNOWN], deployments)).toEqual([])
  })

  it('resolves by folder prefix when a frame carries no EXIF id', () => {
    const { files, paths } = fixture([{ path: 'MEDIA/01E03D10/A0001.JPG', ms: T0 }])
    expect(unresolvedFileIndices(files, paths, [null], deployments)).toEqual([])
  })

  it('is case insensitive on the EXIF id', () => {
    const { files, paths } = fixture([{ path: 'MEDIA/00000000/A0001.JPG', ms: T0 }])
    expect(unresolvedFileIndices(files, paths, [KNOWN.toUpperCase()], deployments)).toEqual([])
  })

  it('returns the frames that match neither', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/01E03D10/A0001.JPG', ms: T0 },
      { path: 'MEDIA/CEB77C85/B0001.JPG', ms: T0 },
      { path: 'IMG_0001.JPG', ms: T0 },
    ])
    const other = 'ceb77c85-08bd-4868-8b3a-0f0dd4fad62b'
    expect(unresolvedFileIndices(files, paths, [KNOWN, other, null], deployments)).toEqual([1, 2])
  })

  it('treats everything as unresolved when no deployments are loaded', () => {
    const { files, paths } = fixture([{ path: 'MEDIA/01E03D10/A0001.JPG', ms: T0 }])
    expect(unresolvedFileIndices(files, paths, [KNOWN], [])).toEqual([0])
  })

  it('falls back to the folder while the EXIF read is still in flight', () => {
    // exifIds fills asynchronously, so it can be shorter than files.
    const { files, paths } = fixture([
      { path: 'MEDIA/01E03D10/A0001.JPG', ms: T0 },
      { path: 'MEDIA/CEB77C85/B0001.JPG', ms: T0 },
    ])
    expect(unresolvedFileIndices(files, paths, [], deployments)).toEqual([1])
  })
})

describe('withoutTestPhotos (ww-website#287)', () => {
  const REAL = '16bed409-6c1e-4f9b-a3a4-2d1c1e0f9a77'
  const ZERO = '00000000-0000-0000-0000-000000000000'
  const WW500 = 'Wildlife.ai'

  it('drops WW500 frames with no id or the zero id, and keeps a real id in MEDIA/00000000/', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/00000000/IMAGES.000/A0001.JPG', ms: T0 }, // test photo, no tag
      { path: 'MEDIA/16BED409/IMAGES.000/A0002.JPG', ms: T0 }, // zero id, any folder
      { path: 'MEDIA/00000000/IMAGES.000/A0003.JPG', ms: T0 }, // real tag, stale folder
      { path: 'MEDIA/00000000/IMAGES.000/A0004.BMP', ms: T0 }, // no EXIF at all
      { path: 'DCIM/IMG_0005.JPG', ms: T0 }, // another camera
    ])
    const out = withoutTestPhotos(files, paths, [
      { deploymentId: null, make: WW500, captureTime: null },
      { deploymentId: ZERO, make: WW500, captureTime: null },
      { deploymentId: REAL, make: WW500, captureTime: '2026-12-03T12:00:05' },
      { deploymentId: null, make: null, captureTime: null },
      { deploymentId: null, make: 'Canon', captureTime: null },
    ])
    expect(out.skipped).toBe(2)
    expect(out.paths).toEqual([
      'MEDIA/00000000/IMAGES.000/A0003.JPG',
      'MEDIA/00000000/IMAGES.000/A0004.BMP',
      'DCIM/IMG_0005.JPG',
    ])
    expect(out.files.map((f) => f.name)).toEqual(['A0003.JPG', 'A0004.BMP', 'IMG_0005.JPG'])
    expect(out.exifIds).toEqual([REAL, null, null])
    expect(out.captureTimes).toEqual(['2026-12-03T12:00:05', null, null])
  })

  it('keeps everything when nothing is a test photo, and tolerates a short exif array', () => {
    const { files, paths } = fixture([{ path: 'MEDIA/00000000/A0001.BMP', ms: T0 }])
    expect(withoutTestPhotos(files, paths, [])).toEqual({ files, paths, exifIds: [null], captureTimes: [null], skipped: 0 })
  })
})

describe('resolutionBreakdown', () => {
  // The 2026-09-05 run-2 capture set: one deployment on the server, two not.
  const KNOWN = '01e03d10-b53a-4d95-b60e-3f2ec26b96ee'
  const MISSING = 'ceb77c85-08bd-4868-8b3a-0f0dd4fad62b'
  const STRAY = '16bed409-192e-48b7-9493-07a47540f144'
  const deployments = [
    { id: KNOWN, project_id: 'p1', location_name: null, name: 'Automated Deployment' },
    { id: 'aabbccdd-0000-4000-8000-000000000000', project_id: 'p1', location_name: 'North Ridge' },
  ]

  it('groups by claim, resolves matched ones and names the rest by prefix, largest first', () => {
    const { files, paths } = fixture([
      ...Array.from({ length: 10 }, (_, n) => ({ path: `MEDIA/01E03D10/A${n}.JPG`, ms: T0 + n })),
      ...Array.from({ length: 6 }, (_, n) => ({ path: `MEDIA/CEB77C85/B${n}.JPG`, ms: T0 + n })),
      { path: 'MEDIA/00000000/C0.JPG', ms: T0 },
      { path: 'MEDIA/00000000/C1.JPG', ms: T0 },
    ])
    const ids = [...Array(10).fill(KNOWN), ...Array(6).fill(MISSING), MISSING, STRAY]
    const rows = resolutionBreakdown(files, paths, ids, deployments, { [MISSING]: 'not_found', [STRAY]: 'not_found' })
    expect(rows.map((r) => [r.label, r.count, r.status])).toEqual([
      ['Automated Deployment', 10, 'matched'],
      ['deployment CEB77C85', 7, 'not_found'],
      ['deployment 16BED409', 1, 'not_found'],
    ])
    expect(rows[0].deploymentId).toBe(KNOWN)
    expect(rows[1].claim).toBe(MISSING)
  })

  it('matches a folder prefix when frames carry no EXIF id, and folds id-less frames into the run', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.BMP', ms: T0 + 1 },
    ])
    const rows = resolutionBreakdown(files, paths, ['aabbccdd-0000-4000-8000-000000000000', null], deployments, {})
    expect(rows).toHaveLength(1)
    expect(rows[0]).toMatchObject({ label: 'North Ridge', count: 2, status: 'matched' })
  })

  it('reports no_access from the validate verdict and unknown when nothing is claimed', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/EEFF0011/A0001.JPG', ms: T0 },
      { path: 'IMG_0001.JPG', ms: T0 },
    ])
    const rows = resolutionBreakdown(files, paths, [null, null], deployments, { EEFF0011: 'no_access' })
    expect(rows.map((r) => [r.label, r.status])).toEqual([
      ['deployment EEFF0011', 'no_access'],
      ['no deployment info', 'unknown'],
    ])
  })
})

describe('read-only claims', () => {
  // A deployment in a project the user only views: /validate calls it valid, the
  // writable list does not hold it, so the page records it as read_only.
  const VIEWER = '77aa0000-0000-4000-8000-000000000001'
  const OWN = 'aabbccdd-0000-4000-8000-000000000000'
  const deployments = [{ id: OWN, project_id: 'p1', location_name: 'North Ridge' }]

  it('names a read-only claim in the breakdown and finds its frames, BMP frames included', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/77AA0000/A0001.JPG', ms: T0 },
      { path: 'MEDIA/77AA0000/A0002.BMP', ms: T0 + 1 },
      { path: 'MEDIA/AABBCCDD/B0001.JPG', ms: T0 },
      { path: 'IMG_0001.JPG', ms: T0 },
    ])
    const ids = [VIEWER, null, OWN, null]
    const rows = resolutionBreakdown(files, paths, ids, deployments, { [VIEWER]: 'read_only' })
    expect(rows.map((r) => [r.label, r.count, r.status])).toEqual([
      ['deployment 77AA0000', 2, 'read_only'],
      ['no deployment info', 1, 'unknown'],
      ['North Ridge', 1, 'matched'],
    ])
    expect(fileIndicesWithStatus(files, paths, ids, rows, ['read_only', 'no_access'])).toEqual([0, 1])
    expect(fileIndicesWithStatus(files, paths, ids, rows, ['no_access'])).toEqual([])
    expect(fileIndicesWithStatus(files, paths, ids, rows, ['matched'])).toEqual([2])
  })
})

describe('photos skipped for access (#621)', () => {
  const OTHER = '51cc8fba-0000-4000-8000-000000000002'
  const OWN = 'aabbccdd-0000-4000-8000-000000000000'
  const deployments = [{ id: OWN, project_id: 'p1', location_name: 'North Ridge' }]
  const { files, paths } = fixture([
    { path: 'MEDIA/51CC8FBA/A0001.JPG', ms: T0 },
    { path: 'MEDIA/51CC8FBA/A0002.BMP', ms: T0 + 1 },
    { path: 'MEDIA/AABBCCDD/B0001.JPG', ms: T0 },
    { path: 'IMG_0001.JPG', ms: T0 },
  ])
  const ids = [OTHER, null, OWN, null]

  it.each(['no_access', 'read_only'] as const)('leaves the %s frames out and names the signed-in account', (verdict) => {
    const rows = resolutionBreakdown(files, paths, ids, deployments, { [OTHER]: verdict })
    expect(fileIndicesWithStatus(files, paths, ids, rows, ['read_only', 'no_access'])).toEqual([0, 1])
    expect(accessNote(rows, 'helper@example.org')).toBe(
      'Signed in as helper@example.org. Switch account, or ask a project admin to make you a member.',
    )
  })

  it('says nothing when no photo is skipped for access', () => {
    const rows = resolutionBreakdown(files, paths, ids, deployments, { [OTHER]: 'not_found' })
    expect(rows.map((r) => r.status)).toEqual(['not_found', 'unknown', 'matched'])
    expect(accessNote(rows, 'helper@example.org')).toBeNull()
    expect(accessNote([], 'helper@example.org')).toBeNull()
  })

  it('keeps the next step when the account has no email', () => {
    const rows = resolutionBreakdown(files, paths, ids, deployments, { [OTHER]: 'no_access' })
    expect(accessNote(rows, undefined)).toBe('Switch account, or ask a project admin to make you a member.')
  })

  it('counts photos per claim key for the server log, an id and its card folder as one', () => {
    expect(photoCountsByKey(files, paths, ids)).toEqual({ '51CC8FBA': 2, AABBCCDD: 1 })
  })
})

function session(over: Partial<TriageSession>): TriageSession {
  return {
    key: 'k', indices: [0], firstMs: T0, lastMs: T0, cardFolder: null, folderCount: 0,
    exifDeploymentId: null, deploymentId: null, skipped: false, ...over,
  }
}

describe('defaultDeploymentName', () => {
  it('prefers the camera id, then the card folder, then the date', () => {
    expect(defaultDeploymentName(session({ exifDeploymentId: 'eab2aa23-1111-4000-8000-000000000000', cardFolder: 'EAB2AA23' })))
      .toBe('Camera deployment eab2aa23')
    expect(defaultDeploymentName(session({ cardFolder: 'EAB2AA23' }))).toBe('Card EAB2AA23')
    expect(defaultDeploymentName(session({}))).toMatch(/^Photos from /)
  })
})

describe('planBulkCreate', () => {
  it('makes one deployment per undecided session and one per camera id', () => {
    const ID = 'eab2aa23-1111-4000-8000-000000000000'
    const plans = planBulkCreate([
      session({ key: 'a', exifDeploymentId: ID }),
      session({ key: 'b', cardFolder: 'CAFEF00D' }),
      session({ key: 'c', exifDeploymentId: ID }),
      session({ key: 'd', deploymentId: 'already' }),
      session({ key: 'e', skipped: true }),
      session({ key: 'f' }),
    ])
    expect(plans.map((p) => [p.exifDeploymentId, p.sessionKeys])).toEqual([
      [ID, ['a', 'c']],
      [null, ['b']],
      [null, ['f']],
    ])
    expect(plans[1].name).toBe('Card CAFEF00D')
  })

  it('plans nothing when every session is decided', () => {
    expect(planBulkCreate([session({ deploymentId: 'd' }), session({ skipped: true })])).toEqual([])
  })
})

describe('selectForUpload', () => {
  it('drops the excluded files and re-indexes the assignments to the kept list', () => {
    const out = selectForUpload(['f0', 'f1', 'f2', 'f3', 'f4'], ['p0', 'p1', 'p2', 'p3', 'p4'], [1, 3], [
      { deploymentId: 'd1', indices: [2, 3] },
      { deploymentId: 'd2', indices: [1] },
      { deploymentId: 'd3', indices: [4] },
    ])
    expect(out.files).toEqual(['f0', 'f2', 'f4'])
    expect(out.paths).toEqual(['p0', 'p2', 'p4'])
    expect(out.indices).toEqual([0, 2, 4])
    expect(out.assignments).toEqual([
      { deploymentId: 'd1', indices: [1] },
      { deploymentId: 'd3', indices: [2] },
    ])
  })

  it('keeps everything when nothing is excluded', () => {
    const out = selectForUpload(['a', 'b'], ['pa', 'pb'], [])
    expect(out).toEqual({ files: ['a', 'b'], paths: ['pa', 'pb'], indices: [0, 1], assignments: [] })
  })

  it('sends in the grid order: newest capture time first, undated last, ties as selected (#620)', () => {
    const times = ['2026-12-01T08:00:00', null, '2026-12-03T12:00:00', '2026-12-01T08:00:00', '2026-12-02T09:30:00']
    const out = selectForUpload(['f0', 'f1', 'f2', 'f3', 'f4'], ['p0', 'p1', 'p2', 'p3', 'p4'], [], [
      { deploymentId: 'd1', indices: [0, 2] },
      { deploymentId: 'd2', indices: [1] },
    ], times)
    expect(out.files).toEqual(['f2', 'f4', 'f0', 'f3', 'f1'])
    expect(out.paths).toEqual(['p2', 'p4', 'p0', 'p3', 'p1'])
    expect(out.indices).toEqual([2, 4, 0, 3, 1])
    expect(out.assignments).toEqual([
      { deploymentId: 'd1', indices: [2, 0] },
      { deploymentId: 'd2', indices: [4] },
    ])
  })
})

describe('foldBreakdown', () => {
  const row = (label: string, status: ResolutionRow['status']): ResolutionRow =>
    ({ claim: label, deploymentId: null, label, count: 1, status })

  it('leaves a short breakdown alone', () => {
    const rows = Array.from({ length: BREAKDOWN_SHOWN }, (_, i) => row(`m${i}`, 'matched'))
    expect(foldBreakdown(rows)).toBe(rows)
  })

  it('keeps every line that needs attention and fills the rest with matched lines, in order', () => {
    const rows = [
      ...Array.from({ length: 10 }, (_, i) => row(`m${i}`, 'matched')),
      row('x', 'not_found'),
      row('y', 'read_only'),
    ]
    const shown = foldBreakdown(rows).map((r) => r.label)
    expect(shown).toHaveLength(BREAKDOWN_SHOWN)
    expect(shown).toEqual(['m0', 'm1', 'm2', 'm3', 'm4', 'm5', 'x', 'y'])
  })
})

describe('uploadButtonState', () => {
  const live = { reading: false, listSettled: true, sending: false, sendable: 3 }

  it('is live with the count once nothing blocks it', () => {
    expect(uploadButtonState(live)).toEqual({ disabled: false, label: 'Upload 3 images' })
    expect(uploadButtonState({ ...live, sendable: 1 }).label).toBe('Upload 1 image')
  })

  it('waits for the already-uploaded check, after a previous send and before nothing to send', () => {
    expect(uploadButtonState({ ...live, checking: true })).toEqual({ disabled: true, label: 'Checking for photos already uploaded…' })
    expect(uploadButtonState({ ...live, sending: true, checking: true }).label).toBe('Previous upload still sending…')
    expect(uploadButtonState({ ...live, sendable: 0, checking: true }).label).toBe('Checking for photos already uploaded…')
    expect(uploadButtonState({ ...live, checking: false }).disabled).toBe(false)
  })

  it('waits for the deployment list before anything can be decided', () => {
    expect(uploadButtonState({ ...live, listSettled: false })).toEqual({ disabled: true, label: 'Loading deployments…' })
  })

  it('names the blockers in order: reading, then the list, then a previous send, then nothing to send', () => {
    expect(uploadButtonState({ ...live, reading: true, listSettled: false, sending: true }).label).toBe('Reading photos…')
    expect(uploadButtonState({ ...live, listSettled: false, sending: true }).label).toBe('Loading deployments…')
    expect(uploadButtonState({ ...live, sending: true, sendable: 0 }).label).toBe('Previous upload still sending…')
    expect(uploadButtonState({ ...live, sendable: 0 })).toEqual({ disabled: true, label: 'Nothing to upload' })
  })
})

describe('liveSessions', () => {
  const session = (key: string, indices: number[], extra: Partial<TriageSession> = {}): TriageSession => ({
    key, indices, firstMs: T0, lastMs: T0, cardFolder: null, folderCount: 0, exifDeploymentId: null,
    deploymentId: null, skipped: false, ...extra,
  })

  it('keeps every session while every photo is still unresolved', () => {
    const sessions = [session('a', [0, 1]), session('b', [2])]
    expect(liveSessions(sessions, [0, 1, 2])).toEqual({ sessions, resolvedElsewhere: 0 })
  })

  it('drops a session whose photos the list now resolves, and counts them', () => {
    const a = session('a', [0, 1])
    const b = session('b', [2])
    const out = liveSessions([a, b], [2])
    expect(out.sessions).toEqual([b])
    expect(out.resolvedElsewhere).toBe(2)
  })

  it('narrows a session to the photos still unresolved', () => {
    const out = liveSessions([session('a', [0, 1, 2])], [1])
    expect(out.sessions.map((s) => s.indices)).toEqual([[1]])
    expect(out.resolvedElsewhere).toBe(2)
  })

  it('keeps a decision on the photos that remain', () => {
    const decided = session('a', [0, 1], { deploymentId: 'dep-1' })
    const out = liveSessions([decided], [1])
    expect(out.sessions).toEqual([{ ...decided, indices: [1] }])
  })

  it('returns the same session object when nothing changed', () => {
    const a = session('a', [0])
    expect(liveSessions([a], [0]).sessions[0]).toBe(a)
  })
})

describe('leaving breakdown lines out by hand', () => {
  const A = 'aabbccdd-0000-4000-8000-000000000001'
  const deployments = [{ id: A, project_id: 'p1', location_name: null, name: 'Automated Deployment' }]

  it('picks the frames of the chosen lines, the line with no claim included', () => {
    const { files, paths } = fixture([
      { path: 'MEDIA/AABBCCDD/A0001.JPG', ms: T0 },
      { path: 'MEDIA/AABBCCDD/A0002.BMP', ms: T0 + 1 },
      { path: 'MEDIA/142A984F/B0001.JPG', ms: T0 },
      { path: 'IMG_0001.JPG', ms: T0 },
    ])
    const ids = [A, null, '142a984f-0000-4000-8000-000000000009', null]
    const rows = resolutionBreakdown(files, paths, ids, deployments, { '142a984f-0000-4000-8000-000000000009': 'not_found' })
    const keyOf = (label: string) => rowKey(rows.find((r) => r.label.includes(label))!)
    expect(fileIndicesWithKeys(files, paths, ids, new Set([keyOf('Automated')]))).toEqual([0, 1])
    expect(fileIndicesWithKeys(files, paths, ids, new Set([keyOf('142A984F')]))).toEqual([2])
    expect(fileIndicesWithKeys(files, paths, ids, new Set([keyOf('no deployment info')]))).toEqual([3])
    expect(fileIndicesWithKeys(files, paths, ids, new Set())).toEqual([])
  })

  it('lets the user skip matched and undecided lines, not the ones left out for access', () => {
    const row = (status: ResolutionRow['status']): ResolutionRow => ({ claim: 'AABBCCDD', deploymentId: null, label: 'x', count: 1, status })
    expect(canSkipRow(row('matched'))).toBe(true)
    expect(canSkipRow(row('not_found'))).toBe(true)
    expect(canSkipRow(row('unknown'))).toBe(true)
    expect(canSkipRow(row('read_only'))).toBe(false)
    expect(canSkipRow(row('no_access'))).toBe(false)
  })
})

describe('captureRange', () => {
  const times = ['2026-12-07T08:15:02', null, '2026-12-09T17:40:59', '2026-12-08T00:00:00']

  it('gives the first and last capture time of the frames, in the camera clock', () => {
    expect(captureRange([0, 1, 2, 3], times)).toBe('2026-12-07 08:15 to 2026-12-09 17:40')
  })

  it('gives one time when the frames share the minute, and null when none has one', () => {
    expect(captureRange([0], times)).toBe('2026-12-07 08:15')
    expect(captureRange([1], times)).toBeNull()
  })
})
