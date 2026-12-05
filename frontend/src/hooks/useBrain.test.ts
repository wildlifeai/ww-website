import { beforeEach, describe, expect, it, vi } from 'vitest'

const { post } = vi.hoisted(() => ({ post: vi.fn() }))
vi.mock('../lib/apiClient', () => ({ apiClient: { post } }))

import { fetchMultiClusters } from './useBrain'

describe('fetchMultiClusters (#474)', () => {
  beforeEach(() => {
    post.mockReset()
    post.mockResolvedValue({ data: { clusters: [], media_clusters: { m1: 2 }, outlier_media_ids: [], model_groups: [] } })
  })

  it("asks only about the page's photos", async () => {
    const result = await fetchMultiClusters(['d1'], ['m1', 'm2'], 0.5)

    expect(post).toHaveBeenCalledWith('/api/brain/clusters/multi', { deployment_ids: ['d1'], media_ids: ['m1', 'm2'], min_confidence: 0.5 })
    expect(result.media_clusters).toEqual({ m1: 2 })
  })
})
