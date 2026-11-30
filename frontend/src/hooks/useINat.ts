/* eslint-disable react-hooks/set-state-in-effect */
import { useState, useEffect, useCallback } from 'react'
import { apiClient } from '../lib/apiClient'
import { isFeatureDisabled } from '../lib/featureFlags'
import { publishInRounds, type INatPublishResult, type PublishProgress } from '../lib/inatPublishRounds'

export type { INatPublishResult }

/**
 * useINat — iNaturalist connection status + publish action for the web app.
 *
 * - `connected` / `username`: from GET /api/inat/status
 * - `enabled`: false when FF_INAT_ENABLED is off (the status route answers FEATURE_DISABLED)
 * - `publish(mediaIds, opts)`: POST /api/inat/publish (burst-consolidated upload), in rounds
 *   until every photo is reached (lib/inatPublishRounds.ts), `opts.onProgress` after each,
 *   answering once for them all
 * - `sync()`: POST /api/inat/sync starts a job and answers with its id; follow it with useJob
 */

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function unwrap(r: any) { return r?.data ?? r }

export function useINat() {
  const [connected, setConnected] = useState<boolean | null>(null)
  const [username, setUsername] = useState<string | null>(null)
  const [enabled, setEnabled] = useState(true)

  const refresh = useCallback(async () => {
    try {
      const d = unwrap(await apiClient.get('/api/inat/status'))
      setConnected(!!d.connected)
      setUsername(d.inat_username ?? null)
    } catch (e) {
      if (isFeatureDisabled(e)) setEnabled(false)
      setConnected(false)
    }
  }, [])

  useEffect(() => { refresh() }, [refresh])

  // Pathway 2: connect with a personal API token the user pastes from
  // https://www.inaturalist.org/users/api_token (no OAuth app / callback needed).
  const setToken = useCallback(async (apiToken: string) => {
    const d = unwrap(await apiClient.post('/api/inat/token', { api_token: apiToken.trim() }))
    setConnected(!!d.connected)
    setUsername(d.inat_username ?? null)
  }, [])

  const disconnect = useCallback(async () => {
    await apiClient.post('/api/inat/disconnect')
    setConnected(false)
    setUsername(null)
  }, [])

  const publish = useCallback(async (
    mediaIds: string[],
    opts?: { gap_seconds?: number; geoprivacy?: string; onProgress?: PublishProgress },
  ): Promise<INatPublishResult> => {
    return publishInRounds(async ids => unwrap(await apiClient.post('/api/inat/publish', {
      media_ids: ids,
      gap_seconds: opts?.gap_seconds ?? 60,
      geoprivacy: opts?.geoprivacy ?? 'obscured',
    })), mediaIds, opts?.onProgress)
  }, [])

  // Pull community identifications from iNat back into WW (updates badges): the job's id.
  const sync = useCallback(async (): Promise<string> => {
    return unwrap(await apiClient.post('/api/inat/sync')).job_id
  }, [])

  return { connected, username, enabled, setToken, disconnect, publish, sync, refresh }
}
