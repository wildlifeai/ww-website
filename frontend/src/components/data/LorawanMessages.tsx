// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// LorawanMessages: the Messages tab of the Realtime page, the shown deployments' LoRaWAN messages
// newest first (lib/lorawanFeed.ts): check-ins, detections and the camera's answers to settings
// sent by downlink. Rows that arrived while the page is open keep the table's selection tint.
// "Download log" saves the messages of the shown cameras, or of one, between two dates, as CSV
// (lib/lorawanLog.ts).
import { useMemo, useState } from 'react'
import { Download } from 'lucide-react'
import { DataTable, type Column } from '../ui/DataTable'
import { supabase } from '../../config/supabase'
import {
  agoLabel, batteryText, feedTime, gatewaysText, isNew, messageText, sdFreeText, signalText, type FeedRow,
} from '../../lib/lorawanFeed'
import { dayBoundary, fetchMessageLog, logCsv, logFilename, selfTestText } from '../../lib/lorawanLog'
import { downloadBlob } from '../../lib/liveViewFiles'
import type { useMessageFeed } from '../../hooks/useMessageFeed'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)' }
const BOLD: React.CSSProperties = { fontWeight: 600 }
const ERROR: React.CSSProperties = { color: 'var(--error)' }
const DOWNLOAD_BTN: React.CSSProperties = {
  display: 'inline-flex', alignItems: 'center', gap: '0.375rem', padding: '0.375rem 0.75rem', fontSize: '0.8125rem',
}
const PANEL: React.CSSProperties = {
  display: 'flex', flexWrap: 'wrap', alignItems: 'flex-end', gap: '0.75rem', padding: '0.75rem',
  marginBottom: '0.875rem', border: '1px solid var(--border)', borderRadius: 'var(--radius)',
}
const LABEL: React.CSSProperties = { display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8125rem', fontWeight: 500 }
const INPUT: React.CSSProperties = {
  padding: '0.35rem 0.5rem', borderRadius: 'var(--radius)', border: '1px solid var(--border)',
  backgroundColor: 'var(--surface)', color: 'var(--text-color)', fontSize: '0.8125rem',
}

export function LorawanMessages({ feed, names, deploymentIds, cameras }: {
  feed: ReturnType<typeof useMessageFeed>
  /** Camera name by deployment id. */
  names: Map<string, string>
  /** The shown deployments: "Download log" reads theirs when no one camera is picked. */
  deploymentIds: string[]
  /** The LoRaWAN cameras on the page, by deployment, for picking one. */
  cameras: { id: string; name: string }[]
}) {
  const { state } = feed
  const [log, setLog] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null })
  const [open, setOpen] = useState(false)
  const [camera, setCamera] = useState('')
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')

  const downloadLog = async () => {
    if (from && to && from > to) {
      setLog({ busy: false, error: 'The From date is after the To date.' })
      return
    }
    setLog({ busy: true, error: null })
    let error: string | null = null
    try {
      const ids = camera ? [camera] : deploymentIds
      const messages = await fetchMessageLog(supabase, ids, { from: dayBoundary(from), to: dayBoundary(to, true) })
      downloadBlob(new Blob([logCsv(messages, names)], { type: 'text/csv' }), logFilename(new Date(), camera ? names.get(camera) : null))
    } catch (e) {
      error = `The log could not be read: ${e instanceof Error ? e.message : String(e)}`
    } finally {
      setLog({ busy: false, error })
    }
  }
  const rows = state?.rows
  const arrived = useMemo(() => {
    const ids = new Set<string>()
    if (state) for (const r of state.rows) if (isNew(state, r)) ids.add(r.id)
    return ids
  }, [state])

  const columns = useMemo<Column<FeedRow>[]>(() => [
    { key: 'receivedAt', label: 'Time', cellStyle: { whiteSpace: 'nowrap' },
      render: r => <span title={agoLabel(r.receivedAt)}>{feedTime(r.receivedAt)}</span> },
    { key: 'camera', label: 'Camera', cellStyle: { fontWeight: 500 },
      getValue: r => names.get(r.deploymentId) ?? '' },
    { key: 'message', label: 'Message', cellStyle: { whiteSpace: 'nowrap' },
      // A detection stands out; a settings change the camera could not make is in red.
      render: r => (
        <span style={r.opError != null ? ERROR : r.detections ? BOLD : undefined}>{messageText(r)}</span>
      ),
      getValue: messageText },
    { key: 'battery', label: 'Battery', cellStyle: { whiteSpace: 'nowrap' }, getValue: batteryText },
    { key: 'sdFree', label: 'SD free', getValue: sdFreeText },
    // The gateway that heard it best; how many heard it on hover (#578).
    { key: 'signal', label: 'Signal', cellStyle: { whiteSpace: 'nowrap' },
      render: r => <span title={gatewaysText(r)}>{signalText(r)}</span>, getValue: signalText },
    // What the message's health report names; blank when it carries none.
    { key: 'health', label: 'Health', getValue: r => selfTestText(r.selfTestBits) },
  ], [names])

  if (feed.loading) return <p style={MUTED}>Loading messages…</p>

  return (
    <>
      {open && (
        <div role="group" aria-label="Download log" style={PANEL}>
          <label style={LABEL}>
            Camera
            <select value={camera} onChange={e => setCamera(e.target.value)} style={INPUT}>
              <option value="">All cameras</option>
              {cameras.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
            </select>
          </label>
          <label style={LABEL}>
            From
            <input type="date" value={from} max={to || undefined} onChange={e => setFrom(e.target.value)} style={INPUT} />
          </label>
          <label style={LABEL}>
            To
            <input type="date" value={to} min={from || undefined} onChange={e => setTo(e.target.value)} style={INPUT} />
          </label>
          <button type="button" className="btn" style={DOWNLOAD_BTN} onClick={() => void downloadLog()} disabled={log.busy || deploymentIds.length === 0}>
            <Download size={14} aria-hidden />
            {log.busy ? 'Preparing log…' : 'Download'}
          </button>
          <span style={{ ...MUTED, fontSize: '0.8125rem' }}>No dates: every message since the camera was deployed.</span>
        </div>
      )}
      <DataTable<FeedRow>
        columns={columns}
        rows={rows ?? []}
        rowKey={r => r.id}
        selectedKeys={arrived}
        searchable
        searchPlaceholder="Search messages…"
        toolbar={(
          <button
            type="button" className="btn btn-outline" style={DOWNLOAD_BTN} onClick={() => setOpen(o => !o)}
            aria-expanded={open} title="The messages of these cameras, or of one, between two dates, as CSV"
          >
            <Download size={14} aria-hidden />
            Download log
          </button>
        )}
        emptyMessage="No messages yet."
      />
      {log.error && <p role="alert" style={{ color: 'var(--error)', fontSize: '0.8125rem' }}>{log.error}</p>}
      {feed.canLoadOlder && (
        <div style={{ textAlign: 'center', marginTop: '0.75rem' }}>
          <button type="button" className="btn btn-outline" onClick={() => void feed.loadOlder()} disabled={feed.loadingOlder}>
            {feed.loadingOlder ? 'Loading…' : 'Load older'}
          </button>
        </div>
      )}
      {feed.olderError && <p role="alert" style={{ color: 'var(--error)', fontSize: '0.8125rem' }}>{feed.olderError}</p>}
    </>
  )
}
