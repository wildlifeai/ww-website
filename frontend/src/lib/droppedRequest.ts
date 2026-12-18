/**
 * Sending a request again when the connection to the API drops.
 *
 * A batch of a large upload sometimes gets no HTTP answer the browser can read: the connection
 * was reset, or a gateway answered 502, 503 or 504 without CORS headers, which `fetch` reports
 * as a network error. apiClient turns both into `NETWORK_ERROR`; a readable gateway error is
 * `HTTP_502` to `HTTP_504`, and a presigned POST to S3 that never got an answer is fetch's own
 * TypeError. Before this, such a batch was failed at once and its photos had to be uploaded again
 * by hand. Sending it again is safe: the upload endpoint skips photos it has already registered,
 * so a batch the server did take before the answer was lost costs nothing the second time.
 */

/** The waits, in seconds, before each new try; the error is thrown after the last. */
export const DROPPED_REQUEST_WAITS = [5, 15, 45]

const DROPPED_CODES = new Set(['NETWORK_ERROR', 'HTTP_502', 'HTTP_503', 'HTTP_504'])

/** True when the request got no usable answer: worth sending again. */
export function isDropped(e: unknown): boolean {
  if (e instanceof TypeError) return true
  const code = (e as { code?: string } | null)?.code
  return typeof code === 'string' && DROPPED_CODES.has(code)
}

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** `send()`, sent again after each dropped connection, with `onWait` told the wait and the try first. */
export async function resendWhileDropped<T>(
  send: () => Promise<T>,
  onWait?: (seconds: number, attempt: number) => void,
  sleep: (ms: number) => Promise<void> = wait,
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await send()
    } catch (e) {
      if (!isDropped(e) || attempt >= DROPPED_REQUEST_WAITS.length) throw e
      const seconds = DROPPED_REQUEST_WAITS[attempt]
      onWait?.(seconds, attempt + 2)
      await sleep(seconds * 1000)
    }
  }
}
