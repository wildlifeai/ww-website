// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// DeploymentDetails: the picked camera's deployment on the Realtime page. What its camera counted
// since it was deployed (photos checked by its AI model, and those with a detection), its newest
// messages, the notes written when it was set up and collected, and, once photos are uploaded,
// the species they were labelled with. The reads are lib/deploymentDetails.ts; the counts and
// messages are read again by hooks/useFieldLive.ts when the camera sends a message.
import { useQuery } from '@tanstack/react-query'
import { supabase } from '../../config/supabase'
import { realtimeKeys } from '../../lib/realtimeReads'
import { agoLabel, batteryText, feedTime, messageText } from '../../lib/lorawanFeed'
import {
  fetchDeploymentDetails, fetchDeploymentRecent, noteRows, RECENT_MESSAGES,
} from '../../lib/deploymentDetails'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)' }
const CARD: React.CSSProperties = { padding: '0.875rem 1rem', marginBottom: '1.25rem' }
const HEADING: React.CSSProperties = { fontSize: '0.72rem', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.04em', margin: '0 0 0.4rem 0', ...MUTED }
const SECTION: React.CSSProperties = { minWidth: 0 }
const DL: React.CSSProperties = { display: 'grid', gridTemplateColumns: 'max-content 1fr', gap: '0.3rem 0.75rem', margin: 0, fontSize: '0.82rem' }
const STAT: React.CSSProperties = { display: 'flex', flexDirection: 'column', minWidth: 96 }
const STAT_VALUE: React.CSSProperties = { fontSize: '1.35rem', fontWeight: 700 }
const STAT_LABEL: React.CSSProperties = { fontSize: '0.72rem', ...MUTED }
/** Species shown before "and N more". */
const SPECIES_SHOWN = 5
const UNIDENTIFIED = '(unidentified)'

function Stat({ value, label, title }: { value: number | string; label: string; title?: string }) {
  return (
    <div style={STAT} title={title}>
      <span style={STAT_VALUE}>{value}</span>
      <span style={STAT_LABEL}>{label}</span>
    </div>
  )
}

const DATE = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

export function DeploymentDetails({ deploymentId, projectId, name, deploymentStart }: {
  deploymentId: string
  projectId: string
  /** The camera's name, as on its label. */
  name: string
  deploymentStart: string | null
}) {
  const details = useQuery({
    queryKey: realtimeKeys.details(deploymentId),
    queryFn: () => fetchDeploymentDetails(supabase, { id: deploymentId, project_id: projectId }),
  })
  const recent = useQuery({
    queryKey: realtimeKeys.recent(deploymentId),
    queryFn: () => fetchDeploymentRecent(supabase, deploymentId, deploymentStart),
  })

  const notes = details.data?.notes ?? null
  const rows = notes ? noteRows(notes) : []
  const species = (details.data?.species ?? []).filter(s => s.key !== UNIDENTIFIED)
  const shownSpecies = species.slice(0, SPECIES_SHOWN)
  const totals = recent.data?.totals
  const messages = recent.data?.messages ?? []
  const error = details.error?.message ?? recent.error?.message
  const model = notes?.model

  return (
    <section className="card" style={CARD} aria-label={`${name} deployment`}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: '0.5rem', flexWrap: 'wrap', marginBottom: '0.75rem' }}>
        <strong style={{ fontSize: '0.95rem' }}>{name}</strong>
        {notes?.name && notes.name !== name && <span style={{ fontSize: '0.82rem', ...MUTED }}>{notes.name}</span>}
        {deploymentStart && (
          <span style={{ fontSize: '0.78rem', marginLeft: 'auto', ...MUTED }}>
            Deployed {DATE.format(new Date(deploymentStart))} ({agoLabel(deploymentStart)})
          </span>
        )}
      </div>

      {error && <p role="alert" style={{ color: 'var(--error)', fontSize: '0.82rem', margin: '0 0 0.75rem 0' }}>{error}</p>}

      {/* Since deployment */}
      <div style={{ display: 'flex', gap: '1.5rem', flexWrap: 'wrap', marginBottom: '1rem' }}>
        <Stat
          value={totals ? totals.analyses : '…'}
          label="Photos checked since deployed"
          title="Photos the camera's AI model checked, from its LoRaWAN check-ins."
        />
        <Stat
          value={totals ? totals.detections : '…'}
          label={model ? `Detections (${model})` : 'Detections since deployed'}
          title="Photos in which the camera's AI model found what it looks for, from its LoRaWAN check-ins."
        />
        {(details.data?.observations ?? 0) > 0 && (
          <Stat value={details.data?.observations ?? 0} label="Labels on uploaded photos" />
        )}
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '1rem 1.5rem' }}>
        {/* Notes */}
        <div style={SECTION}>
          <h3 style={HEADING}>Deployment notes</h3>
          {details.isPending ? (
            <p style={{ fontSize: '0.82rem', margin: 0, ...MUTED }}>Loading…</p>
          ) : rows.length === 0 ? (
            <p style={{ fontSize: '0.82rem', margin: 0, ...MUTED }}>No notes were written for this deployment.</p>
          ) : (
            <dl style={DL}>
              {rows.map(r => (
                <div key={r.label} style={{ display: 'contents' }}>
                  <dt style={MUTED}>{r.label}</dt>
                  <dd style={{ margin: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{r.value}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>

        {/* Newest messages */}
        <div style={SECTION}>
          <h3 style={HEADING}>Latest messages</h3>
          {recent.isPending ? (
            <p style={{ fontSize: '0.82rem', margin: 0, ...MUTED }}>Loading…</p>
          ) : messages.length === 0 ? (
            <p style={{ fontSize: '0.82rem', margin: 0, ...MUTED }}>No message from this camera yet.</p>
          ) : (
            <ul style={{ listStyle: 'none', padding: 0, margin: 0, fontSize: '0.82rem' }}>
              {messages.map(m => (
                <li key={m.id} style={{ display: 'flex', gap: '0.6rem', padding: '0.2rem 0', borderTop: '1px solid var(--border)' }}>
                  <span style={{ minWidth: 72, ...MUTED }} title={new Date(m.receivedAt).toLocaleString()}>{feedTime(m.receivedAt)}</span>
                  <span style={{ flex: 1 }}>{messageText(m)}</span>
                  {(m.batteryMv != null || m.batteryPct != null) && <span style={MUTED}>{batteryText(m)}</span>}
                </li>
              ))}
            </ul>
          )}
          {messages.length === RECENT_MESSAGES && (
            <p style={{ fontSize: '0.75rem', margin: '0.35rem 0 0 0', ...MUTED }}>Every message is on the Messages tab.</p>
          )}
        </div>

        {/* Species, once photos are uploaded */}
        {species.length > 0 && (
          <div style={SECTION}>
            <h3 style={HEADING}>Species on uploaded photos</h3>
            <ul style={{ listStyle: 'none', padding: 0, margin: 0, fontSize: '0.82rem' }}>
              {shownSpecies.map(s => (
                <li key={s.key} style={{ display: 'flex', gap: '0.6rem', padding: '0.2rem 0', borderTop: '1px solid var(--border)' }}>
                  <span style={{ flex: 1, fontStyle: 'italic' }}>{s.label}</span>
                  <span>{s.count}</span>
                </li>
              ))}
            </ul>
            {species.length > SPECIES_SHOWN && (
              <p style={{ fontSize: '0.75rem', margin: '0.35rem 0 0 0', ...MUTED }}>
                and {species.length - SPECIES_SHOWN} more on Insights
              </p>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
