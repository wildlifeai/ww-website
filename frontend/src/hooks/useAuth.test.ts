import { afterEach, describe, expect, it, vi } from 'vitest'
import { getLocalPreview, registerLocalPreviews } from '../lib/localPreviewStore'
import './useAuth'

// The auth listener useAuth.ts registers when it loads.
const auth = vi.hoisted(() => ({ listener: undefined as ((event: string) => void) | undefined }))
vi.mock('../config/supabase', () => ({
  supabase: {
    auth: {
      onAuthStateChange: (cb: (event: string) => void) => {
        auth.listener = cb
        return { data: { subscription: { unsubscribe: () => {} } } }
      },
    },
  },
}))

describe('sign-out', () => {
  afterEach(() => { vi.restoreAllMocks() })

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
