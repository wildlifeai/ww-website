/**
 * Which of the staged photos are already uploaded, asked before the upload starts (#749).
 *
 * Each photo's key is the upload's own dedup key, `media.file_hash`: the SHA-256 of the photo's
 * bytes followed by its deployment id (backend `services/archive_names.compute_file_hash`).
 * The page hashes a small sample spread across the selection first and asks the server about
 * those. Only when the sample finds some does it hash the rest and ask about them, in requests of
 * at most REQUEST_SIZE hashes, so a new card costs one small request. The answer can only
 * undercount (a failed request finds nothing), and the upload's own dedup still runs.
 */

/** Photos hashed and asked about first. */
export const SAMPLE_SIZE = 20
/**
 * Hashes per request. The route takes up to 5,000 (backend `domain/upload_precheck.MAX_HASHES`),
 * but it looks them up 50 at a time, one database call each: 5,000 took longer than the API
 * gateway's 30 s on dev, whose database is far from the API, and the whole answer was lost. 500
 * is ten calls, a few seconds.
 */
export const REQUEST_SIZE = 500
/** Files read and hashed at the same time. */
const HASH_CONCURRENCY = 4

export interface PrecheckCandidate {
  /** The photo's place in the page's selection. */
  index: number
  file: Blob
  deploymentId: string
}

export interface PrecheckBody {
  deployments: { deployment_id: string; file_hashes: string[] }[]
}

/** Posts one request and returns the hashes the server says are already uploaded. */
export type PrecheckPost = (body: PrecheckBody) => Promise<string[]>

/** Up to `k` places in `0..n-1`, spread evenly and including the first and last. */
export function sampleIndices(n: number, k: number): number[] {
  if (n <= k) return Array.from({ length: n }, (_, i) => i)
  if (k <= 1) return k === 1 ? [0] : []
  const out = new Set<number>()
  for (let j = 0; j < k; j++) out.add(Math.round((j * (n - 1)) / (k - 1)))
  return [...out]
}

function toHex(buf: ArrayBuffer): string {
  return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, '0')).join('')
}

/** `media.file_hash` for one photo in one deployment. */
export async function uploadHash(file: Blob, deploymentId: string): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer())
  const id = new TextEncoder().encode(deploymentId)
  const joined = new Uint8Array(bytes.length + id.length)
  joined.set(bytes)
  joined.set(id, bytes.length)
  return toHex(await crypto.subtle.digest('SHA-256', joined))
}

/** The request bodies for these hashed photos, grouped by deployment, `size` hashes at most each. */
export function precheckBodies(items: { deploymentId: string; hash: string }[], size = REQUEST_SIZE): PrecheckBody[] {
  const bodies: PrecheckBody[] = []
  for (let i = 0; i < items.length; i += size) {
    const byDep = new Map<string, string[]>()
    for (const { deploymentId, hash } of items.slice(i, i + size)) {
      const list = byDep.get(deploymentId)
      if (list) list.push(hash)
      else byDep.set(deploymentId, [hash])
    }
    bodies.push({ deployments: [...byDep].map(([deployment_id, file_hashes]) => ({ deployment_id, file_hashes })) })
  }
  return bodies
}

async function hashAll(
  candidates: PrecheckCandidate[],
  cancelled: () => boolean,
): Promise<{ c: PrecheckCandidate; hash: string }[]> {
  const out: { c: PrecheckCandidate; hash: string }[] = []
  let next = 0
  const worker = async () => {
    while (next < candidates.length && !cancelled()) {
      const c = candidates[next++]
      try {
        out.push({ c, hash: await uploadHash(c.file, c.deploymentId) })
      } catch {
        // An unreadable file is simply not checked; the upload reports it as it does today.
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(HASH_CONCURRENCY, candidates.length) }, worker))
  return out
}

async function ask(
  hashed: { c: PrecheckCandidate; hash: string }[],
  post: PrecheckPost,
  cancelled: () => boolean,
  found: Set<number> = new Set(),
  onFound?: (found: Set<number>) => void,
): Promise<Set<number>> {
  const askOne = async (body: PrecheckBody) => {
    if (cancelled()) return
    let known: Set<string>
    try {
      known = new Set(await post(body))
    } catch {
      return
    }
    for (const { c, hash } of hashed) if (known.has(hash)) found.add(c.index)
    if (!cancelled()) onFound?.(new Set(found))
  }
  // One request at a time, on purpose: a large card never sends the database several at once.
  const bodies = precheckBodies(hashed.map(({ c, hash }) => ({ deploymentId: c.deploymentId, hash })))
  await bodies.reduce((prev, body) => prev.then(() => askOne(body)), Promise.resolve())
  return found
}

/**
 * The selection places of the candidates that are already uploaded. Empty when the sample finds
 * none, so the rest of the selection is never read for it. `onFound` hears the places found so
 * far after each answer: a large card takes a minute or more, and the page shows them as they come.
 */
export async function findAlreadyUploaded(
  candidates: PrecheckCandidate[],
  post: PrecheckPost,
  cancelled: () => boolean = () => false,
  onFound?: (found: Set<number>) => void,
): Promise<Set<number>> {
  if (candidates.length === 0) return new Set()
  const picked = new Set(sampleIndices(candidates.length, SAMPLE_SIZE))
  const sample = candidates.filter((_, i) => picked.has(i))
  const found = await ask(await hashAll(sample, cancelled), post, cancelled, new Set(), onFound)
  if (found.size === 0 || cancelled()) return found
  const rest = candidates.filter((_, i) => !picked.has(i))
  return ask(await hashAll(rest, cancelled), post, cancelled, found, onFound)
}
