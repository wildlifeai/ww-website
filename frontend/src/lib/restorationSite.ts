// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Whether a project is a restoration site (#374), for the GBF report's Target 2. Its admins say
// so: read and written straight on projects, where projects_update_policy lets only a project
// admin or ww_admin write. The column came with ww-backend#442, so a database before it answers
// null (`withOptionalColumns`, key `restoration_site`) and the switch stays hidden.
import type { SupabaseClient } from '@supabase/supabase-js'
import { withOptionalColumns } from './optionalColumns'
import { NOT_ALLOWED } from './projectDetails'

interface Row { restoration_site?: boolean }

/** Whether the project is a restoration site; null where the database has no such column, or the user cannot see the project. */
export async function fetchRestorationSite(db: Pick<SupabaseClient, 'from'>, projectId: string): Promise<boolean | null> {
  const { data, error } = await withOptionalColumns('restoration_site', withColumn =>
    db.from('projects').select(withColumn ? 'id, restoration_site' : 'id').eq('id', projectId).maybeSingle())
  if (error) throw new Error(error.message)
  const flag = (data as Row | null)?.restoration_site
  return typeof flag === 'boolean' ? flag : null
}

/** Saves the switch and returns what the database holds; throws a message the user can read. */
export async function saveRestorationSite(db: Pick<SupabaseClient, 'from'>, projectId: string, value: boolean): Promise<boolean> {
  const { data, error } = await db.from('projects').update({ restoration_site: value }).eq('id', projectId).select('restoration_site')
  if (error) throw new Error(error.code === '42501' ? NOT_ALLOWED : `Not saved: ${error.message}`)
  const saved = (data as Row[] | null)?.[0]
  if (!saved) throw new Error(NOT_ALLOWED)
  return saved.restoration_site === true
}
