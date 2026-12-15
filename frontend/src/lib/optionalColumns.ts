/**
 * Reads that name columns one database may not have yet.
 *
 * A ww-backend change reaches dev before it reaches staging, which production reads, so a page
 * that names a new column would fail on production until the next promotion. Such a read is made
 * twice over: once with the new columns, and if PostgREST answers that a column does not exist
 * (Postgres code 42703), again without them. The answer is kept for the session under the change's
 * key, so production asks the failing way once, not on every read.
 *
 * Keys in use: `location_change` (`deployments.location_changed_by`, `location_changed_at`,
 * ww-backend#416, ww-website#582); `restoration_site` (`projects.restoration_site`, ww-backend#442,
 * ww-website#374). A key can go once ww-backend's promotion has put its columns on staging:
 * `lorawan_signal` (ww-backend#414, ww-website#578) went with ww-website#579.
 */

/** A supabase-js answer: what every read here returns. */
interface Answer {
  error: { code?: string; message: string } | null
}

const missing = new Set<string>()

/** PostgREST's answer when a select names a column the table or view does not have. */
export function isUndefinedColumn(error: Answer['error'] | undefined): boolean {
  return error?.code === '42703'
}

/**
 * `read(true)`, the read with the columns of change `key`; when the database has no such column,
 * `read(false)`, now and for the rest of the session.
 */
export async function withOptionalColumns<R extends Answer>(
  key: string, read: (withColumns: boolean) => PromiseLike<R>,
): Promise<R> {
  if (!missing.has(key)) {
    const answer = await read(true)
    if (!isUndefinedColumn(answer.error)) return answer
    missing.add(key)
  }
  return read(false)
}

/** Forget what was learnt, for tests. */
export function resetOptionalColumns(): void {
  missing.clear()
}
