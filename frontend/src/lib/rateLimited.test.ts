import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('../config/supabase', () => ({
  supabase: { auth: { getSession: async () => ({ data: { session: { access_token: 't' } } }) } },
}))

import { ApiError, apiClient } from './apiClient'
import { resetUploadModeCache } from './objectStoreUpload'
import { DEFAULT_RETRY_AFTER_SECONDS, MAX_RATE_LIMIT_WAITS, resendWhileRateLimited } from './rateLimited'

const refused = (retryAfter?: number) => new ApiError('RATE_LIMITED', 'Too many requests', true, undefined, retryAfter)

describe('resendWhileRateLimited (#647)', () => {
  it('sends again after the wait the refusal names, telling the caller first', async () => {
    const send = vi.fn().mockRejectedValueOnce(refused(42)).mockResolvedValueOnce('ok')
    const told: number[] = []
    const slept: number[] = []

    const out = await resendWhileRateLimited(send, (s) => told.push(s), async (ms) => void slept.push(ms))

    expect(out).toBe('ok')
    expect(send).toHaveBeenCalledTimes(2)
    expect(told).toEqual([42])
    expect(slept).toEqual([42_000])
  })

  it('waits a minute for a 429 that names no wait, such as a gateway', async () => {
    const send = vi.fn().mockRejectedValueOnce(new ApiError('HTTP_429', '')).mockResolvedValueOnce('ok')
    const slept: number[] = []

    await resendWhileRateLimited(send, undefined, async (ms) => void slept.push(ms))

    expect(slept).toEqual([DEFAULT_RETRY_AFTER_SECONDS * 1000])
  })

  it('throws any other error at once, and a refusal after the last wait', async () => {
    const other = new ApiError('NETWORK_ERROR', 'down', true)
    await expect(resendWhileRateLimited(vi.fn().mockRejectedValue(other), undefined, async () => {})).rejects.toBe(other)

    const always = vi.fn().mockRejectedValue(refused(1))
    await expect(resendWhileRateLimited(always, undefined, async () => {})).rejects.toMatchObject({ code: 'RATE_LIMITED' })
    expect(always).toHaveBeenCalledTimes(MAX_RATE_LIMIT_WAITS + 1)
  })
})

describe('apiClient and the API rate limit (#647)', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
    resetUploadModeCache()
  })

  const json = (status: number, body: unknown) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

  it("reads the 429's code and wait, and the message of a string error", async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(json(429, { error: { code: 'RATE_LIMITED', message: 'Too many requests', retryable: true, retry_after: 42 } }))
      .mockResolvedValueOnce(json(429, { error: 'Rate limit exceeded: 30 per 1 minute' })))

    await expect(apiClient.get('/x')).rejects.toMatchObject({ code: 'RATE_LIMITED', retryable: true, retryAfter: 42 })
    await expect(apiClient.get('/x')).rejects.toMatchObject({ code: 'HTTP_429', message: 'Rate limit exceeded: 30 per 1 minute' })
  })

  it('sends a refused upload again, the same body, after the wait', async () => {
    vi.useFakeTimers()
    const bodies: unknown[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/api/uploads/config')) return json(200, { mode: 'local' })
      bodies.push(init?.body)
      return bodies.length === 1
        ? json(429, { error: { code: 'RATE_LIMITED', message: 'Too many requests', retryable: true, retry_after: 3 } })
        : json(200, { data: { ok: true } })
    }))
    const fd = new FormData()
    fd.append('files', new File(['a'], 'A.JPG', { type: 'image/jpeg' }))
    const told: number[] = []

    const sent = apiClient.upload('/api/exif/parse', fd, (s) => told.push(s))
    await vi.advanceTimersByTimeAsync(3_000)

    await expect(sent).resolves.toEqual({ data: { ok: true } })
    expect(told).toEqual([3])
    expect(bodies).toHaveLength(2)
    expect(bodies[1]).toBe(bodies[0])
  })
})
