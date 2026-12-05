// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
/**
 * Instant local thumbnails for just-uploaded images.
 *
 * Server renditions (Supabase thumbnails) can take seconds-to-minutes after an
 * upload, and for private `s3://` originals they're the *only* thing the grid can
 * render. So the user otherwise stares at "Processing…" placeholders right after
 * uploading their own photos.
 *
 * The browser already holds the `File` objects the user selected, so we mint an
 * `URL.createObjectURL()` per file (keyed by the name it is sent with). The
 * Annotations grid uses it as the thumbnail until the real rendition lands, giving
 * sub-second visual feedback, fully decoupled from the backend.
 *
 * Object URLs pin the file blob in memory, so the store is capped. The upload registers
 * the first files it will send when it starts and each batch as it is sent, so the photos
 * the grid shows first have theirs. A photo's preview goes once its own thumbnail exists
 * (`releaseLocalPreviews`); under the cap, the one sent longest ago goes first (#620).
 */

type Entry = { url: string; ts: number; file: File }

// key: file name, lower case. Map order is send order: a file sent again moves to the back.
const previews = new Map<string, Entry>()
// In non-browser contexts (jsdom unit tests, SSR) the object-URL APIs may be missing — guard
// every call so importing this module can never crash a test or a server render.
const hasObjectURL =
  typeof URL !== 'undefined' &&
  typeof URL.createObjectURL === 'function' &&
  typeof URL.revokeObjectURL === 'function'
// Camera-trap images are 2–8 MB each, and an object URL pins its File blob in memory
// until revoked — so the cap is the real OOM guard. The grid only pages 100 at a time,
// so 200 comfortably covers the visible page + a buffer.
const TTL_MS = 10 * 60 * 1000 // 10 min — outlives typical (even CPU) rendition delays
export const MAX_PREVIEWS = 200

function drop(key: string, e: Entry): void {
  URL.revokeObjectURL(e.url)
  previews.delete(key)
}

function evict(): void {
  const now = Date.now()
  for (const [key, e] of previews) if (now - e.ts > TTL_MS) drop(key, e)
  // Cap: the front of the map was sent longest ago.
  for (const [key, e] of previews) {
    if (previews.size <= MAX_PREVIEWS) break
    drop(key, e)
  }
}

/**
 * Mint instant-preview object URLs for files about to be sent. A file already held keeps its URL
 * (its card does not reload) and moves to the back, as sent most recently.
 */
export function registerLocalPreviews(files: File[]): void {
  if (!hasObjectURL) return
  const now = Date.now()
  for (const f of files) {
    // Only browser-renderable images. Prefer the MIME type; fall back to the extension when it's
    // empty (drag-dropped files often have no type) so we never mint — and pin in memory — an
    // object URL for a non-image (video/archive). HEIC/BMP may not render, but the <img> onError
    // falls back to the placeholder, so registering those is harmless.
    const isImage = f.type
      ? f.type.startsWith('image/')
      : /\.(jpe?g|png|gif|webp|heic|bmp|tiff?)$/i.test(f.name)
    if (!isImage) continue
    const key = f.name.toLowerCase()
    const existing = previews.get(key)
    if (existing) previews.delete(key)
    if (existing?.file === f) {
      previews.set(key, { ...existing, ts: now })
      continue
    }
    if (existing) URL.revokeObjectURL(existing.url) // replace a same-named earlier upload
    previews.set(key, { url: URL.createObjectURL(f), ts: now, file: f })
  }
  evict() // enforce the cap on THIS batch too, not just on the next call
}

/** Look up an instant preview by the name the file was sent with. */
export function getLocalPreview(fileName: string | null | undefined): string | null {
  if (!fileName) return null
  return previews.get(fileName.toLowerCase())?.url ?? null
}

/** Drop the previews of photos whose own thumbnail exists: the grid shows that instead. */
export function releaseLocalPreviews(fileNames: Iterable<string | null | undefined>): void {
  if (!hasObjectURL) return
  for (const name of fileNames) {
    const key = name?.toLowerCase()
    const e = key ? previews.get(key) : undefined
    if (key && e) drop(key, e)
  }
}

/** Revoke everything. `hooks/useAuth.ts` calls it on every sign-out (#558). */
export function clearLocalPreviews(): void {
  if (!hasObjectURL) return
  for (const e of previews.values()) URL.revokeObjectURL(e.url)
  previews.clear()
}
