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

/** What the check has found so far, and whether it is still asking. */
export interface AlreadyUploaded {
  found: Set<number>
  checking: boolean
}

/**
 * The selection places of the staged photos that are already uploaded (lib/alreadyUploaded).
 * `candidates` is null until the selection is ready to be checked. `found` grows as the answers
 * come in, and is empty when the check fails or nothing is uploaded yet; `checking` is true from
 * the start of a check to its last answer, so the page can say it is still looking.
 */
export function useAlreadyUploaded(candidates: PrecheckCandidate[] | null): AlreadyUploaded {
  // The same photos in the same deployments are not checked twice when the page re-derives them.
  const key = useMemo(() => candidates?.map((c) => `${c.index}:${fileId(c.file)}:${c.deploymentId}`).join(',') ?? null, [candidates])
  const [result, setResult] = useState<{ key: string; found: Set<number>; done: boolean } | null>(null)

  useEffect(() => {
    if (!key || !candidates) return
    let cancelled = false
    void findAlreadyUploaded(candidates, post, () => cancelled, (found) => {
      if (!cancelled) setResult({ key, found, done: false })
    }).then((found) => {
      if (!cancelled) setResult({ key, found, done: true })
    }, () => {
      // It catches its own failures; should one escape, the check ends with nothing found
      // rather than holding the Upload button for good.
      if (!cancelled) setResult({ key, found: EMPTY, done: true })
    })
    return () => { cancelled = true }
    // `candidates` is read through `key`, which changes whenever they do.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  const mine = result && result.key === key ? result : null
  return { found: mine?.found ?? EMPTY, checking: !!key && !mine?.done }
}

const EMPTY = new Set<number>()
