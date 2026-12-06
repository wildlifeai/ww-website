import { useEffect, useState } from 'react'
import { supabase } from '../config/supabase'
import { apiClient } from '../lib/apiClient'
import { nextAuthUser } from '../lib/authUser'
import { clearLocalPreviews } from '../lib/localPreviewStore'
import type { User } from '@supabase/supabase-js'

// One listener for the app, not one per useAuth caller. Every way out arrives as SIGNED_OUT: the
// account menu, Exit demo, another tab, and a session that can no longer refresh. It revokes this
// tab's upload previews, which otherwise pin each photo in memory until the tab closes (#558).
supabase.auth.onAuthStateChange((event) => {
  if (event === 'SIGNED_OUT') clearLocalPreviews()
})

/** Mint a session for the shared read-only demo account and sign in.
 *
 * The backend does the actual sign-in (the demo password never ships in the
 * bundle); each call creates a fresh Supabase session, so concurrent demo
 * visitors don't share a refresh-token family. Once setSession() runs, the
 * onAuthStateChange listener below fires and the app behaves exactly as if
 * the user had logged in normally.
 */
export async function loginAsDemo() {
  const res = await apiClient.post('/api/auth/demo-session')
  const { access_token, refresh_token } = res.data
  const { error } = await supabase.auth.setSession({ access_token, refresh_token })
  if (error) throw error
}

/** Sign this browser out: the account menu's Log out and the demo's Exit demo.
 *
 * Local scope ends this browser's session only. The global default would also end the
 * account's sessions on other devices, which for the shared demo account are other visitors'.
 */
export async function signOutHere() {
  await supabase.auth.signOut({ scope: 'local' })
}

export function useAuth() {
  const [user, setUser] = useState<User | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    supabase.auth.getSession().then(({ data: { session } }) => {
      setUser(prev => nextAuthUser(prev, session?.user ?? null))
      setLoading(false)
    })

    // Token refreshes re-send the same user; keep the object so effects keyed on it stay put (#154).
    const { data: { subscription } } = supabase.auth.onAuthStateChange((event, session) => {
      setUser(prev => nextAuthUser(prev, session?.user ?? null, event))
    })

    return () => subscription.unsubscribe()
  }, [])

  const logout = signOutHere

  // The demo account is flagged via app_metadata by scripts/seed_demo.py.
  // Used only for UI affordances (banner, hiding upload); enforcement is RLS.
  const isDemo = user?.app_metadata?.is_demo === true

  return { user, loading, logout, isDemo }
}
