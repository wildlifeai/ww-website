/**
 * Sending a request again when the API refuses it for its rate limit (#647).
 *
 * The API's 429 carries `code` RATE_LIMITED and `retry_after`, the seconds until its limit lets the
 * caller's next call through (backend/app/middleware/rate_limit.py). The same request goes again
 * after that wait: an upload's files are in S3 already and are not sent twice.
 */

/** Waits before the request's error is thrown after all. */
export const MAX_RATE_LIMIT_WAITS = 10

/** The wait when a 429 names none: a gateway's, or an API from before #647. */
export const DEFAULT_RETRY_AFTER_SECONDS = 60

type RateLimitedError = { code?: string; retryAfter?: number }

function isRateLimited(e: unknown): e is RateLimitedError {
  const code = (e as RateLimitedError | null)?.code
  return code === 'RATE_LIMITED' || code === 'HTTP_429'
}

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** `send()`, sent again after each rate-limit refusal's `retry_after`, with `onWait` told first. */
export async function resendWhileRateLimited<T>(
  send: () => Promise<T>,
  onWait?: (seconds: number) => void,
  sleep: (ms: number) => Promise<void> = wait,
): Promise<T> {
  for (let waits = 0; ; waits++) {
    try {
      return await send()
    } catch (e) {
      if (!isRateLimited(e) || waits >= MAX_RATE_LIMIT_WAITS) throw e
      const seconds = e.retryAfter && e.retryAfter > 0 ? e.retryAfter : DEFAULT_RETRY_AFTER_SECONDS
      onWait?.(seconds)
      await sleep(seconds * 1000)
    }
  }
}
