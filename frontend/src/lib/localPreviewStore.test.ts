import { beforeEach, describe, expect, it } from 'vitest'
import {
  clearLocalPreviews, getLocalPreview, MAX_PREVIEWS, registerLocalPreviews, releaseLocalPreviews,
} from './localPreviewStore'
import { displayImageUrl, hasRendition, previewName } from './mediaImageUrl'

const photo = (name: string) => new File(['x'], name, { type: 'image/jpeg' })
const names = (n: number, from = 0) => Array.from({ length: n }, (_, i) => `A${String(from + i).padStart(7, '0')}.JPG`)

beforeEach(() => clearLocalPreviews())

describe('a large upload (#620)', () => {
  // A 1,439-photo upload: the first previews, then each batch of 10 as it is sent.
  const files = names(1439).map(photo)

  it('holds the first files to be sent from the start, not the last', () => {
    registerLocalPreviews(files.slice(0, MAX_PREVIEWS))
    expect(getLocalPreview(files[0].name)).not.toBeNull()
    expect(getLocalPreview(files[MAX_PREVIEWS - 1].name)).not.toBeNull()
    expect(getLocalPreview(files[MAX_PREVIEWS].name)).toBeNull()
  })

  it('keeps a held preview when its batch is sent, and drops the one sent longest ago for a new batch', () => {
    registerLocalPreviews(files.slice(0, MAX_PREVIEWS))
    const first = getLocalPreview(files[0].name)
    for (let b = 0; b < MAX_PREVIEWS / 10; b++) registerLocalPreviews(files.slice(b * 10, b * 10 + 10))
    expect(getLocalPreview(files[0].name)).toBe(first) // the same URL: the card does not reload

    registerLocalPreviews(files.slice(MAX_PREVIEWS, MAX_PREVIEWS + 10))
    expect(files.slice(0, 10).map((f) => getLocalPreview(f.name))).toEqual(Array(10).fill(null))
    expect(getLocalPreview(files[10].name)).not.toBeNull()
    expect(getLocalPreview(files[MAX_PREVIEWS + 9].name)).not.toBeNull()
  })

  it('frees the place of a photo whose thumbnail exists for the next batch', () => {
    registerLocalPreviews(files.slice(0, MAX_PREVIEWS))
    releaseLocalPreviews(files.slice(0, 10).map((f) => f.name))
    registerLocalPreviews(files.slice(MAX_PREVIEWS, MAX_PREVIEWS + 10))
    expect(getLocalPreview(files[10].name)).not.toBeNull()
    expect(getLocalPreview(files[MAX_PREVIEWS + 9].name)).not.toBeNull()
  })
})

describe('a renamed photo (#620)', () => {
  // The server stores A9BC8A30.JPG as 20260905194608_01.jpg and keeps the sent name in its EXIF.
  const row = (thumbnail: string | null) => ({
    file_name: '20260905194608_01.jpg', file_path: 's3://ww-media/originals/p/d/x.jpg', exif_metadata: { original_file_name: 'A9BC8A30.JPG' },
    media_assets: { thumbnail_url: thumbnail, preview_url: null },
  })

  it('shows the preview while the photo waits for its thumbnail', () => {
    registerLocalPreviews([photo('A9BC8A30.JPG')])
    const local = getLocalPreview('A9BC8A30.JPG')
    expect(displayImageUrl(row(null), 'thumb')).toBe(local)
    expect(displayImageUrl({ ...row(null), exif_metadata: null }, 'thumb')).toBeNull()
  })

  it('keeps the preview while the photo waits and drops it once the thumbnail exists', () => {
    registerLocalPreviews([photo('A9BC8A30.JPG')])
    const rows = [row(null)]
    releaseLocalPreviews(rows.filter(hasRendition).map(previewName))
    expect(getLocalPreview('A9BC8A30.JPG')).not.toBeNull()

    const landed = [row('https://cdn/t.jpg')]
    releaseLocalPreviews(landed.filter(hasRendition).map(previewName))
    expect(getLocalPreview('A9BC8A30.JPG')).toBeNull()
    expect(displayImageUrl(landed[0], 'thumb')).toBe('https://cdn/t.jpg')
  })

  it('falls back to the stored name for a row with no sent name', () => {
    expect(previewName({ file_name: 'IMG_1.JPG', exif_metadata: null })).toBe('IMG_1.JPG')
    expect(previewName({ file_name: 'IMG_1.JPG', exif_metadata: { original_file_name: 7 } })).toBe('IMG_1.JPG')
  })
})
