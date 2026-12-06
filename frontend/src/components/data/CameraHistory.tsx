// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// CameraHistory: the picked camera's last 7 or 30 days on the Realtime page (#580), plain SVG in
// rows that share one time axis: when each message arrived, with the gaps longer than its
// check-in period shaded; the RSSI and the SNR of each (two rows, never two scales on one); and
// the photos its AI model checked and those with a detection, per day. Hovering a mark names
// it. The reads and the arithmetic are lib/cameraHistory.ts.
import { useId, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { supabase } from '../../config/supabase'
import { realtimeKeys } from '../../lib/realtimeReads'
import {
  countsPerDay, dayEdges, durationText, fetchCameraHistory, findGaps, gapLimitMs, historySummary, valueRange,
  HISTORY_DAYS, type CameraHistoryData, type HistoryDays, type HistoryMessage,
} from '../../lib/cameraHistory'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)' }
const CARD: React.CSSProperties = { padding: '0.875rem 1rem', marginBottom: '1.25rem' }
const ROW: React.CSSProperties = { display: 'grid', gridTemplateColumns: '6.5rem 1fr', alignItems: 'stretch', gap: '0.5rem' }
const LABEL: React.CSSProperties = {
  display: 'flex', flexDirection: 'column', justifyContent: 'space-between', fontSize: '0.72rem', ...MUTED,
}
const SVG: React.CSSProperties = { width: '100%', display: 'block', overflow: 'visible' }
const GRID: React.CSSProperties = { stroke: 'var(--border)', strokeWidth: 1 }
const TICK_TEXT: React.CSSProperties = { fill: 'var(--text-muted)', fontSize: 11 }

/** Marks: the house green, and blue for detections beside the analyses (validated pair). */
const GREEN = '#4caf50'
const BLUE = '#3b82f6'
const GAP = '#ef4444'

const TIME = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
const DAY = new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric', month: 'short' })
const WEEKDAY = new Intl.DateTimeFormat(undefined, { weekday: 'short' })
const DAY_MONTH = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' })

const SIGNAL_HEIGHT = 56
const BARS_HEIGHT = 56

export function CameraHistory({ deploymentId, name, pingMinutes, deploymentStart, deploymentEnd }: {
  deploymentId: string
  name: string
  pingMinutes: number | null
  deploymentStart: string | null
  deploymentEnd: string | null
}) {
  const [days, setDays] = useState<HistoryDays>(7)
  const headingId = useId()
  const query = useQuery({
    queryKey: realtimeKeys.history(deploymentId, days),
    queryFn: () => fetchCameraHistory(supabase, deploymentId, days),
  })

  return (
    <section className="card" aria-labelledby={headingId} style={CARD}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', flexWrap: 'wrap', marginBottom: '0.5rem' }}>
        <h3 id={headingId} style={{ margin: 0, fontSize: '0.95rem' }}>{name}, last {days} days</h3>
        <div role="group" aria-label="Days shown" style={{ display: 'inline-flex', gap: '0.25rem', marginLeft: 'auto' }}>
          {HISTORY_DAYS.map(d => (
            <button
              key={d}
              type="button"
              className={d === days ? 'btn' : 'btn btn-outline'}
              aria-pressed={d === days}
              onClick={() => setDays(d)}
              style={{ padding: '0.25rem 0.6rem', fontSize: '0.78rem' }}
            >
              {d} days
            </button>
          ))}
        </div>
      </div>
      {query.error ? (
        <p role="alert" style={{ color: 'var(--error)', fontSize: '0.85rem', margin: 0 }}>
          The history could not be read: {query.error.message}
        </p>
      ) : query.data ? (
        <HistoryRows
          data={query.data} days={days} pingMinutes={pingMinutes}
          deploymentStart={deploymentStart} deploymentEnd={deploymentEnd}
        />
      ) : (
        <p style={{ ...MUTED, fontSize: '0.85rem', margin: 0 }}>Loading history…</p>
      )}
    </section>
  )
}

function HistoryRows({ data, days, pingMinutes, deploymentStart, deploymentEnd }: {
  data: CameraHistoryData
  days: HistoryDays
  pingMinutes: number | null
  deploymentStart: string | null
  deploymentEnd: string | null
}) {
  const { messages, readAt: now } = data
  const view = useMemo(() => {
    const edges = dayEdges(new Date(now), days)
    const axisStart = edges[0]
    const axisEnd = edges[edges.length - 1]
    const started = deploymentStart ? Date.parse(deploymentStart) : axisStart
    const ended = deploymentEnd ? Math.min(Date.parse(deploymentEnd), now) : now
    const limit = gapLimitMs(pingMinutes)
    const gaps = findGaps(messages.map(m => m.at), Math.max(axisStart, started), ended, limit)
    const share = (ms: number) => `${(ms / (axisEnd - axisStart)) * 100}%`
    return {
      edges, gaps, limit,
      /** Where a time sits on the axis, and how wide a span is, as a share of the row. */
      x: (t: number) => share(t - axisStart),
      width: share,
      perDay: countsPerDay(messages, edges),
      rssi: valueRange(messages.map(m => m.rssi), 10),
      snr: valueRange(messages.map(m => m.snr), 4),
      summary: historySummary(messages, gaps, limit),
    }
  }, [messages, now, days, pingMinutes, deploymentStart, deploymentEnd])
  const { edges, gaps, x, width, perDay } = view
  const dayLines = edges.map(t => <line key={t} x1={x(t)} x2={x(t)} y1={0} y2="100%" style={GRID} />)
  const maxCount = Math.max(1, ...perDay.map(d => d.analyses), ...perDay.map(d => d.detections))
  const slot = 100 / perDay.length

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
      <div style={{ fontSize: '0.8rem', ...MUTED }}>{view.summary}</div>

      <div style={ROW}>
        <div style={LABEL}><span>Messages</span></div>
        <svg role="img" aria-label={`Message times, ${view.summary}`} height={28} style={SVG}>
          {dayLines}
          {gaps.map(g => (
            <rect key={g.from} x={x(g.from)} width={width(g.to - g.from)} y={0} height={28} fill={GAP} fillOpacity={0.15}>
              <title>{`No message for ${durationText(g.to - g.from)}, ${TIME.format(g.from)} to ${TIME.format(g.to)}`}</title>
            </rect>
          ))}
          {messages.map(m => (
            <line key={m.id} x1={x(m.at)} x2={x(m.at)} y1={5} y2={23} stroke={GREEN} strokeWidth={2}>
              <title>{TIME.format(m.at)}</title>
            </line>
          ))}
        </svg>
      </div>

      <SignalRow label="RSSI" unit="dBm" messages={messages} pick={m => m.rssi} range={view.rssi} x={x} dayLines={dayLines} />
      <SignalRow label="SNR" unit="dB" messages={messages} pick={m => m.snr} range={view.snr} x={x} dayLines={dayLines} />

      <div style={ROW}>
        <div style={LABEL}>
          <span>Photos a day</span>
          <span style={{ display: 'flex', flexDirection: 'column', gap: '0.1rem' }}>
            <Swatch color={GREEN} label="Analyses" />
            <Swatch color={BLUE} label="Detections" />
          </span>
        </div>
        <svg role="img" aria-label="Analyses and detections per day" height={BARS_HEIGHT} style={SVG}>
          {dayLines}
          {perDay.map((d, i) => {
            const bar = (value: number, offset: number, color: string, what: string) => value > 0 && (
              <rect
                x={`${(i + offset) * slot}%`} width={`${slot * 0.36}%`}
                y={BARS_HEIGHT - (value / maxCount) * BARS_HEIGHT} height={(value / maxCount) * BARS_HEIGHT}
                rx={2} fill={color}
              >
                <title>{`${DAY.format(d.day)}: ${value} ${what}`}</title>
              </rect>
            )
            return (
              <g key={d.day}>
                {bar(d.analyses, 0.12, GREEN, d.analyses === 1 ? 'analysis' : 'analyses')}
                {bar(d.detections, 0.52, BLUE, d.detections === 1 ? 'detection' : 'detections')}
              </g>
            )
          })}
        </svg>
      </div>

      <div style={ROW}>
        <div />
        <svg aria-hidden="true" height={16} style={SVG}>
          {perDay.map((d, i) => {
            // Every day of a week; every seventh day back from today of a month.
            if (days === 30 && (perDay.length - 1 - i) % 7 !== 0) return null
            return (
              <text key={d.day} x={`${(i + 0.5) * slot}%`} y={12} textAnchor="middle" style={TICK_TEXT}>
                {days === 7 ? WEEKDAY.format(d.day) : DAY_MONTH.format(d.day)}
              </text>
            )
          })}
        </svg>
      </div>
    </div>
  )
}

function SignalRow({ label, unit, messages, pick, range, x, dayLines }: {
  label: string
  unit: string
  messages: HistoryMessage[]
  pick: (m: HistoryMessage) => number | null
  range: [number, number] | null
  x: (t: number) => string
  dayLines: React.ReactNode
}) {
  const y = (v: number) => range ? 4 + (1 - (v - range[0]) / (range[1] - range[0])) * (SIGNAL_HEIGHT - 8) : SIGNAL_HEIGHT / 2
  return (
    <div style={ROW}>
      <div style={LABEL}>
        <span>{label}{range && <> {Math.round(range[1])}</>}</span>
        <span>{range ? `${Math.round(range[0])} ${unit}` : 'none'}</span>
      </div>
      <svg role="img" aria-label={range ? `${label} from ${Math.round(range[0])} to ${Math.round(range[1])} ${unit}` : `No ${label}`} height={SIGNAL_HEIGHT} style={SVG}>
        {dayLines}
        {messages.map(m => {
          const v = pick(m)
          return v == null ? null : (
            <circle key={m.id} cx={x(m.at)} cy={y(v)} r={3} fill={GREEN}>
              <title>{`${TIME.format(m.at)}: ${Math.round(v * 10) / 10} ${unit}`}</title>
            </circle>
          )
        })}
      </svg>
    </div>
  )
}

function Swatch({ color, label }: { color: string; label: string }) {
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: '0.3rem' }}>
      <span aria-hidden="true" style={{ width: 8, height: 8, borderRadius: 2, background: color, flexShrink: 0 }} />
      {label}
    </span>
  )
}
