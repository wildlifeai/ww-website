import { useEffect, useMemo, useState } from 'react'
import { apiClient } from '../lib/apiClient'
import { findAlreadyUploaded, type PrecheckBody, type PrecheckCandidate } from '../lib/alreadyUploaded'

const post = async (body: PrecheckBody): Promise<string[]> => {
  const res = await apiClient.post('/api/uploads/already-uploaded', body)
  return Array.isArray(res?.already_uploaded) ? res.already_uploaded : []
}

// A number per file object, so a new selection of as many photos is never taken for the last one.
const fileIds = new WeakMap<Blob, number>()
let nextFileId = 0
const fileId = (f: Blob): number => {
  let id = fileIds.get(f)
  if (id === undefined) {
    id = nextFileId++
    fileIds.set(f, id)
  }
  return id
}

/**
 * The selection places of the staged photos that are already uploaded (lib/alreadyUploaded).
 * `candidates` is null until the selection is ready to be checked. Empty while the check runs,
 * when it fails, and when nothing is uploaded yet, so the page shows nothing in those cases.
 */
export function useAlreadyUploaded(candidates: PrecheckCandidate[] | null): Set<number> {
  // The same photos in the same deployments are not checked twice when the page re-derives them.
  const key = useMemo(() => candidates?.map((c) => `${c.index}:${fileId(c.file)}:${c.deploymentId}`).join(',') ?? null, [candidates])
  const [result, setResult] = useState<{ key: string; found: Set<number> } | null>(null)

  useEffect(() => {
    if (!key || !candidates) return
    let cancelled = false
    void findAlreadyUploaded(candidates, post, () => cancelled).then((found) => {
      if (!cancelled) setResult({ key, found })
    })
    return () => { cancelled = true }
    // `candidates` is read through `key`, which changes whenever they do.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  return result && result.key === key ? result.found : EMPTY
}

const EMPTY = new Set<number>()
