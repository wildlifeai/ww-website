// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// RestorationSiteField: the project's "Restoration site" switch (#374), in the Details tab, which
// only project admins see; never the demo account. The GBF report counts a restoration site's
// cameras under Target 2. Saves on change, straight to projects. Shown only while the GBF report
// is switched on and the database has the column (ww-backend#442).
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { supabase } from '../../config/supabase'
import { useAuth } from '../../hooks/useAuth'
import { useFeatureEnabled } from '../../hooks/useFeatureEnabled'
import type { SaveState } from '../../hooks/useSaveStatus'
import { fetchRestorationSite, saveRestorationSite } from '../../lib/restorationSite'
import { SaveStatus } from './SaveStatus'

const SECTION: React.CSSProperties = { borderTop: '1px solid var(--border)', marginTop: '1.5rem', paddingTop: '1rem' }

export function RestorationSiteField({ projectId }: { projectId: string }) {
  const { isDemo } = useAuth()
  const on = useFeatureEnabled('gbfReport', projectId) && !isDemo
  const key = ['restoration-site', projectId]
  const query = useQuery({ queryKey: key, queryFn: () => fetchRestorationSite(supabase, projectId), enabled: on, staleTime: 0 })
  const qc = useQueryClient()
  const [saving, setSaving] = useState(false)
  const [msg, setMsg] = useState<SaveState | null>(null)

  if (!on || query.isPending) return null
  if (query.isError) return <p style={{ ...SECTION, fontSize: '0.8125rem', color: 'var(--error, #ef4444)' }}>{query.error.message}</p>
  if (query.data === null) return null // no such column yet

  const change = async (value: boolean) => {
    setSaving(true)
    setMsg(null)
    try {
      qc.setQueryData(key, await saveRestorationSite(supabase, projectId, value))
      setMsg({ ok: true, text: 'Saved' })
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : 'Not saved.' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div style={{ ...SECTION, display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
      <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.8125rem', fontWeight: 500 }}>
        <input type="checkbox" checked={query.data} disabled={saving} onChange={e => change(e.target.checked)} />
        Restoration site
      </label>
      <p style={{ margin: 0, fontSize: '0.8125rem', color: 'var(--text-muted)' }}>
        The project monitors an area under ecological restoration. The GBF report counts its cameras under Target 2.
      </p>
      <SaveStatus status={msg} />
    </div>
  )
}
