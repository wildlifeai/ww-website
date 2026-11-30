import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { supabase } from '../config/supabase'
import { useAuth } from '../hooks/useAuth'
import { DemoLoginButton } from '../components/common/DemoLoginButton'
import { MIN_PASSWORD_LENGTH, createAccount, signUpProblem, type SignUpFields } from '../lib/signUp'
import { sendPasswordReset, signInWithEmail, signInWithGoogleRedirect, signInWithGoogleToken } from '../lib/signIn'
import { loadGoogleIdentity, newNonce } from '../lib/googleIdentity'
import { usePageMeta } from '../lib/pageMeta'
import { returnPath } from '../lib/returnPath'

/**
 * Log in (/login) and create an account (/signup), by email or with Google (#116, #187), and ask
 * for a password reset link. The forms are the site's own over supabase-js (#565): the calls are
 * in lib/signIn.ts and lib/signUp.ts, and the messages are Supabase's own.
 *
 * Google sign-in uses Google's own button when VITE_GOOGLE_CLIENT_ID is set, so the consent
 * screen names this site rather than the Supabase project's domain (lib/googleIdentity.ts);
 * without it, the redirect flow. Redirects and email-confirmation links return to this site's
 * own origin, which is on each Supabase project's redirect allow-list; anything else falls back
 * to the project's Site URL, which on staging is the app's wildlifewatcher:// link that a
 * desktop browser cannot open. supabase-js completes the session from the returning URL. A new account becomes a
 * `users` row in the General organisation (ww-backend `handle_new_user`). Signing in returns to
 * the page that sent the visitor here (`location.state.from`), or home.
 */
export function LoginPage({ mode = 'sign_in' }: { mode?: 'sign_in' | 'sign_up' }) {
  const { user } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()
  const [forgotten, setForgotten] = useState(false)
  const returnTo = returnPath(location.state)

  useEffect(() => {
    if (user) navigate(returnTo, { replace: true })
  }, [user, navigate, returnTo])

  const siteUrl = window.location.origin
  const signingUp = mode === 'sign_up'
  const title = forgotten ? 'Reset your password' : signingUp ? 'Create your Wildlife Watcher account' : 'Log in to Wildlife Watcher'
  usePageMeta({
    title: forgotten ? 'Reset your password' : signingUp ? 'Create an account' : 'Log in',
    description: 'Log in to Wildlife Watcher to upload, review and analyse your camera-trap photos, or explore the demo with sample data.',
    path: signingUp ? '/signup' : '/login',
  })

  return (
    <div style={{ maxWidth: '400px', margin: '4rem auto', padding: '2rem', backgroundColor: 'var(--surface)', borderRadius: '8px', border: '1px solid var(--border)' }}>
      <h2 style={{ textAlign: 'center', marginBottom: '1.5rem' }}>{title}</h2>

      {forgotten ? (
        <>
          <p style={{ fontSize: '0.8125rem', opacity: 0.75, margin: '0 0 1rem' }}>
            Signed up with Google? You have no password: use Continue with Google, or set one here.
          </p>
          <ForgottenPasswordForm redirectTo={siteUrl + '/reset-password'} />
          <div style={{ textAlign: 'center', marginTop: '1rem' }}>
            <button type="button" onClick={() => setForgotten(false)} style={LINK_BUTTON}>Back to log in</button>
          </div>
        </>
      ) : (
        <>
          <GoogleButton redirectTo={siteUrl + '/'} text={signingUp ? 'signup_with' : 'continue_with'} />
          <Divider />
          {signingUp ? (
            <SignUpForm redirectTo={siteUrl + '/'} />
          ) : (
            <>
              <SignInForm />
              <div style={{ textAlign: 'center', marginTop: '0.5rem' }}>
                <button type="button" onClick={() => setForgotten(true)} style={LINK_BUTTON}>Forgot your password?</button>
              </div>
            </>
          )}
          <div style={{ textAlign: 'center', marginTop: '1rem', fontSize: '0.875rem' }}>
            {signingUp
              ? <>Already have an account? <Link to="/login" state={location.state} style={{ color: 'var(--primary)' }}>Log in</Link></>
              : <>No account yet? <Link to="/signup" state={location.state} style={{ color: 'var(--primary)' }}>Create one</Link></>}
          </div>
        </>
      )}

      {!signingUp && !forgotten && (
        <div style={{ textAlign: 'center', marginTop: '1.5rem', paddingTop: '1.5rem', borderTop: '1px solid var(--border)' }}>
          <div style={{ fontSize: '0.8125rem', color: 'var(--text-muted)', marginBottom: '0.625rem' }}>
            Or explore with sample data:
          </div>
          <DemoLoginButton />
        </div>
      )}
    </div>
  )
}

const GOOGLE_CLIENT_ID: string = import.meta.env.VITE_GOOGLE_CLIENT_ID || ''

function GoogleButton({ redirectTo, text }: { redirectTo: string; text: 'signup_with' | 'continue_with' }) {
  return GOOGLE_CLIENT_ID
    ? <GoogleIdentityButton clientId={GOOGLE_CLIENT_ID} text={text} />
    : <GoogleRedirectButton redirectTo={redirectTo} />
}

/** Google's button: the ID token comes straight back here and goes to Supabase. */
function GoogleIdentityButton({ clientId, text }: { clientId: string; text: 'signup_with' | 'continue_with' }) {
  const slot = useRef<HTMLDivElement>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    Promise.all([loadGoogleIdentity(), newNonce()])
      .then(([google, nonce]) => {
        if (cancelled || !slot.current) return
        google.initialize({
          client_id: clientId,
          nonce: nonce.hashed,
          ux_mode: 'popup',
          callback: ({ credential }) => {
            signInWithGoogleToken(supabase, credential, nonce.raw).then(setError)
          },
        })
        // 336 px fills the card: 400 px wide less 2rem padding each side.
        google.renderButton(slot.current, { type: 'standard', theme: 'outline', size: 'large', text, shape: 'rectangular', width: 336, logo_alignment: 'center' })
      })
      .catch((e: Error) => { if (!cancelled) setError(e.message) })
    return () => { cancelled = true }
  }, [clientId, text])

  return (
    <>
      <div ref={slot} style={{ display: 'flex', justifyContent: 'center', minHeight: 44 }} />
      {error && <p role="alert" style={ERROR_TEXT}>{error}</p>}
    </>
  )
}

/** The redirect flow, for an environment without VITE_GOOGLE_CLIENT_ID. */
function GoogleRedirectButton({ redirectTo }: { redirectTo: string }) {
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const signIn = async () => {
    setBusy(true)
    setError(null)
    try {
      setError(await signInWithGoogleRedirect(supabase, redirectTo))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <button type="button" onClick={signIn} disabled={busy} style={GOOGLE_BUTTON}>
        <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true">
          <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z" />
          <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z" />
          <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z" />
          <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z" />
        </svg>
        Continue with Google
      </button>
      {error && <p role="alert" style={ERROR_TEXT}>{error}</p>}
    </>
  )
}

/** Email and password. On success the session arrives and the page moves on (useAuth). */
function SignInForm() {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      setError(await signInWithEmail(supabase, email, password))
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit} style={FORM}>
      <label style={FIELD}>
        Email
        <input type="email" name="email" value={email} onChange={e => setEmail(e.target.value)} autoComplete="email" style={INPUT} />
      </label>
      <label style={FIELD}>
        Password
        <input type="password" name="password" value={password} onChange={e => setPassword(e.target.value)} autoComplete="current-password" style={INPUT} />
      </label>
      {error && <p role="alert" style={ERROR_TEXT}>{error}</p>}
      <button type="submit" className="btn" disabled={busy} style={SUBMIT}>
        {busy ? 'Signing in…' : 'Sign in'}
      </button>
    </form>
  )
}

/** Emails a link to /reset-password; the form stays, so the visitor can send it again. */
function ForgottenPasswordForm({ redirectTo }: { redirectTo: string }) {
  const [email, setEmail] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [sent, setSent] = useState(false)
  const [busy, setBusy] = useState(false)
  const emailInput = useRef<HTMLInputElement>(null)

  // The button that opened this form is gone, so focus moves to its one field.
  useEffect(() => { emailInput.current?.focus() }, [])

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setSent(false)
    try {
      const err = await sendPasswordReset(supabase, email, redirectTo)
      setError(err)
      setSent(!err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit} style={FORM}>
      <label style={FIELD}>
        Email
        <input ref={emailInput} type="email" name="email" value={email} onChange={e => setEmail(e.target.value)} autoComplete="email" style={INPUT} />
      </label>
      {sent && <p role="status" style={NOTICE_TEXT}>Check your email for the password reset link.</p>}
      {error && <p role="alert" style={ERROR_TEXT}>{error}</p>}
      <button type="submit" className="btn" disabled={busy} style={SUBMIT}>
        {busy ? 'Sending reset instructions…' : 'Send reset password instructions'}
      </button>
    </form>
  )
}

function SignUpForm({ redirectTo }: { redirectTo: string }) {
  const [fields, setFields] = useState<SignUpFields>({ firstName: '', lastName: '', email: '', password: '' })
  const [error, setError] = useState<string | null>(null)
  const [sentTo, setSentTo] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    const problem = signUpProblem(fields)
    if (problem) { setError(problem); return }
    setBusy(true)
    setError(null)
    try {
      const { error: err, confirm } = await createAccount(supabase, fields, redirectTo)
      if (err) { setError(err); return }
      if (confirm) setSentTo(fields.email.trim())
    } finally {
      setBusy(false)
    }
  }

  const field = (key: keyof SignUpFields) => ({
    value: fields[key],
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setFields(f => ({ ...f, [key]: e.target.value })),
  })

  if (sentTo) {
    return (
      <p role="status" style={{ fontSize: '0.9rem', lineHeight: 1.5 }}>
        Check your inbox at <strong>{sentTo}</strong> for a link to confirm your account. Following
        it signs you in.
      </p>
    )
  }

  return (
    <form onSubmit={submit} noValidate style={FORM}>
      <div style={{ display: 'flex', gap: '0.75rem' }}>
        <label style={FIELD}>First name<input {...field('firstName')} autoComplete="given-name" style={INPUT} /></label>
        <label style={FIELD}>Last name<input {...field('lastName')} autoComplete="family-name" style={INPUT} /></label>
      </div>
      <label style={FIELD}>Email<input type="email" {...field('email')} autoComplete="email" style={INPUT} /></label>
      <label style={FIELD}>
        Password
        <input type="password" {...field('password')} autoComplete="new-password" minLength={MIN_PASSWORD_LENGTH} style={INPUT} />
        <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }}>At least {MIN_PASSWORD_LENGTH} characters.</span>
      </label>
      {error && <p role="alert" style={ERROR_TEXT}>{error}</p>}
      <button type="submit" className="btn" disabled={busy} style={SUBMIT}>
        {busy ? 'Creating your account…' : 'Create account'}
      </button>
    </form>
  )
}

function Divider() {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', margin: '1.25rem 0', fontSize: '0.8125rem', color: 'var(--text-muted)' }}>
      <span style={{ flex: 1, height: 1, background: 'var(--border)' }} />
      or
      <span style={{ flex: 1, height: 1, background: 'var(--border)' }} />
    </div>
  )
}

const LINK_BUTTON: React.CSSProperties = {
  background: 'none', border: 'none', color: 'var(--primary)', cursor: 'pointer',
  fontSize: '0.875rem', textDecoration: 'underline', padding: '0.25rem',
}
const GOOGLE_BUTTON: React.CSSProperties = {
  width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '0.625rem',
  padding: '0.6rem 1rem', fontSize: '0.9375rem', fontWeight: 500, cursor: 'pointer',
  background: '#fff', color: '#1f1f1f', border: '1px solid #dadce0', borderRadius: 'var(--radius)',
}
const FORM: React.CSSProperties = { display: 'flex', flexDirection: 'column', gap: '0.75rem' }
const SUBMIT: React.CSSProperties = { padding: '0.6rem 1rem' }
const FIELD: React.CSSProperties = { display: 'flex', flexDirection: 'column', gap: '0.3rem', fontSize: '0.875rem', fontWeight: 500, flex: 1 }
const INPUT: React.CSSProperties = {
  padding: '0.5rem 0.625rem', borderRadius: 'var(--radius)', border: '1px solid var(--border)',
  backgroundColor: 'var(--bg-color)', color: 'var(--text-color)', fontSize: '0.875rem', boxSizing: 'border-box', width: '100%',
}
const ERROR_TEXT: React.CSSProperties = { color: 'var(--error)', fontSize: '0.8125rem', margin: '0.5rem 0 0' }
const NOTICE_TEXT: React.CSSProperties = { fontSize: '0.875rem', lineHeight: 1.5, margin: '0.5rem 0 0' }
