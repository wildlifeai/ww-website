import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { getLocalPreview, registerLocalPreviews } from '../lib/localPreviewStore'

// The auth listener useAuth.ts registers when it loads, and the calls the demo entry makes.
const { auth, post, setSession, signOut } = vi.hoisted(() => ({
  auth: { listener: undefined as ((event: string) => void) | undefined },
  post: vi.fn(),
  setSession: vi.fn(),
  signOut: vi.fn(),
}))

vi.mock('../lib/apiClient', () => ({ apiClient: { post } }))
vi.mock('../config/supabase', () => ({
  supabase: {
    auth: {
      setSession,
      signOut,
      onAuthStateChange: (cb: (event: string) => void) => {
        auth.listener = cb
        return { data: { subscription: { unsubscribe: () => {} } } }
      },
    },
  },
}))

import { loginAsDemo, signOutHere } from './useAuth'

describe('sign-out', () => {
  afterEach(() => { vi.restoreAllMocks() })

  it("ends this browser's session only, so other sessions of the account stay signed in", async () => {
    signOut.mockResolvedValue({ error: null })
    await signOutHere()
    expect(signOut).toHaveBeenCalledWith({ scope: 'local' })
  })

  it('revokes the upload previews (#558)', () => {
    const revoke = vi.spyOn(URL, 'revokeObjectURL')
    registerLocalPreviews([new File(['x'], 'IMG_0001.JPG', { type: 'image/jpeg' })])
    const url = getLocalPreview('IMG_0001.JPG')
    expect(url).not.toBeNull()
    expect(auth.listener).toBeTypeOf('function')

    auth.listener?.('TOKEN_REFRESHED')
    expect(getLocalPreview('IMG_0001.JPG')).toBe(url)

    auth.listener?.('SIGNED_OUT')
    expect(getLocalPreview('IMG_0001.JPG')).toBeNull()
    expect(revoke).toHaveBeenCalledWith(url)
  })
})

describe("loginAsDemo, the login page's demo entry", () => {
  beforeEach(() => { post.mockReset(); setSession.mockReset() })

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
