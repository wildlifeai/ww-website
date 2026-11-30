import { describe, expect, it, vi } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import { sendPasswordReset, signInWithEmail, signInWithGoogleRedirect, signInWithGoogleToken } from './signIn'

/** A client whose every auth call answers with `error` (null for success). */
const fakeDb = (error: { message: string } | null) => {
  const answer = () => Promise.resolve({ data: {}, error })
  const auth = {
    signInWithPassword: vi.fn(answer),
    resetPasswordForEmail: vi.fn(answer),
    signInWithIdToken: vi.fn(answer),
    signInWithOAuth: vi.fn(answer),
  }
  return { db: { auth } as unknown as SupabaseClient, auth }
}

describe('signInWithEmail', () => {
  it('signs in with the trimmed email and the password as typed', async () => {
    const { db, auth } = fakeDb(null)
    await expect(signInWithEmail(db, ' tui@ww.org ', ' pass word ')).resolves.toBeNull()
    expect(auth.signInWithPassword).toHaveBeenCalledWith({ email: 'tui@ww.org', password: ' pass word ' })
  })

  it("shows Supabase's own refusal", async () => {
    const { db } = fakeDb({ message: 'Invalid login credentials' })
    await expect(signInWithEmail(db, 'tui@ww.org', 'wrong')).resolves.toBe('Invalid login credentials')
  })
})

describe('sendPasswordReset', () => {
  it('sends the reset link to /reset-password', async () => {
    const { db, auth } = fakeDb(null)
    await expect(sendPasswordReset(db, 'tui@ww.org ', 'https://site.test/reset-password')).resolves.toBeNull()
    expect(auth.resetPasswordForEmail).toHaveBeenCalledWith('tui@ww.org', { redirectTo: 'https://site.test/reset-password' })
  })

  it("shows Supabase's own refusal", async () => {
    const { db } = fakeDb({ message: 'For security purposes, you can only request this after 60 seconds.' })
    await expect(sendPasswordReset(db, 'tui@ww.org', 'https://site.test/reset-password')).resolves.toMatch(/60 seconds/)
  })
})

describe('Google sign-in', () => {
  it("passes Google's ID token and the raw nonce", async () => {
    const { db, auth } = fakeDb(null)
    await expect(signInWithGoogleToken(db, 'id-token', 'raw-nonce')).resolves.toBeNull()
    expect(auth.signInWithIdToken).toHaveBeenCalledWith({ provider: 'google', token: 'id-token', nonce: 'raw-nonce' })
  })

  it('redirects back to the site', async () => {
    const { db, auth } = fakeDb(null)
    await expect(signInWithGoogleRedirect(db, 'https://site.test/')).resolves.toBeNull()
    expect(auth.signInWithOAuth).toHaveBeenCalledWith({ provider: 'google', options: { redirectTo: 'https://site.test/' } })
  })

  it("shows Supabase's own refusal on either path", async () => {
    const { db } = fakeDb({ message: 'Provider is not enabled' })
    await expect(signInWithGoogleToken(db, 'id-token', 'raw-nonce')).resolves.toBe('Provider is not enabled')
    await expect(signInWithGoogleRedirect(db, 'https://site.test/')).resolves.toBe('Provider is not enabled')
  })
})
