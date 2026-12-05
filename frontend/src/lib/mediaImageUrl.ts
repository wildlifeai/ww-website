// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Which URL a grid card or the photo viewer puts in an <img> (#300).
import { getLocalPreview } from './localPreviewStore'

interface Renditions {
  thumbnail_url: string | null
  preview_url: string | null
}

/**
 * The image to show for a photo, or null when there is nothing a plain <img> can load.
 *
 * The public rendition comes first (MEDIA_PREP): the thumbnail for a card, the larger preview
 * for the viewer. Then the user's own copy of a just-uploaded file, then a public http(s)
 * original. A private `s3://` original is never returned: the only way to it is
 * `/api/media/{id}/image`, which needs a Bearer header an <img> never sends (#124, #175), so
 * the caller shows "Processing…" or "No preview yet" instead of a broken image.
 */
export function mediaImageUrl(
  media: { file_path: string | null; media_assets: Renditions | Renditions[] | null | undefined },
  size: 'thumb' | 'full',
  localPreview?: string | null,
): string | null {
  const asset = Array.isArray(media.media_assets) ? media.media_assets[0] : media.media_assets
  const rendition = size === 'full'
    ? (asset?.preview_url || asset?.thumbnail_url)
    : (asset?.thumbnail_url || asset?.preview_url)
  if (rendition) return rendition
  if (localPreview) return localPreview
  const path = media.file_path
  return path && (path.startsWith('http://') || path.startsWith('https://')) ? path : null
}

/** A photo whose thumbnail or preview rendition exists: the browser's own copy is no longer needed. */
export function hasRendition(media: { media_assets: Renditions | Renditions[] | null | undefined }): boolean {
  const asset = Array.isArray(media.media_assets) ? media.media_assets[0] : media.media_assets
  return !!(asset?.thumbnail_url || asset?.preview_url)
}

/**
 * The name the browser holds a photo's own copy under: the name it was sent with, which the server
 * records in `exif_metadata.original_file_name` because it renames the photo on the way in (#620),
 * else the stored name (older rows, and the cards of files still uploading).
 */
export function previewName(media: { file_name: string | null; exif_metadata?: Record<string, unknown> | null }): string | null {
  const sent = media.exif_metadata?.original_file_name
  return typeof sent === 'string' && sent ? sent : media.file_name
}

/** `mediaImageUrl` with the user's own copy of a just-uploaded file, as the grid and the viewer show it. */
export function displayImageUrl(
  media: {
    file_name: string | null
    file_path: string | null
    media_assets: Renditions | Renditions[] | null | undefined
    exif_metadata?: Record<string, unknown> | null
  },
  size: 'thumb' | 'full',
): string | null {
  return mediaImageUrl(media, size, getLocalPreview(previewName(media)))
}
