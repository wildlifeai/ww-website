// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// EditLocationDialog: correct one deployment's location (#288, #582), from Insights > Deployments,
// the Insights map's list of deployments without GPS, and a camera picked on the Realtime page.
// Any member of the deployment's project may correct it, an ended deployment too. The pin map
// (LocationPinMap, loaded lazily) and the fields edit the same point; more than FAR_METRES from
// the saved point, the dialog says a moved camera is a new deployment. "Back to the phone's fix"
// puts back the app's own fix from location_data. The save goes through lib/deploymentLocation,
// then the row is read again, so the form shows what the database holds: the time zone recomputed
// from the coordinates, and who changed the location last where the database records it.
import { lazy, Suspense, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Check, MapPin, TriangleAlert } from 'lucide-react'
import { Modal } from '../ui/Modal'
import { supabase } from '../../config/supabase'
import { useAuth } from '../../hooks/useAuth'
import { useProjectMembers } from '../../hooks/useProjectMembers'
import {
  accuracyIsStale, buildLocationPayload, changedLabel, farFromSaved, fetchDeploymentLocation, formFromLocation,
  formFromPhoneFix, formPoint, formWithPoint, phoneFix, saveDeploymentLocation, storedPoint, validateLocation,
  FAR_METRES, type DeploymentLocation, type LocationForm,
} from '../../lib/deploymentLocation'

const LocationPinMap = lazy(() => import('./LocationPinMap').then(m => ({ default: m.LocationPinMap })))

interface Props {
  deploymentId: string
  /** `changed` is true when a save went through, so the caller can refetch its list. */
  onClose: (changed: boolean) => void
}

const INPUT: React.CSSProperties = {
  width: '100%', padding: '0.4rem 0.55rem', borderRadius: 'var(--radius)', border: '1px solid var(--border)',
  backgroundColor: 'var(--surface)', color: 'var(--text-color)', fontSize: '0.8125rem', boxSizing: 'border-box',
}
const LABEL: React.CSSProperties = { display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.8125rem', fontWeight: 500 }
const ROW2: React.CSSProperties = { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.75rem' }
const NOTE: React.CSSProperties = { fontSize: '0.75rem', fontWeight: 400, color: 'var(--text-muted)' }
const ERROR: React.CSSProperties = { fontSize: '0.75rem', fontWeight: 400, color: 'var(--error, #ef4444)' }
const BTN: React.CSSProperties = {
  padding: '0.4rem 0.9rem', fontSize: '0.8125rem', borderRadius: 'var(--radius)', cursor: 'pointer',
  border: '1px solid var(--border)', background: 'transparent', color: 'var(--text-color)',
}
const WARN: React.CSSProperties = {
  display: 'flex', alignItems: 'flex-start', gap: '0.4rem', padding: '0.5rem 0.65rem', borderRadius: 'var(--radius)',
  background: 'rgba(245,158,11,0.12)', fontSize: '0.8125rem',
}
const LINK_BTN: React.CSSProperties = {
  display: 'inline-flex', alignItems: 'center', gap: '0.25rem', padding: 0,
  border: 'none', background: 'none', color: 'var(--primary)', cursor: 'pointer', fontSize: '0.8125rem',
}
const MAP_HEIGHT = 262

/** How the last save went: stored, or a later correction made in the app stands instead. */
type Outcome = 'saved' | 'superseded' | null

export function EditLocationDialog({ deploymentId, onClose }: Props) {
  const [outcome, setOutcome] = useState<Outcome>(null)
  const query = useQuery({
    queryKey: ['deployment-location', deploymentId],
    queryFn: () => fetchDeploymentLocation(supabase, deploymentId),
    staleTime: 0,
    gcTime: 0,
  })
  const close = () => onClose(outcome != null)

  let body: React.ReactNode
  if (query.isPending) body = <p style={NOTE}>Loading…</p>
  else if (query.isError) body = <p style={ERROR}>{query.error.message}</p>
  else if (!query.data) body = <p style={NOTE}>This deployment is not available to you.</p>
  else {
    body = (
      // A fresh read after a save remounts the form, so it shows what the database holds.
      <LocationFields
        key={query.dataUpdatedAt}
        stored={query.data}
        outcome={outcome}
        onSaved={async applied => { setOutcome(applied ? 'saved' : 'superseded'); await query.refetch() }}
        onCancel={close}
      />
    )
  }

  return <Modal open onClose={close} title="Edit location" size="md">{body}</Modal>
}

/**
 * A picked camera's Edit location on the Realtime page: the camera's name and the button that opens
 * the dialog. The caller shows it only to a member of the camera's project, outside the demo.
 */
export function EditLocationButton({ deploymentId, name, onEdited }: {
  deploymentId: string
  name: string
  onEdited: () => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', marginBottom: '1.25rem', fontSize: '0.8125rem' }}>
      <strong>{name}</strong>
      <button type="button" onClick={() => setOpen(true)} style={LINK_BTN}>
        <MapPin size={12} aria-hidden />Edit location
      </button>
      {open && <EditLocationDialog deploymentId={deploymentId} onClose={changed => { setOpen(false); if (changed) onEdited() }} />}
    </div>
  )
}

/** "Changed by Ana Smith on 6 Dec 2026", where the database records the last correction. */
function LastChange({ stored }: { stored: DeploymentLocation }) {
  const { user } = useAuth()
  const by = stored.location_changed_by ?? null
  const self = !!by && by === user?.id
  // Names come from the project's member list; someone since removed shows as a date only.
  const members = useProjectMembers(by && !self ? stored.project_id : '')
  if (!stored.location_changed_at || (by && !self && members.isPending)) return null
  const name = self ? 'you' : members.data?.find(m => m.id === by)?.name || null
  return <div style={NOTE}>{changedLabel(stored.location_changed_at, name)}</div>
}

function LocationFields({ stored, outcome, onSaved, onCancel }: {
  stored: DeploymentLocation
  outcome: Outcome
  onSaved: (applied: boolean) => Promise<void>
  onCancel: () => void
}) {
  const [form, setForm] = useState<LocationForm>(() => formFromLocation(stored))
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const initial = formFromLocation(stored)
  const dirty = (Object.keys(form) as (keyof LocationForm)[]).some(k => form[k] !== initial[k])
  const errors = validateLocation(form)
  const valid = Object.keys(errors).length === 0
  const accuracyCleared = accuracyIsStale(form, stored)
  const point = formPoint(form)
  const fix = phoneFix(stored.location_data)
  const atFix = !!fix && form.latitude === String(fix.latitude) && form.longitude === String(fix.longitude)

  const set = (k: keyof LocationForm) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
    const value = e.target.value
    setForm(f => ({ ...f, [k]: value }))
  }

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!valid || !dirty) return
    setSaving(true)
    setError(null)
    try {
      const result = await saveDeploymentLocation(stored.id, buildLocationPayload(form, stored))
      await onSaved(result.applied)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Not saved.')
    } finally {
      setSaving(false)
    }
  }

  const field = (k: keyof LocationForm, label: string, extra?: React.ReactNode) => (
    <label style={LABEL}>
      {label}
      <input type="text" inputMode="decimal" value={form[k]} onChange={set(k)} aria-invalid={!!errors[k]} style={INPUT} />
      {errors[k] && <span style={ERROR}>{errors[k]}</span>}
      {extra}
    </label>
  )

  return (
    <form onSubmit={submit} style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
      <label style={LABEL}>
        Location name
        <input type="text" value={form.name} onChange={set('name')} aria-invalid={!!errors.name} style={INPUT} />
        {errors.name && <span style={ERROR}>{errors.name}</span>}
      </label>
      <label style={LABEL}>
        Description
        <textarea value={form.description} onChange={set('description')} rows={2} style={{ ...INPUT, resize: 'vertical' }} />
      </label>
      <Suspense fallback={<div style={{ height: MAP_HEIGHT, borderRadius: 'var(--radius)', border: '1px solid var(--border)' }} />}>
        <LocationPinMap point={point} saved={storedPoint(stored)} fallback={fix} onChange={p => setForm(f => formWithPoint(f, p))} />
      </Suspense>
      <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
        <span style={NOTE}>Drag the pin or click the map, or type the coordinates.</span>
        {fix && (
          <button type="button" onClick={() => setForm(f => formFromPhoneFix(f, fix))} disabled={atFix} style={{ ...BTN, marginLeft: 'auto', padding: '0.25rem 0.6rem', opacity: atFix ? 0.6 : 1 }}>
            Back to the phone's fix
          </button>
        )}
      </div>
      {farFromSaved(form, stored) && (
        <div role="status" style={WARN}>
          <TriangleAlert size={15} color="#f59e0b" aria-hidden style={{ flexShrink: 0, marginTop: 1 }} />
          More than {FAR_METRES} m from the saved point. If the camera was moved, end this deployment and start a new one.
        </div>
      )}
      <div style={ROW2}>
        {field('latitude', 'Latitude')}
        {field('longitude', 'Longitude')}
      </div>
      <div style={ROW2}>
        {field('altitude', 'Altitude (m)')}
        {field('accuracy', 'Accuracy (m)', accuracyCleared && <span style={NOTE}>Cleared on save: it was for the old point.</span>)}
      </div>
      <div style={NOTE}>Time zone: {stored.timezone ?? 'none'}. It follows the coordinates when you save.</div>
      <LastChange stored={stored} />

      {error && <div style={ERROR}>{error}</div>}
      {outcome === 'saved' && !dirty && !error && <div style={{ display: 'flex', alignItems: 'center', gap: '0.25rem', fontSize: '0.8125rem', color: 'var(--success, #10b981)' }}><Check size={14} aria-hidden />Saved</div>}
      {outcome === 'superseded' && !dirty && !error && <div role="status" style={WARN}>Not applied: a later correction, made in the app, stands. It is shown here.</div>}

      <div style={{ display: 'flex', gap: '0.5rem', justifyContent: 'flex-end' }}>
        <button type="button" onClick={onCancel} style={BTN}>{outcome && !dirty ? 'Close' : 'Cancel'}</button>
        <button type="submit" className="btn" disabled={!valid || !dirty || saving} style={{ fontSize: '0.8125rem', padding: '0.4rem 0.9rem', opacity: !valid || !dirty || saving ? 0.6 : 1 }}>
          {saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </form>
  )
}
