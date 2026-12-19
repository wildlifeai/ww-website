import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('../config/supabase', () => ({
  supabase: { auth: { getSession: async () => ({ data: { session: { access_token: 't' } } }) } },
}))

import { ApiError, apiClient } from './apiClient'
import { DROPPED_REQUEST_WAITS, isDropped, resendWhileDropped } from './droppedRequest'
import { resetUploadModeCache } from './objectStoreUpload'

const dropped = () => new ApiError('NETWORK_ERROR', 'Could not reach the server', true)

describe('resendWhileDropped', () => {
  it('sends again after each drop, telling the caller the wait and the try', async () => {
    const send = vi.fn().mockRejectedValueOnce(dropped()).mockRejectedValueOnce(new ApiError('HTTP_504', '')).mockResolvedValueOnce('ok')
    const told: [number, number][] = []
    const slept: number[] = []

    const out = await resendWhileDropped(send, (s, a) => told.push([s, a]), async (ms) => void slept.push(ms))

    expect(out).toBe('ok')
    expect(told).toEqual([[DROPPED_REQUEST_WAITS[0], 2], [DROPPED_REQUEST_WAITS[1], 3]])
    expect(slept).toEqual([DROPPED_REQUEST_WAITS[0] * 1000, DROPPED_REQUEST_WAITS[1] * 1000])
  })

  it('throws the drop after the last wait, and any other error at once', async () => {
    const always = vi.fn().mockRejectedValue(dropped())
    await expect(resendWhileDropped(always, undefined, async () => {})).rejects.toMatchObject({ code: 'NETWORK_ERROR' })
    expect(always).toHaveBeenCalledTimes(DROPPED_REQUEST_WAITS.length + 1)

    const refused = new ApiError('HTTP_403', 'no')
    const once = vi.fn().mockRejectedValue(refused)
    await expect(resendWhileDropped(once, undefined, async () => {})).rejects.toBe(refused)
    expect(once).toHaveBeenCalledTimes(1)
  })

  it('counts a fetch TypeError and gateway errors as drops, not an answer from the API', () => {
    expect(isDropped(new TypeError('Failed to fetch'))).toBe(true)
    expect(isDropped(new ApiError('HTTP_502', ''))).toBe(true)
    expect(isDropped(new ApiError('HTTP_500', ''))).toBe(false)
    expect(isDropped(new ApiError('RATE_LIMITED', ''))).toBe(false)
  })
})

describe('apiClient.upload and a dropped connection', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
    resetUploadModeCache()
  })

  const json = (status: number, body: unknown) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

  const form = () => {
    const fd = new FormData()
    fd.append('files', new File(['a'], 'A.JPG', { type: 'image/jpeg' }))
    return fd
  }

  it('sends a photo batch again after the connection drops', async () => {
    vi.useFakeTimers()
    let sends = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/api/uploads/config')) return json(200, { mode: 'local' })
      sends++
      if (sends === 1) throw new TypeError('Failed to fetch')
      return json(200, { data: { ok: true } })
    }))
    const told: number[] = []

    const sent = apiClient.upload('/api/exif/parse', form(), undefined, (s) => told.push(s))
    await vi.advanceTimersByTimeAsync(DROPPED_REQUEST_WAITS[0] * 1000)

    await expect(sent).resolves.toEqual({ data: { ok: true } })
    expect(sends).toBe(2)
    expect(told).toEqual([DROPPED_REQUEST_WAITS[0]])
  })

  it('does not send a CamtrapDP import twice', async () => {
    let sends = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/api/uploads/config')) return json(200, { mode: 'local' })
      sends++
      throw new TypeError('Failed to fetch')
    }))

    await expect(apiClient.upload('/api/camtrapdp/import', form())).rejects.toMatchObject({ code: 'NETWORK_ERROR' })
    expect(sends).toBe(1)
  })
})
