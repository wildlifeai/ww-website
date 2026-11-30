/**
 * The Supabase calls behind LoginPage's sign-in, forgotten-password and Google buttons (#565).
 * Each takes the client, so a test can pass a fake one, and resolves with the message to show the
 * visitor, Supabase's own, or null. On success there is nothing to do here: the session arrives,
 * `useAuth` sees the user and LoginPage moves on. Sign-up is in `signUp.ts`.
 */
import type { SupabaseClient } from '@supabase/supabase-js'

export async function signInWithEmail(db: SupabaseClient, email: string, password: string): Promise<string | null> {
  const { error } = await db.auth.signInWithPassword({ email: email.trim(), password })
  return error ? error.message : null
}

/** Emails a link to `redirectTo` (/reset-password), where the visitor sets a new password. */
export async function sendPasswordReset(db: SupabaseClient, email: string, redirectTo: string): Promise<string | null> {
  const { error } = await db.auth.resetPasswordForEmail(email.trim(), { redirectTo })
  return error ? error.message : null
}

/** Google's button hands back an ID token; `nonce` is the raw value whose hash Google received. */
export async function signInWithGoogleToken(db: SupabaseClient, token: string, nonce: string): Promise<string | null> {
  const { error } = await db.auth.signInWithIdToken({ provider: 'google', token, nonce })
  return error ? error.message : null
}

/** Leaves the page for Google on success; only a refusal comes back here. */
export async function signInWithGoogleRedirect(db: SupabaseClient, redirectTo: string): Promise<string | null> {
  const { error } = await db.auth.signInWithOAuth({ provider: 'google', options: { redirectTo } })
  return error ? error.message : null
}
