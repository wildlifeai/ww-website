// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// LiveViewPicture: the live view's left column (#400). The latest frame with the HM0360's motion
// grid over it, 16 columns by 15 rows, and under it the WAKE lamp and the motion status lines, as
// live_view.py shows them. With the grid off it is the plain picture. Until the first picture,
// the steps to it stand over the picture, or a warning when the camera does not answer (#528).
// Actual size draws the frame at its own size in screen pixels, scrolling when the column is
// narrower (#426).
import { useState, useSyncExternalStore, type ReactNode } from 'react'
import { Circle, CircleCheck, CircleDot, TriangleAlert } from 'lucide-react'
import { GRID_ROWS, MD_COLS, OP_MD_INTERVAL, actualSizeCss, gridCells } from '../../lib/liveView'
import { LIVE_VIEW_STALLED, LIVE_VIEW_WARNINGS, type LiveViewFrame, type LiveViewSnapshot } from '../../lib/liveViewSession'
import { CHECK, MONO } from './liveViewStyles'

const STEP_ICON = { done: CircleCheck, now: CircleDot, todo: Circle }

const GRID_LINES = [
  ...Array.from({ length: MD_COLS - 1 }, (_, i) => `M${i + 1} 0V${GRID_ROWS}`),
  ...Array.from({ length: GRID_ROWS - 1 }, (_, i) => `M0 ${i + 1}H${MD_COLS}`),
].join('')

/** devicePixelRatio, again whenever it changes (display scaling, zoom, another screen). */
function subscribePixelRatio(changed: () => void): () => void {
  let query: MediaQueryList | null = null
  function onChange() {
    watch()
    changed()
  }
  function watch() {
    query?.removeEventListener('change', onChange)
    query = window.matchMedia(`(resolution: ${window.devicePixelRatio}dppx)`)
    query.addEventListener('change', onChange)
  }
  watch()
  return () => query?.removeEventListener('change', onChange)
}

const pixelRatio = () => window.devicePixelRatio || 1

export function LiveViewPicture({ view }: { view: LiveViewSnapshot }) {
  const [actualSize, setActualSize] = useState(false)
  const ratio = useSyncExternalStore(subscribePixelRatio, pixelRatio)
  const size = actualSize ? actualSizeCss(view.frame?.width || 640, view.frame?.height || 480, ratio) : null
  return (
    <div style={{ flex: '1 1 360px', minWidth: 0, maxWidth: 640, display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
      <div style={size ? { overflow: 'auto' } : undefined}>
        <Picture frame={view.frame} showGrid={view.motionDetection} size={size}>
          <Overlay view={view} />
        </Picture>
      </div>
      <label style={{ ...CHECK, fontSize: '0.8125rem' }}>
        <input type="checkbox" checked={actualSize} onChange={e => setActualSize(e.target.checked)} />
        Actual size
      </label>
      {view.motionDetection ? <MotionStatus view={view} /> : (
        <p style={{ margin: 0, fontSize: '0.8125rem', color: 'var(--text-muted)' }}>
          No motion grid: plain live picture, a frame every {view.intervalMs} ms.
        </p>
      )}
    </div>
  )
}

/** Over the picture: why there is none, or the steps to the first one, and RESET if they stop. */
function Overlay({ view }: { view: LiveViewSnapshot }) {
  const { warning, steps, stalled } = view
  if (!warning && !steps) return null
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1rem', backgroundColor: 'rgba(0, 0, 0, 0.6)' }}>
      {warning ? (
        <p
          role="alert"
          style={{
            margin: 0, maxWidth: '24rem', display: 'flex', gap: '0.5rem', alignItems: 'flex-start', padding: '0.75rem 1rem',
            fontSize: '0.875rem', fontWeight: 500, color: 'var(--text-color)', backgroundColor: 'var(--surface)',
            border: '1px solid #f59e0b', borderRadius: 'var(--radius)',
          }}
        >
          <TriangleAlert size={16} color="#f59e0b" aria-hidden="true" style={{ flexShrink: 0, marginTop: 2 }} />
          {LIVE_VIEW_WARNINGS[warning]}
        </p>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', maxWidth: '24rem' }}>
          <ol aria-label="Starting the camera" style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: '0.375rem', fontSize: '0.875rem' }}>
            {steps?.map(step => {
              const Icon = STEP_ICON[step.state]
              return (
                <li
                  key={step.label}
                  aria-current={step.state === 'now' ? 'step' : undefined}
                  style={{
                    display: 'flex', alignItems: 'center', gap: '0.5rem',
                    color: step.state === 'todo' ? 'rgba(255, 255, 255, 0.55)' : '#fff', fontWeight: step.state === 'now' ? 600 : 400,
                  }}
                >
                  <Icon size={16} aria-hidden="true" color={step.state === 'done' ? '#4caf50' : 'currentColor'} />
                  {step.label}
                </li>
              )
            })}
          </ol>
          {stalled && <p role="status" style={{ margin: 0, fontSize: '0.875rem', color: '#fff' }}>{LIVE_VIEW_STALLED}</p>}
        </div>
      )}
    </div>
  )
}

/** The frame fills the column, or with a size (Actual size) is drawn at that CSS size. */
function Picture({ frame, showGrid, size, children }: {
  frame: LiveViewFrame | null
  showGrid: boolean
  size: { width: number; height: number } | null
  children: ReactNode
}) {
  const ratio = frame && frame.width > 0 && frame.height > 0 ? `${frame.width} / ${frame.height}` : '4 / 3'
  const grid = showGrid && frame?.cells ? gridCells(frame.cells) : null
  const box = size ? { width: size.width, height: size.height } : { width: '100%', aspectRatio: ratio }
  return (
    <div style={{ position: 'relative', ...box, backgroundColor: '#000', borderRadius: 'var(--radius)', overflow: 'hidden' }}>
      {frame && (
        <img
          src={`data:image/jpeg;base64,${frame.image}`}
          alt="What the camera sees now"
          width={frame.width || 640}
          height={frame.height || 480}
          style={{ position: 'absolute', inset: 0, width: '100%', height: '100%' }}
        />
      )}
      {grid && (
        <svg viewBox={`0 0 ${MD_COLS} ${GRID_ROWS}`} preserveAspectRatio="none" aria-hidden="true" style={{ position: 'absolute', inset: 0, width: '100%', height: '100%' }}>
          <path d={GRID_LINES} fill="none" stroke="rgba(0, 170, 255, 0.6)" strokeWidth={1} vectorEffect="non-scaling-stroke" />
          {grid.cells.map(c => (
            <rect
              key={`${c.row}-${c.col}`}
              x={c.col}
              y={c.row}
              width={1}
              height={1}
              fill="rgba(255, 40, 40, 0.2)"
              stroke="rgb(255, 40, 40)"
              strokeWidth={2}
              vectorEffect="non-scaling-stroke"
            />
          ))}
        </svg>
      )}
      {children}
    </div>
  )
}

function MotionStatus({ view }: { view: LiveViewSnapshot }) {
  const { frame, ops, md } = view
  const wake = frame?.wake ?? null
  const outside = frame?.cells ? gridCells(frame.cells).outside : 0
  const notes = [
    ops[10] === 0 ? 'The camera is switched off (op 10 is 0), so motion will not wake it.' : null,
    ops[OP_MD_INTERVAL] === 0 ? 'Motion detection is off on the camera (MD interval 0), so motion will not wake it.' : null,
    frame && !frame.cells ? 'These pictures carry no motion grid: the AI firmware on this camera does not send one. The guide "Tuning motion detection with the live view" says which firmware does.' : null,
  ].filter(n => n !== null)
  const lines = frame?.cells
    ? [
        ['motion', `${frame.cells.length} ${frame.cells.length === 1 ? 'cell' : 'cells'}${outside ? ` (+${outside} beyond row ${GRID_ROWS})` : ''}`],
        ['threshold', `${frame.threshold ?? '-'} (B ${frame.thresholdB ?? '-'})`],
        ['wake', wake === null ? '-' : wake ? 'YES' : 'no'],
        ['wakes', `${md.wakes} of ${md.frames} frames`],
      ]
    : [['motion', '-'], ['wakes', `${md.wakes} of ${md.frames} frames`]]

  return (
    <div style={{ display: 'flex', gap: '1rem', alignItems: 'flex-start', flexWrap: 'wrap', fontSize: '0.8125rem' }}>
      <div
        role="img"
        aria-label={wake === null ? 'Wake: not known yet' : wake ? 'This picture would wake the camera' : 'This picture would not wake the camera'}
        style={{
          padding: '0.5rem 1rem', fontWeight: 700, letterSpacing: '0.08em', borderRadius: 'var(--radius)',
          border: '1px solid var(--border)', backgroundColor: wake ? 'var(--danger)' : 'var(--surface)', color: wake ? 'var(--on-danger)' : 'var(--text-muted)',
        }}
      >
        WAKE
      </div>
      <dl style={{ ...MONO, margin: 0, display: 'grid', gridTemplateColumns: 'auto auto', columnGap: '0.75rem', rowGap: '0.125rem' }}>
        {lines.map(([k, v]) => (
          <div key={k} style={{ display: 'contents' }}>
            <dt style={{ color: 'var(--text-muted)' }}>{k}</dt>
            <dd style={{ margin: 0 }}>{v}</dd>
          </div>
        ))}
      </dl>
      {notes.map(note => (
        <p key={note} style={{ margin: 0, flexBasis: '100%', display: 'flex', gap: '0.375rem', alignItems: 'flex-start' }}>
          <TriangleAlert size={14} color="#f59e0b" aria-hidden="true" style={{ flexShrink: 0, marginTop: 2 }} />
          {note}
        </p>
      ))}
    </div>
  )
}
