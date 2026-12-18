import { describe, expect, it, vi } from 'vitest'
import {
  findAlreadyUploaded, precheckBodies, sampleIndices, uploadHash, SAMPLE_SIZE,
  type PrecheckBody, type PrecheckCandidate,
} from './alreadyUploaded'

const DEP = '00000000-0000-0000-0000-0000000000d1'

const blob = (text: string) => new Blob([new TextEncoder().encode(text)])
const candidates = (n: number, dep = DEP): PrecheckCandidate[] =>
  Array.from({ length: n }, (_, i) => ({ index: i, file: blob(`photo-${i}`), deploymentId: dep }))

describe('uploadHash', () => {
  it('is the backend dedup key: SHA-256 of the bytes then the deployment id', async () => {
    // The value backend/tests/test_upload_precheck.py pins for compute_file_hash(b"photo", DEP).
    expect(await uploadHash(blob('photo'), DEP)).toBe('ddb01511f4070b8d06a444dad7d24712e781d212c866052d5d6155ed733c6a51')
  })
})

describe('sampleIndices', () => {
  it('takes everything when the selection is small', () => {
    expect(sampleIndices(3, 20)).toEqual([0, 1, 2])
  })
  it('spreads the sample from the first photo to the last', () => {
    const s = sampleIndices(1000, 5)
    expect(s).toEqual([0, 250, 500, 749, 999])
  })
})

describe('precheckBodies', () => {
  it('groups by deployment and splits at the request size', () => {
    const items = [
      { deploymentId: 'a', hash: '1' }, { deploymentId: 'b', hash: '2' }, { deploymentId: 'a', hash: '3' },
    ]
    expect(precheckBodies(items, 2)).toEqual([
      { deployments: [{ deployment_id: 'a', file_hashes: ['1'] }, { deployment_id: 'b', file_hashes: ['2'] }] },
      { deployments: [{ deployment_id: 'a', file_hashes: ['3'] }] },
    ])
  })
})

describe('findAlreadyUploaded', () => {
  it('asks once, about the sample only, when nothing is uploaded yet', async () => {
    const post = vi.fn(async () => [] as string[])
    const found = await findAlreadyUploaded(candidates(500), post)
    expect(found.size).toBe(0)
    expect(post).toHaveBeenCalledTimes(1)
    const body = (post.mock.calls[0] as unknown as [PrecheckBody])[0]
    expect(body.deployments[0].file_hashes).toHaveLength(SAMPLE_SIZE)
  })

  it('checks every photo once the sample finds some', async () => {
    const all = candidates(100)
    const uploaded = new Set(await Promise.all(all.slice(0, 60).map((c) => uploadHash(c.file, c.deploymentId))))
    const post = vi.fn(async (b: PrecheckBody) => b.deployments.flatMap((d) => d.file_hashes.filter((h) => uploaded.has(h))))
    const found = await findAlreadyUploaded(all, post)
    expect([...found].sort((a, b) => a - b)).toEqual(Array.from({ length: 60 }, (_, i) => i))
    expect(post).toHaveBeenCalledTimes(2)
  })

  it('tells the caller what it has found after each answer, growing to the whole set', async () => {
    const all = candidates(100)
    const uploaded = new Set(await Promise.all(all.slice(0, 60).map((c) => uploadHash(c.file, c.deploymentId))))
    const post = vi.fn(async (b: PrecheckBody) => b.deployments.flatMap((d) => d.file_hashes.filter((h) => uploaded.has(h))))
    const sizes: number[] = []
    const found = await findAlreadyUploaded(all, post, () => false, (f) => sizes.push(f.size))
    expect(sizes).toHaveLength(2)
    expect(sizes[0]).toBeGreaterThan(0)
    expect(sizes[0]).toBeLessThan(60)
    expect(sizes[1]).toBe(60)
    expect(found.size).toBe(60)
  })

  it('finds nothing rather than failing when the server cannot answer', async () => {
    const post = vi.fn(async () => { throw new Error('down') })
    expect((await findAlreadyUploaded(candidates(30), post)).size).toBe(0)
  })

  it('stops when the selection changes', async () => {
    const post = vi.fn(async () => [] as string[])
    expect((await findAlreadyUploaded(candidates(30), post, () => true)).size).toBe(0)
    expect(post).not.toHaveBeenCalled()
  })
})
