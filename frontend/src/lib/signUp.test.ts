import { describe, expect, it, vi } from 'vitest'
import type { SupabaseClient } from '@supabase/supabase-js'
import { createAccount, signUpMetadata, signUpProblem } from './signUp'

const ok = { firstName: 'Mary Ann', lastName: 'Te Rangi', email: 'mary@example.test', password: 'kiwi-kākā-1' }

describe('signUp', () => {
  it('accepts a complete form', () => {
    expect(signUpProblem(ok)).toBeNull()
  })

  it('names the first problem', () => {
    expect(signUpProblem({ ...ok, firstName: '  ' })).toBe('Enter your first name.')
    expect(signUpProblem({ ...ok, lastName: '' })).toBe('Enter your last name.')
    expect(signUpProblem({ ...ok, email: 'mary@example' })).toBe('Enter a valid email address.')
    expect(signUpProblem({ ...ok, password: 'short' })).toBe('Use a password of at least 8 characters.')
  })

  it('sends given and family names, so a two-word first name stays whole', () => {
    expect(signUpMetadata({ firstName: ' Mary Ann ', lastName: 'Te Rangi' })).toEqual({
      given_name: 'Mary Ann',
      family_name: 'Te Rangi',
      name: 'Mary Ann Te Rangi',
    })
  })
})

describe('createAccount', () => {
  const fakeDb = (answer: { data: { session: object | null }; error: { message: string } | null }) => {
    const signUp = vi.fn(() => Promise.resolve(answer))
    return { db: { auth: { signUp } } as unknown as SupabaseClient, signUp }
  }

  it('sends the trimmed email, the names and the confirmation redirect', async () => {
    const { db, signUp } = fakeDb({ data: { session: null }, error: null })
    await createAccount(db, { ...ok, email: ' mary@example.test ' }, 'https://site.test/')
    expect(signUp).toHaveBeenCalledWith({
      email: 'mary@example.test',
      password: ok.password,
      options: { data: signUpMetadata(ok), emailRedirectTo: 'https://site.test/' },
    })
  })

  it('asks for confirmation when no session comes back, and not when one does', async () => {
    await expect(createAccount(fakeDb({ data: { session: null }, error: null }).db, ok, 'https://site.test/'))
      .resolves.toEqual({ error: null, confirm: true })
    await expect(createAccount(fakeDb({ data: { session: {} }, error: null }).db, ok, 'https://site.test/'))
      .resolves.toEqual({ error: null, confirm: false })
  })

  it("shows Supabase's own refusal", async () => {
    const { db } = fakeDb({ data: { session: null }, error: { message: 'User already registered' } })
    await expect(createAccount(db, ok, 'https://site.test/')).resolves.toEqual({ error: 'User already registered', confirm: false })
  })
})
