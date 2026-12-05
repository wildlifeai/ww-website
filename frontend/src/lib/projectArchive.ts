// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Archive and unarchive projects in bulk from Settings (#657). An archived project leaves the
// project picker and Home, and the API refuses new uploads and AI runs in it (409
// PROJECT_ARCHIVED); its data stays. The write runs as the signed-in user, as lib/projectDetails.ts
// does: the projects UPDATE policy lets a project_admin of the project, or a ww_admin, change it,
// and turns anyone else's update into 0 rows with no error. So one update covers every ticked
// project and asks for the changed ids back; an id missing from the answer was refused. Both
// columns are written, as the mobile app writes them: it lists only `is_active` projects.
import type { SupabaseClient } from '@supabase/supabase-js'
import { PAGE_SIZE } from './liveObservations'

export interface ArchivableProject {
  id: string
  name: string
  is_archived: boolean
}

export interface ArchiveOutcome {
  /** The ids the update changed, in the order asked. */
  changed: string[]
  /** The ids it left alone: the user is not a project admin of them. */
  refused: string[]
}

/** Project ids per request, so the `in` filter stays well inside a URL. */
const ID_CHUNK = 100

const verb = (archived: boolean) => (archived ? 'archived' : 'unarchived')

/**
 * What the toolbar offers for the ticked projects: Archive for the active ones and Unarchive for
 * the archived ones. Neither unless the user is a project admin of at least one of them; the
 * others go in the update too, and the notice names them.
 */
export function archiveActions(
  ticked: ArchivableProject[],
  isProjectAdmin: (projectId: string) => boolean,
): { archive: ArchivableProject[]; unarchive: ArchivableProject[] } {
  if (!ticked.some(p => isProjectAdmin(p.id))) return { archive: [], unarchive: [] }
  return { archive: ticked.filter(p => !p.is_archived), unarchive: ticked.filter(p => p.is_archived) }
}

/** Archive (or unarchive) the projects in one update as the user; throws a message to show. */
export async function setProjectsArchived(db: SupabaseClient, ids: string[], archived: boolean): Promise<ArchiveOutcome> {
  if (ids.length === 0) return { changed: [], refused: [] }
  const { data, error } = await db
    .from('projects')
    .update({ is_archived: archived, is_active: !archived })
    .in('id', ids)
    .select('id')
  if (error) throw new Error(`Not ${verb(archived)}: ${error.message}`)
  const back = new Set(((data ?? []) as { id: string }[]).map(r => r.id))
  return { changed: ids.filter(id => back.has(id)), refused: ids.filter(id => !back.has(id)) }
}

const projects = (n: number) => `${n} project${n === 1 ? '' : 's'}`

function names(list: string[]): string {
  return list.length <= 3 ? list.join(', ') : `${list.slice(0, 3).join(', ')} and ${list.length - 3} more`
}

/** "Archived 3 projects", then what was left alone and why, by name. */
export function archiveNotice(archived: boolean, outcome: ArchiveOutcome, nameOf: (id: string) => string): string {
  const refused = outcome.refused.length
    ? `${outcome.refused.length} not ${verb(archived)} (${names(outcome.refused.map(nameOf))}): needs a project admin.`
    : ''
  if (outcome.changed.length === 0) return refused
  const done = `${archived ? 'Archived' : 'Unarchived'} ${projects(outcome.changed.length)}.`
  return refused ? `${done} ${refused}` : done
}

/** How many open deployments (live, not ended) each project has: its cameras still in the field. */
export async function fetchOpenDeploymentCounts(db: SupabaseClient, projectIds: string[]): Promise<Record<string, number>> {
  const counts: Record<string, number> = {}
  for (let c = 0; c < projectIds.length; c += ID_CHUNK) {
    const chunk = projectIds.slice(c, c + ID_CHUNK)
    for (let from = 0; ; from += PAGE_SIZE) {
      const { data, error } = await db
        .from('deployments')
        .select('project_id')
        .in('project_id', chunk)
        .is('deployment_end', null)
        .is('deleted_at', null)
        .order('id')
        .range(from, from + PAGE_SIZE - 1)
      if (error) throw new Error(error.message)
      const rows = (data ?? []) as { project_id: string }[]
      for (const r of rows) counts[r.project_id] = (counts[r.project_id] ?? 0) + 1
      if (rows.length < PAGE_SIZE) break
    }
  }
  return counts
}

export const camerasDeployed = (n: number) => `${n} camera${n === 1 ? '' : 's'} still deployed`
