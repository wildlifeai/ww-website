// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// ProjectUsagePanel: one project's usage by user for a UTC month (#585), in the Usage tab, which
// only the project's admins see. Counts, no dollars: project_usage refuses anyone else (42501).
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { supabase } from '../../config/supabase'
import { currentMonth, fetchProjectUsage, gb, gpuMinutes, userLabel } from '../../lib/projectUsage'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)', fontSize: '0.8125rem' }
const CELL: React.CSSProperties = { padding: '0.35rem 0.5rem', borderBottom: '1px solid var(--border)', textAlign: 'right' }
const INPUT: React.CSSProperties = {
  padding: '0.35rem 0.5rem', borderRadius: 'var(--radius)', border: '1px solid var(--border)',
  backgroundColor: 'var(--surface)', color: 'var(--text-color)', fontSize: '0.8125rem',
}

const fixed = (n: number, places: number) => n.toLocaleString('en-NZ', { maximumFractionDigits: places })

export function ProjectUsagePanel({ projectId }: { projectId: string }) {
  const [month, setMonth] = useState(currentMonth)
  const usage = useQuery({ queryKey: ['project-usage', projectId, month], queryFn: () => fetchProjectUsage(supabase, projectId, month) })
  const rows = usage.data ?? []
  const total = rows.reduce(
    (a, r) => ({ photos: a.photos + r.photos_uploaded, bytes: a.bytes + r.bytes_held, gpu: a.gpu + r.gpu_seconds }),
    { photos: 0, bytes: 0, gpu: 0 },
  )

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
      <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.8125rem', fontWeight: 500 }}>
        Month (UTC)
        <input type="month" value={month} max={currentMonth()} onChange={e => e.target.value && setMonth(e.target.value)} style={INPUT} />
      </label>
      <p style={{ ...MUTED, margin: 0 }}>
        Photos uploaded in the month, originals held at its end, and the GPU time of AI runs, by who uploaded or ran them.
      </p>
      {usage.isPending && <p style={MUTED}>Loading…</p>}
      {usage.isError && <p role="alert" style={{ fontSize: '0.8125rem', color: 'var(--error)' }}>{usage.error.message}</p>}
      {usage.data === null && <p style={MUTED}>Usage figures are not available yet.</p>}
      {usage.data && rows.length === 0 && <p style={MUTED}>No usage in this month.</p>}
      {rows.length > 0 && (
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8125rem' }}>
          <thead>
            <tr>
              {['User', 'Photos', 'GB held', 'GPU min'].map((h, i) => (
                <th key={h} style={{ ...CELL, fontWeight: 600, textAlign: i === 0 ? 'left' : 'right' }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.user_id ?? 'none'}>
                <td style={{ ...CELL, textAlign: 'left' }}>{userLabel(r)}</td>
                <td style={CELL}>{r.photos_uploaded.toLocaleString()}</td>
                <td style={CELL}>{fixed(gb(r.bytes_held), 2)}</td>
                <td style={CELL}>{fixed(gpuMinutes(r.gpu_seconds), 1)}</td>
              </tr>
            ))}
            <tr style={{ fontWeight: 600 }}>
              <td style={{ ...CELL, textAlign: 'left' }}>Total</td>
              <td style={CELL}>{total.photos.toLocaleString()}</td>
              <td style={CELL}>{fixed(gb(total.bytes), 2)}</td>
              <td style={CELL}>{fixed(gpuMinutes(total.gpu), 1)}</td>
            </tr>
          </tbody>
        </table>
      )}
    </div>
  )
}
