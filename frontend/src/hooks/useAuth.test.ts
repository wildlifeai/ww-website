import { beforeEach, describe, expect, it, vi } from 'vitest'

const { post, setSession } = vi.hoisted(() => ({ post: vi.fn(), setSession: vi.fn() }))

vi.mock('../lib/apiClient', () => ({ apiClient: { post } }))
vi.mock('../config/supabase', () => ({ supabase: { auth: { setSession } } }))

import { loginAsDemo } from './useAuth'

beforeEach(() => { post.mockReset(); setSession.mockReset() })

describe("loginAsDemo, the login page's demo entry", () => {
  it('signs in with the session the backend minted', async () => {
    post.mockResolvedValue({ data: { access_token: 'a', refresh_token: 'r' } })
    setSession.mockResolvedValue({ data: {}, error: null })
    await loginAsDemo()
    expect(post).toHaveBeenCalledWith('/api/auth/demo-session')
    expect(setSession).toHaveBeenCalledWith({ access_token: 'a', refresh_token: 'r' })
  })

  it("throws Supabase's refusal, for the button to show", async () => {
    post.mockResolvedValue({ data: { access_token: 'a', refresh_token: 'r' } })
    setSession.mockResolvedValue({ data: {}, error: new Error('Invalid Refresh Token') })
    await expect(loginAsDemo()).rejects.toThrow('Invalid Refresh Token')
  })
})
