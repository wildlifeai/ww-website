// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// LiveViewControls: the live view's Controls tab (#400), as live_view.py lays them out. Free run,
// Stop and One image, with the frames left while they wait for a burst (#426); Save frame; the
// frame interval, hidden while the HM0360's frames follow the MD interval (#744); the motion grid
// switch with the three motion op params, written to the camera and shown once it confirms them;
// Keep awake, whose untick stops Free run.
import { useState } from 'react'
import {
  HM0360_MAX_INTERVAL_MS, MAX_FRAME_INTERVAL_MS, MIN_FRAME_INTERVAL_MS, MIN_MD_INTERVAL_MS, OP_MD_INTERVAL, OP_RANGE,
  OP_SENSITIVITY, OP_THRESHOLD, validFrameInterval, validOpValue, type MotionOp,
} from '../../lib/liveView'
import { liveViewFramesToGo, type LiveViewSnapshot, type RunMode } from '../../lib/liveViewSession'
import { saveFrame } from './liveViewSave'
import { CHECK, INPUT, ROW, SECTION, SECTION_TITLE } from './liveViewStyles'

const MD_INTERVAL_RANGE = `0 turns motion detection off. Otherwise ${MIN_MD_INTERVAL_MS} to ${HM0360_MAX_INTERVAL_MS} ms; the app uses 1000.`
const SENSITIVITY = [{ value: 1, label: 'Low' }, { value: 2, label: 'Medium' }, { value: 3, label: 'High' }]
const RUN: { mode: RunMode; label: string }[] = [
  { mode: 'free', label: 'Free run' }, { mode: 'paused', label: 'Stop' }, { mode: 'one', label: 'One image' },
]

export interface ControlActions {
  freeRun: () => void
  pause: () => void
  oneImage: () => void
  setOp: (op: MotionOp, value: number) => void
  setFrameInterval: (ms: number) => void
  setMotionDetection: (on: boolean) => void
  setKeepAwake: (on: boolean) => void
}

export function LiveViewControls({ view, actions }: {
  view: LiveViewSnapshot
  actions: ControlActions
}) {
  const [withGrid, setWithGrid] = useState(false)
  const live = view.phase !== 'stopping' && view.phase !== 'stopped'
  const toGo = liveViewFramesToGo(view)
  const run = { free: actions.freeRun, paused: actions.pause, one: actions.oneImage }
  const { ops, pendingOps } = view
  const op = (n: MotionOp) => pendingOps[n] ?? ops[n]
  // With the grid on, the HM0360 takes its frames at the MD interval: one box, not two.
  const followsMdInterval = view.motionDetection && view.camera === 'HM0360'

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.25rem', fontSize: '0.8125rem' }}>
      <section style={SECTION}>
        <h3 style={SECTION_TITLE}>Run</h3>
        <div style={ROW}>
          {RUN.map(r => (
            <button
              key={r.mode}
              type="button"
              className={view.runMode === r.mode ? 'btn' : 'btn btn-outline'}
              aria-pressed={view.runMode === r.mode}
              disabled={!live}
              onClick={run[r.mode]}
            >
              {r.label}
            </button>
          ))}
          {toGo && <span style={{ color: 'var(--text-muted)' }}>{toGo}</span>}
        </div>
        <div style={ROW}>
          <button type="button" className="btn btn-outline" disabled={!view.frame} onClick={() => view.frame && void saveFrame(view.frame, withGrid)}>
            Save frame
          </button>
          <label style={CHECK}>
            <input type="checkbox" checked={withGrid} onChange={e => setWithGrid(e.target.checked)} />
            with the grid
          </label>
        </div>
        {!followsMdInterval && (
          <NumberBox
            label={`Frame interval (ms, ${view.intervalSet ? 'set here' : 'default'})`}
            value={view.intervalMs}
            min={MIN_FRAME_INTERVAL_MS}
            max={MAX_FRAME_INTERVAL_MS}
            valid={validFrameInterval}
            range={`${MIN_FRAME_INTERVAL_MS} to ${MAX_FRAME_INTERVAL_MS}`}
            disabled={!live}
            onSet={actions.setFrameInterval}
          />
        )}
      </section>

      <section style={SECTION}>
        <label style={{ ...CHECK, fontWeight: 600 }}>
          <input type="checkbox" checked={view.motionDetection} disabled={!live} onChange={e => actions.setMotionDetection(e.target.checked)} />
          Show motion grid
        </label>
        {view.motionDetection && (
          <>
            <fieldset style={{ border: 'none', margin: 0, padding: 0 }}>
              <legend style={{ fontWeight: 500, marginBottom: '0.25rem', padding: 0 }}>Sensitivity</legend>
              <div style={ROW}>
                {SENSITIVITY.map(s => (
                  <label key={s.value} style={CHECK}>
                    <input
                      type="radio"
                      name="md-sensitivity"
                      checked={op(OP_SENSITIVITY) === s.value}
                      disabled={!live || ops[OP_SENSITIVITY] === undefined || pendingOps[OP_SENSITIVITY] !== undefined}
                      onChange={() => actions.setOp(OP_SENSITIVITY, s.value)}
                    />
                    {s.label}
                  </label>
                ))}
              </div>
            </fieldset>
            <OpBox label="Wake threshold (cells)" op={OP_THRESHOLD} view={view} live={live} onSet={actions.setOp} />
            <OpBox label="MD interval (ms, 0 = off)" op={OP_MD_INTERVAL} view={view} live={live} onSet={actions.setOp} />
            {view.opNotice && <p role="alert" style={{ margin: 0, color: '#ef4444' }}>{view.opNotice}</p>}
            {view.device.sd === 'failed' && (
              <p style={{ margin: 0, color: 'var(--text-muted)' }}>No SD card: a change here is lost when the camera restarts.</p>
            )}
          </>
        )}
      </section>

      <label style={CHECK}>
        <input type="checkbox" checked={view.keepAwake} disabled={!live} onChange={e => actions.setKeepAwake(e.target.checked)} />
        Keep awake
      </label>
    </div>
  )
}

/** A motion op: the value being written until the camera confirms it, then the camera's own. */
function OpBox({ label, op, view, live, onSet }: {
  label: string
  op: MotionOp
  view: LiveViewSnapshot
  live: boolean
  onSet: (op: MotionOp, value: number) => void
}) {
  const [min, max] = OP_RANGE[op]
  const pending = view.pendingOps[op]
  const value = pending ?? view.ops[op]
  return (
    <NumberBox
      label={label}
      value={value}
      min={min}
      max={max}
      valid={v => validOpValue(op, v)}
      range={op === OP_MD_INTERVAL ? MD_INTERVAL_RANGE : `${min} to ${max}`}
      disabled={!live || value === undefined || pending !== undefined}
      onSet={v => onSet(op, v)}
    />
  )
}

/** A number the camera holds: typed freely, sent on Enter or leaving the box, then shown as the
 *  camera reports it, so a refused value goes back to the camera's. One that is not `valid` stays
 *  in the box with `range` under it. */
function NumberBox({ label, value, min, max, valid, range, disabled, onSet }: {
  label: string
  value: number | undefined
  min: number
  max: number
  valid: (value: number) => boolean
  range: string
  disabled: boolean
  onSet: (value: number) => void
}) {
  const [draft, setDraft] = useState<string | null>(null)
  const typed = draft === null || draft.trim() === '' ? null : Number(draft)
  const outOfRange = typed !== null && !valid(typed)
  const commit = () => {
    if (draft === null || outOfRange) return
    setDraft(null)
    if (typed !== null && typed !== value) onSet(typed)
  }
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontWeight: 500 }}>
      {label}
      <input
        type="number"
        min={min}
        max={max}
        step={1}
        value={draft ?? value ?? ''}
        disabled={disabled}
        onChange={e => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={e => { if (e.key === 'Enter') commit() }}
        aria-invalid={outOfRange || undefined}
        style={INPUT}
      />
      {outOfRange && <span role="alert" style={{ fontWeight: 400, color: '#ef4444' }}>{range}</span>}
    </label>
  )
}
