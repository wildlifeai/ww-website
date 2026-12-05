// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// ProjectBulkActions: the selection toolbar of Settings > Projects (#657), after
// DeploymentBulkActions. Archive for the ticked active projects and Unarchive for the archived
// ones, shown only to a project admin of at least one of them; the demo gets neither. One confirm
// names the projects and the cameras still deployed in each, then one update runs as the user and
// an Undo toast reverses it. The rules and the write are lib/projectArchive.ts; what archiving does
// is in the guide, /guides/project-settings.
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { TriangleAlert } from 'lucide-react'
import { supabase } from '../../config/supabase'
import { useAuth } from '../../hooks/useAuth'
import { useProjectRoles } from '../../hooks/useProjectRoles'
import {
  archiveActions, archiveNotice, camerasDeployed, fetchOpenDeploymentCounts, setProjectsArchived, type ArchivableProject,
} from '../../lib/projectArchive'
import { ConfirmDialog } from '../common/ConfirmDialog'
import { showUndoToast } from '../common/undoToastBus'

interface Props {
  /** The ticked rows the table shows. */
  ticked: ArchivableProject[]
  onClear: () => void
  /** After a change or its undo, so the page reads the list again. */
  onChanged: () => void
}

const BAR: React.CSSProperties = {
  display: 'flex', alignItems: 'center', gap: '0.75rem', marginBottom: '0.75rem',
  padding: '0.5rem 0.75rem', borderRadius: 'var(--radius)',
  background: 'rgba(76,175,80,0.08)', border: '1px solid rgba(76,175,80,0.3)',
}

const SMALL: React.CSSProperties = { fontSize: '0.8rem', padding: '0.3rem 0.7rem' }

const plural = (n: number) => `${n} project${n === 1 ? '' : 's'}`

export function ProjectBulkActions({ ticked, onClear, onChanged }: Props) {
  const { isDemo } = useAuth()
  const roles = useProjectRoles()
  const [pending, setPending] = useState<{ archived: boolean; projects: ArchivableProject[] } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // The cameras still in the field, for the archive confirm only (decision 2: allowed, with a warning).
  const archivingIds = pending?.archived ? pending.projects.map(p => p.id) : []
  const deployed = useQuery({
    queryKey: ['projects', 'openDeployments', archivingIds],
    queryFn: () => fetchOpenDeploymentCounts(supabase, archivingIds),
    enabled: archivingIds.length > 0,
  })

  if (ticked.length === 0 || isDemo || roles.loading) return null
  const { archive, unarchive } = archiveActions(ticked, roles.isProjectAdmin)
  if (archive.length === 0 && unarchive.length === 0) return null

  const ask = (archived: boolean, projects: ArchivableProject[]) => { setError(null); setPending({ archived, projects }) }

  const confirm = async () => {
    if (!pending) return
    const { archived, projects } = pending
    const nameOf = (id: string) => projects.find(p => p.id === id)?.name ?? id
    setBusy(true)
    setError(null)
    try {
      const outcome = await setProjectsArchived(supabase, projects.map(p => p.id), archived)
      if (outcome.changed.length === 0) {
        setError(archiveNotice(archived, outcome, nameOf))
        return
      }
      setPending(null)
      onClear()
      onChanged()
      showUndoToast({
        message: archiveNotice(archived, outcome, nameOf),
        onUndo: async () => {
          await setProjectsArchived(supabase, outcome.changed, !archived)
          onChanged()
        },
      })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Nothing changed. Please try again.')
    } finally {
      setBusy(false)
    }
  }

  const counts = deployed.data ?? {}
  const archiving = pending?.archived ?? false
  const anyDeployed = archiving && !!pending?.projects.some(p => (counts[p.id] ?? 0) > 0)

  return (
    <div style={BAR}>
      <span style={{ fontSize: '0.82rem', fontWeight: 600 }}>{ticked.length} selected</span>
      {archive.length > 0 && (
        <button className="btn btn-warning" style={SMALL} onClick={() => ask(true, archive)}>Archive ({archive.length})</button>
      )}
      {unarchive.length > 0 && (
        <button className="btn btn-outline" style={SMALL} onClick={() => ask(false, unarchive)}>Unarchive ({unarchive.length})</button>
      )}
      <button
        onClick={onClear}
        style={{ marginLeft: 'auto', background: 'transparent', border: 'none', cursor: 'pointer', fontSize: '0.78rem', color: 'var(--text-muted)' }}
      >
        Clear
      </button>

      <ConfirmDialog
        open={!!pending}
        title={`${archiving ? 'Archive' : 'Unarchive'} ${plural(pending?.projects.length ?? 0)}`}
        confirmLabel={archiving ? 'Archive' : 'Unarchive'}
        busyLabel={archiving ? 'Archiving…' : 'Unarchiving…'}
        busy={busy}
        confirmDisabled={archiving && deployed.isPending}
        confirmClassName={archiving ? 'btn btn-warning' : 'btn'}
        error={error}
        onConfirm={confirm}
        onCancel={() => setPending(null)}
      >
        <p style={{ margin: 0 }}>
          {archiving
            ? 'They leave the project picker and Home, and take no uploads or AI runs. All their data is kept.'
            : 'They come back to the project picker and Home, and take uploads and AI runs again.'}
        </p>
        <ul style={{ margin: 0, paddingLeft: '1.25rem', maxHeight: 200, overflowY: 'auto' }}>
          {pending?.projects.map(p => (
            <li key={p.id}>
              {p.name}
              {archiving && (counts[p.id] ?? 0) > 0 && (
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.3rem', fontSize: '0.78rem' }}>
                  <TriangleAlert size={12} aria-hidden style={{ color: 'var(--warning)' }} />
                  {camerasDeployed(counts[p.id])}
                </div>
              )}
            </li>
          ))}
        </ul>
        {anyDeployed && (
          <p style={{ margin: 0, color: 'var(--text-muted)' }}>Their photos cannot be uploaded until you unarchive.</p>
        )}
        {archiving && deployed.isError && (
          <p style={{ margin: 0, color: 'var(--text-muted)' }}>Could not check which cameras are still deployed.</p>
        )}
      </ConfirmDialog>
    </div>
  )
}
