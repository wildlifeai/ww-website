import { describe, expect, it } from 'vitest'
import type { PipelineJob, PipelineState } from './PipelineStatusBox'
import { aiBatchWait, aiNotRun, aiNotRunReason, aiQueued, cardSafeText, deriveAiStep, dockLabel, dockNextStep, headlineProgress, jobChanged, notSentText, photosNotSent, photosStored, serverDone, uploadsStored } from './pipelineProgress'

const WAIT = { queued_at: '2026-11-22T01:00:00+00:00', usual_wait_minutes: 300 }

const upload = (status: string): PipelineJob => ({ id: `upload-${status}`, status, progress: 1, fileCount: 10 })
const ai = (status: string, batchWait: PipelineJob['batchWait'] = null): PipelineJob => ({ id: `ai-${status}`, status, progress: 0, fileCount: 0, batchWait })
const state = (jobs: PipelineJob[]): PipelineState => ({ totalFiles: 10, uploadedFiles: 10, jobs, logs: [], lastUpdateTs: 0 })

describe('aiBatchWait', () => {
  it('is the wait while the AI job waits for the GPU batch', () => {
    expect(aiBatchWait(state([upload('completed'), ai('queued', WAIT)]))).toEqual(WAIT)
  })

  it('is null for a job with no wait, once the run starts, and while another AI job runs', () => {
    expect(aiBatchWait(state([upload('completed'), ai('queued')]))).toBeNull()
    expect(aiBatchWait(state([ai('processing')]))).toBeNull()
    expect(aiBatchWait(state([ai('queued', WAIT), ai('processing')]))).toBeNull()
    expect(aiBatchWait(state([upload('processing')]))).toBeNull()
  })
})

describe('jobChanged', () => {
  it('counts a queued job that starts waiting for the GPU batch as a change', () => {
    expect(jobChanged(ai('queued'), ai('queued', WAIT))).toBe(true)
    expect(jobChanged(ai('queued', WAIT), ai('queued', WAIT))).toBe(false)
    expect(jobChanged(ai('queued'), ai('queued'))).toBe(false)
    expect(jobChanged(ai('queued'), { ...ai('queued'), gpuBatch: true })).toBe(true)
  })

  it('counts status, progress, message and new events', () => {
    expect(jobChanged(ai('queued'), ai('processing'))).toBe(true)
    expect(jobChanged(ai('processing'), { ...ai('processing'), progress: 0.5 })).toBe(true)
    expect(jobChanged(ai('processing'), { ...ai('processing'), message: 'GPU cluster: 5 of 10 photos' })).toBe(true)
    expect(jobChanged(ai('processing'), { ...ai('processing'), eventCount: 1 })).toBe(true)
  })

  it('counts an upload job that reports the AI was not run', () => {
    expect(jobChanged(upload('completed'), { ...upload('completed'), aiNotRun: 'turned off for this upload' })).toBe(true)
    expect(jobChanged({ ...upload('completed'), aiNotRun: null }, upload('completed'))).toBe(false)
  })

  it('counts an upload job that reports the AI was queued', () => {
    expect(jobChanged(upload('completed'), { ...upload('completed'), aiQueued: true })).toBe(true)
    expect(jobChanged({ ...upload('completed'), aiQueued: false }, upload('completed'))).toBe(false)
  })

  it("counts the AI's usual wait arriving in an upload job's result (#602)", () => {
    expect(jobChanged(upload('completed'), { ...upload('completed'), aiWaitMinutes: 300 })).toBe(true)
  })
})

// An upload job by what its `result.ai` says (#432): ran, queued for another job, or not run.
const ran = upload('completed')
const queued: PipelineJob = { ...upload('completed'), aiQueued: true }
const notRun: PipelineJob = { ...upload('completed'), aiNotRun: 'turned off for this upload' }

describe('aiQueued', () => {
  it('is true when an upload queued the AI and the dock follows no AI job (#573)', () => {
    expect(aiQueued(state([queued]))).toBe(true)
    expect(aiQueued(state([queued, notRun]))).toBe(true)
  })

  it('is false when the AI ran or was not run, and when the dock follows the AI job', () => {
    expect(aiQueued(state([ran]))).toBe(false)
    expect(aiQueued(state([notRun]))).toBe(false)
    expect(aiQueued(state([queued, ai('completed')]))).toBe(false)
    expect(aiQueued(state([]))).toBe(false)
  })
})

describe('dockNextStep', () => {
  it('offers the results after a clean run, and nothing while the AI still waits for the GPU run (#602)', () => {
    expect(dockNextStep('completed', state([ran]), false)).toBe('results')
    expect(dockNextStep('completed', state([notRun]), false)).toBe('results')
    expect(dockNextStep('completed', state([queued]), false)).toBeNull()
    expect(dockNextStep('completed', state([queued, ai('completed')]), false)).toBe('results')
  })

  it('offers the log after a failure, and nothing before the end', () => {
    expect(dockNextStep('failed', state([upload('failed')]), true)).toBe('log')
    expect(dockNextStep('completed', state([upload('completed_with_errors')]), true)).toBe('log')
    expect(dockNextStep('failed', state([]), false)).toBeNull()
    expect(dockNextStep('processing', state([ran]), false)).toBeNull()
  })
})

describe('dockLabel', () => {
  it('says the upload and analysis are complete only when the AI ran', () => {
    expect(dockLabel('completed', state([ran]))).toBe('Upload & analysis complete')
    expect(dockLabel('completed', state([queued, ai('completed')]))).toBe('Upload & analysis complete')
  })

  it('says only the upload is complete when the AI was queued or not run (#573, #432)', () => {
    expect(dockLabel('completed', state([queued]))).toBe('Upload complete')
    expect(dockLabel('completed', state([notRun]))).toBe('Upload complete')
  })

  it('says the AI waits for the GPU run while a followed AI job waits', () => {
    expect(dockLabel('processing', state([ran, ai('queued', WAIT)]))).toBe('Waiting for the next GPU run')
  })
})

describe('deriveAiStep', () => {
  it('says species were identified when the AI ran', () => {
    expect(deriveAiStep(state([ran]), 'completed')).toEqual({ status: 'done', detail: 'Species identified' })
    expect(deriveAiStep(state([queued, ai('completed')]), 'completed')).toEqual({ status: 'done', detail: 'Species identified' })
  })

  it('says the AI waits for the next GPU run when the upload queued it (#573)', () => {
    expect(deriveAiStep(state([queued]), 'completed')).toEqual({ status: 'pending', detail: 'Waiting for the next GPU run' })
  })

  it("states the upload's usual wait when it follows no AI job, as a followed one says it (#602)", () => {
    expect(deriveAiStep(state([{ ...queued, aiWaitMinutes: 300 }]), 'completed'))
      .toEqual({ status: 'pending', detail: 'Waiting for the next GPU run, usually within 5 hours' })
    expect(deriveAiStep(state([{ ...queued, aiWaitMinutes: 0 }]), 'completed'))
      .toEqual({ status: 'pending', detail: 'Waiting for the next GPU run' })
  })

  it('states the usual wait while a followed AI job waits', () => {
    expect(deriveAiStep(state([ran, ai('queued', WAIT)]), 'processing'))
      .toEqual({ status: 'pending', detail: 'Waiting for the next GPU run, usually within 5 hours' })
  })

  it('says why when the AI was not run (#432)', () => {
    expect(deriveAiStep(state([notRun]), 'completed')).toEqual({ status: 'pending', detail: 'Not run: turned off for this upload' })
  })
})

describe('aiNotRunReason', () => {
  it("is the reason in an upload job's result when it did not run the AI (#432)", () => {
    expect(aiNotRunReason({ ai: 'not_run', ai_reason: 'no AI step enabled' })).toBe('no AI step enabled')
  })

  it('is null when the AI ran or was queued, and before the job has a result', () => {
    expect(aiNotRunReason({ ai: 'ran' })).toBeNull()
    expect(aiNotRunReason({ ai: 'queued', ai_job_id: 'a1b2c3d4' })).toBeNull()
    expect(aiNotRunReason(null)).toBeNull()
    expect(aiNotRunReason(undefined)).toBeNull()
  })
})

describe('aiNotRun', () => {
  const skipped = (reason: string): PipelineJob => ({ ...upload('completed'), aiNotRun: reason })

  it('is the reason once every upload job finished without running the AI', () => {
    expect(aiNotRun(state([skipped('turned off for this upload'), skipped('turned off for this upload')]))).toBe('turned off for this upload')
  })

  it('is null while an upload job is still running, or when one ran or queued the AI', () => {
    expect(aiNotRun(state([skipped('turned off for this upload'), upload('processing')]))).toBeNull()
    expect(aiNotRun(state([skipped('no photo matched a deployment'), upload('completed')]))).toBeNull()
    expect(aiNotRun(state([upload('completed'), ai('queued')]))).toBeNull()
    expect(aiNotRun(state([]))).toBeNull()
  })
})

describe('serverDone', () => {
  it("waits for the server, not the dock's 99.9% shortcut", () => {
    expect(serverDone({ ...upload('completed'), serverStatus: 'processing' })).toBe(false)
    expect(serverDone({ ...upload('completed'), serverStatus: 'completed' })).toBe(true)
    expect(serverDone(upload('completed'))).toBe(true)
    expect(serverDone(ai('queued', WAIT))).toBe(false)
  })
})

describe("jobChanged, the server's end", () => {
  it('counts the server ending a job the dock already showed complete, and its summary', () => {
    const shortcut = { ...upload('completed'), serverStatus: 'processing' }
    expect(jobChanged(shortcut, { ...shortcut, serverStatus: 'completed' })).toBe(true)
    expect(jobChanged(shortcut, { ...shortcut, summary: { uploaded: 10, skipped: 0, failed: 0 } as PipelineJob['summary'] })).toBe(true)
  })
})

describe('uploadsStored', () => {
  const stored = { ...upload('completed'), serverStatus: 'completed', summary: { uploaded: 10, skipped: 0, failed: 0 } as PipelineJob['summary'] }

  it('is true once every upload job ended on the server, while the AI still waits for the GPU run', () => {
    expect(uploadsStored(state([stored, ai('queued', WAIT)]))).toBe(true)
  })

  it("is false while a file is unsent or an upload job is only at the dock's 99.9%", () => {
    expect(uploadsStored({ ...state([stored]), uploadedFiles: 9 })).toBe(false)
    expect(uploadsStored(state([{ ...stored, serverStatus: 'processing' }]))).toBe(false)
    expect(uploadsStored(state([]))).toBe(false)
  })

  it('is false when anything failed', () => {
    expect(uploadsStored({ ...state([stored]), failedFiles: 1 })).toBe(false)
    expect(uploadsStored({ ...state([stored]), uploadError: 'staging unreachable' })).toBe(false)
    expect(uploadsStored(state([{ ...stored, serverStatus: 'failed', status: 'failed' }]))).toBe(false)
    expect(uploadsStored(state([{ ...stored, summary: { uploaded: 9, skipped: 0, failed: 1 } as PipelineJob['summary'] }]))).toBe(false)
  })
})

describe('cardSafeText', () => {
  it('says the card can come out, and counts the photos already in the library as stored', () => {
    expect(cardSafeText(1439, 1230)).toBe('All 1439 photos are on the server (1230 were already in your library). You can remove the SD card.')
    expect(cardSafeText(1, 1)).toBe('All 1 photo is on the server (1 was already in your library). You can remove the SD card.')
    expect(cardSafeText(22, 0)).toBe('All 22 photos are on the server. You can remove the SD card.')
  })
})

describe('notSentText (#647)', () => {
  it('says how many photos were not sent, why, and what to do', () => {
    expect(notSentText(1100, 'Too many requests (30 per 1 minute). Try again in 42 s.')).toBe(
      '1100 photos not sent: Too many requests (30 per 1 minute). Try again in 42 s. Upload the same photos again before you clear the SD card; those already in your library are skipped.',
    )
    expect(notSentText(1, '')).toBe(
      '1 photo not sent. Upload the same photos again before you clear the SD card; those already in your library are skipped.',
    )
  })
})

describe('a partial upload (#647)', () => {
  const partial: PipelineState = { totalFiles: 6302, uploadedFiles: 5202, failedFiles: 1100, jobs: [], logs: [], lastUpdateTs: 0 }
  const nothing: PipelineState = { totalFiles: 20, uploadedFiles: 0, failedFiles: 20, jobs: [], logs: [], lastUpdateTs: 0 }

  it('counts the photos not sent only when others arrived', () => {
    expect(photosNotSent(partial)).toBe(1100)
    expect(photosNotSent(nothing)).toBe(0)
  })

  it('titles the dock with the photos not sent, and a total failure as failed', () => {
    expect(dockLabel('failed', partial)).toBe('1100 photos not sent')
    expect(dockLabel('failed', { ...partial, uploadedFiles: 6301, failedFiles: 1 })).toBe('1 photo not sent')
    expect(dockLabel('failed', nothing)).toBe('Upload failed')
  })
})

describe('the headline counts against the whole upload', () => {
  // The case reported: 350 of 3580 sent, 330 of them saved, the AI job already waiting.
  const sending = (summary: { uploaded: number; skipped: number }): PipelineState => ({
    totalFiles: 3580, uploadedFiles: 350, logs: [], lastUpdateTs: 0,
    jobs: [
      { id: 'u1', status: 'processing', progress: 0.94, fileCount: 350, summary: { ...summary, failed: 0, total: 350, downloaded: 350 } as PipelineJob['summary'] },
      ai('queued', WAIT),
    ],
  })

  it('counts saved and skipped photos as stored', () => {
    expect(photosStored(sending({ uploaded: 300, skipped: 30 }))).toBe(330)
  })

  it('is the share of all photos stored while photos are still being sent, not the AI job', () => {
    expect(headlineProgress(sending({ uploaded: 330, skipped: 0 }))).toBeCloseTo(330 / 3580)
  })

  it('follows the AI only once every photo is stored, and shows none while it waits for the GPU run', () => {
    const stored = (aiJob: PipelineJob): PipelineState => ({
      ...state([{ ...upload('completed'), summary: { uploaded: 10, skipped: 0, failed: 0, total: 10, downloaded: 10 } as PipelineJob['summary'] }, aiJob]),
    })
    expect(headlineProgress(stored(ai('queued', WAIT)))).toBeNull()
    expect(headlineProgress(stored({ ...ai('processing'), progress: 0.4 }))).toBe(0.4)
    expect(headlineProgress(stored(ai('completed')))).toBe(1)
  })
})
