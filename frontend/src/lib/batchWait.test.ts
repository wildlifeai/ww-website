import { describe, expect, it } from 'vitest'
import type { JobSummary } from '../types/job'
import { batchWaitText, canStartGrouping, groupingStatusText, pendingGrouping, untilInWords, waitingWork, waitInWords } from './batchWait'

const DEP = 'd0000000-0000-4000-8000-000000000001'
const OTHER = 'd0000000-0000-4000-8000-000000000002'
// The defaults: 60 minutes of batch wait plus the 4-hourly (240-minute) cron.
const WAIT = { queued_at: '2026-11-22T01:00:00+00:00', usual_wait_minutes: 300 }

const job = (over: Partial<JobSummary>): JobSummary => ({
  job_id: 'a0000000-0000-4000-8000-000000000001',
  status: 'queued',
  kind: 'ai_embed',
  label: null,
  deployment_ids: [DEP],
  progress: 0,
  summary: null,
  error: null,
  created_at: '2026-11-22T01:00:00+00:00',
  updated_at: null,
  event_count: 0,
  batch_wait: null,
  ...over,
})

describe('batchWaitText with a schedule', () => {
  const NOW = Date.parse('2026-12-01T05:24:00Z')
  const at = (iso: string) => ({ ...WAIT, next_run_at: iso })

  it('counts down to the next run', () => {
    expect(batchWaitText(at('2026-12-01T23:00:00+00:00'), NOW)).toBe('Waiting for the next GPU run, in about 18 hours')
    expect(batchWaitText(at('2026-12-01T06:20:00+00:00'), NOW)).toBe('Waiting for the next GPU run, in about an hour')
    expect(batchWaitText(at('2026-12-01T06:02:00+00:00'), NOW)).toBe('Waiting for the next GPU run, in about 40 minutes')
  })

  it('says the run is starting once its time has passed', () => {
    expect(batchWaitText(at('2026-12-01T05:00:00+00:00'), NOW)).toBe('Waiting for the next GPU run, starting now')
  })

  it('falls back to the usual wait without a run time', () => {
    expect(batchWaitText({ ...WAIT, next_run_at: null }, NOW)).toBe('Waiting for the next GPU run, usually within 5 hours')
  })
})

describe('untilInWords', () => {
  it('rounds as the backend does', () => {
    const cases: [number, string][] = [
      [1, 'about 5 minutes'], [38, 'about 40 minutes'], [44, 'about 45 minutes'], [45, 'about an hour'],
      [89, 'about an hour'], [90, 'about 2 hours'], [150, 'about 3 hours'], [1056, 'about 18 hours'],
    ]
    for (const [minutes, words] of cases) expect(untilInWords(minutes)).toBe(words)
  })
})

describe('batchWaitText', () => {
  it('states the wait the API works out from the settings', () => {
    expect(batchWaitText(WAIT)).toBe('Waiting for the next GPU run, usually within 5 hours')
    expect(batchWaitText({ ...WAIT, usual_wait_minutes: 60 })).toBe('Waiting for the next GPU run, usually within an hour')
    expect(batchWaitText({ ...WAIT, usual_wait_minutes: 45 })).toBe('Waiting for the next GPU run, usually within 45 minutes')
  })

  it('promises no time when the batch is set to start at once', () => {
    expect(batchWaitText({ ...WAIT, usual_wait_minutes: 0 })).toBe('Waiting for the next GPU run')
  })
})

describe('waitingWork', () => {
  it('names AI analysis for annotate and Run AI again jobs', () => {
    expect(waitingWork([job({ kind: 'ai_pipeline' }), job({ kind: 'ai_run' })])).toEqual({
      work: 'AI analysis',
      after: 'The photos are uploaded; their labels appear after the run.',
      then: 'AI analysis then waits for the next GPU run.',
    })
  })

  it('names grouping, not AI analysis, when only grouping jobs wait (#574)', () => {
    expect(waitingWork([job({ kind: 'embedding' }), job({ kind: 'ai_embed' }), job({ kind: 'ai_reprocess' })])).toEqual({
      work: 'grouping similar animals (Wildlife Brain)',
      after: 'The groups appear after the run.',
      then: 'Grouping similar animals (Wildlife Brain) then waits for the next GPU run.',
    })
  })

  it('names both when both wait', () => {
    expect(waitingWork([job({ kind: 'ai_pipeline' }), job({ kind: 'embedding' })])).toEqual({
      work: 'AI analysis and grouping similar animals (Wildlife Brain)',
      after: 'The photos are uploaded; their labels and groups appear after the run.',
      then: 'AI analysis and grouping similar animals (Wildlife Brain) then wait for the next GPU run.',
    })
  })
})

describe('waitInWords', () => {
  it('reads hours when the wait is whole hours, minutes otherwise', () => {
    expect(waitInWords(60)).toBe('an hour')
    expect(waitInWords(120)).toBe('2 hours')
    expect(waitInWords(90)).toBe('90 minutes')
    expect(waitInWords(1)).toBe('a minute')
  })
})

describe('pendingGrouping', () => {
  it('finds the newest unfinished grouping job on the deployment', () => {
    const newest = job({ job_id: 'newest', kind: 'embedding', deployment_ids: [OTHER, DEP] })
    expect(pendingGrouping([newest, job({ job_id: 'older' })], DEP)?.job_id).toBe('newest')
    expect(pendingGrouping([job({ status: 'processing', kind: 'ai_reprocess' })], DEP)).toBeDefined()
  })

  it('ignores finished jobs, other kinds and other deployments', () => {
    expect(pendingGrouping([job({ status: 'completed' }), job({ status: 'failed' })], DEP)).toBeUndefined()
    expect(pendingGrouping([job({ kind: 'ai_pipeline' }), job({ kind: 'upload' })], DEP)).toBeUndefined()
    expect(pendingGrouping([job({ deployment_ids: [OTHER] })], DEP)).toBeUndefined()
    expect(pendingGrouping([job({})], undefined)).toBeUndefined()
  })
})

describe('canStartGrouping', () => {
  it('greys out Run while a run waits for the GPU batch, also after a refresh', () => {
    const waiting = pendingGrouping([job({ batch_wait: WAIT })], DEP)
    expect(canStartGrouping(DEP, false, waiting)).toBe(false)
  })

  it('greys out Run while a run starts or runs, and offers it otherwise', () => {
    expect(canStartGrouping(DEP, true, undefined)).toBe(false)
    expect(canStartGrouping(DEP, false, job({ status: 'processing' }))).toBe(false)
    expect(canStartGrouping(undefined, false, undefined)).toBe(false)
    expect(canStartGrouping(DEP, false, pendingGrouping([job({ status: 'completed' })], DEP))).toBe(true)
  })
})

describe('groupingStatusText', () => {
  it('says a grouping waits for the GPU batch, also after a refresh', () => {
    expect(groupingStatusText(job({ batch_wait: WAIT }), undefined)).toBe('Waiting for the next GPU run, usually within 5 hours.')
    expect(groupingStatusText(job({ batch_wait: WAIT }), 'started-here')).toBe('Waiting for the next GPU run, usually within 5 hours.')
  })

  it("keeps today's wording for work that runs at once", () => {
    expect(groupingStatusText(job({ job_id: 'abcdef1234' }), undefined)).toBe('Queued (job abcdef12). Refresh shortly.')
    expect(groupingStatusText(undefined, '12345678abcd')).toBe('Queued (job 12345678). Refresh shortly.')
  })

  it('says nothing when no grouping is under way', () => {
    expect(groupingStatusText(undefined, undefined)).toBeNull()
  })
})
