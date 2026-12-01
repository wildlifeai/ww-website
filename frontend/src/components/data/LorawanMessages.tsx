// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// LorawanMessages: the Messages tab of the Realtime page, the shown deployments' LoRaWAN messages
// newest first (lib/lorawanFeed.ts): check-ins, detections and the camera's answers to settings
// sent by downlink. Rows that arrived while the page is open keep the table's selection tint.
// "Download log" saves every message of the shown deployments as CSV (lib/lorawanLog.ts).
import { useMemo, useState } from 'react'
import { Download } from 'lucide-react'
import { DataTable, type Column } from '../ui/DataTable'
import { supabase } from '../../config/supabase'
import {
  agoLabel, batteryText, feedTime, isNew, messageText, sdFreeText, type FeedRow,
} from '../../lib/lorawanFeed'
import { fetchMessageLog, logCsv, logFilename, selfTestText } from '../../lib/lorawanLog'
import { downloadBlob } from '../../lib/liveViewFiles'
import type { useMessageFeed } from '../../hooks/useMessageFeed'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)' }
const BOLD: React.CSSProperties = { fontWeight: 600 }
const ERROR: React.CSSProperties = { color: 'var(--error)' }
const DOWNLOAD_BTN: React.CSSProperties = {
  display: 'inline-flex', alignItems: 'center', gap: '0.375rem', padding: '0.375rem 0.75rem', fontSize: '0.8125rem',
}

export function LorawanMessages({ feed, names, deploymentIds }: {
  feed: ReturnType<typeof useMessageFeed>
  /** Camera name by deployment id. */
  names: Map<string, string>
  /** The shown deployments, whose every message "Download log" saves. */
  deploymentIds: string[]
}) {
  const { state } = feed
  const [log, setLog] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null })

  const downloadLog = async () => {
    setLog({ busy: true, error: null })
    let error: string | null = null
    try {
      const messages = await fetchMessageLog(supabase, deploymentIds)
      downloadBlob(new Blob([logCsv(messages, names)], { type: 'text/csv' }), logFilename())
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
    // What the message's health report names; blank when it carries none.
    { key: 'health', label: 'Health', getValue: r => selfTestText(r.selfTestBits) },
  ], [names])

  if (feed.loading) return <p style={MUTED}>Loading messages…</p>

  return (
    <>
      <DataTable<FeedRow>
        columns={columns}
        rows={rows ?? []}
        rowKey={r => r.id}
        selectedKeys={arrived}
        searchable
        searchPlaceholder="Search messages…"
        toolbar={(
          <button
            type="button" className="btn btn-outline" style={DOWNLOAD_BTN} onClick={() => void downloadLog()}
            disabled={log.busy || deploymentIds.length === 0} title="Every message of these cameras, as CSV"
          >
            <Download size={14} aria-hidden />
            {log.busy ? 'Preparing log…' : 'Download log'}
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
