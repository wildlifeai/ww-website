import { describe, expect, it } from 'vitest'
import type { JobSummary } from '../types/job'
import { batchWaitText, pendingGroups, untilInWords, waitingWork, waitInWords, whyNoGroups } from './batchWait'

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

describe('pendingGroups', () => {
  it("finds the deployment's AI run first, then its newest grouping", () => {
    const newest = job({ job_id: 'newest', kind: 'embedding', deployment_ids: [OTHER, DEP] })
    expect(pendingGroups([newest, job({ job_id: 'older' })], DEP)?.job_id).toBe('newest')
    expect(pendingGroups([newest, job({ job_id: 'ai', kind: 'ai_pipeline' })], DEP)?.job_id).toBe('ai')
    expect(pendingGroups([job({ status: 'processing', kind: 'ai_run' })], DEP)).toBeDefined()
    expect(pendingGroups([job({ status: 'processing', kind: 'ai_reprocess' })], DEP)).toBeDefined()
  })

  it('ignores finished jobs, other kinds and other deployments', () => {
    expect(pendingGroups([job({ status: 'completed' }), job({ status: 'failed', kind: 'ai_pipeline' })], DEP)).toBeUndefined()
    expect(pendingGroups([job({ kind: 'upload' }), job({ kind: 'media_prep' })], DEP)).toBeUndefined()
    expect(pendingGroups([job({ deployment_ids: [OTHER] })], DEP)).toBeUndefined()
    expect(pendingGroups([job({})], undefined)).toBeUndefined()
  })
})

describe('whyNoGroups', () => {
  it('says the groups follow the AI run, with its GPU wait', () => {
    expect(whyNoGroups(job({ kind: 'ai_pipeline', batch_wait: WAIT }), 77, 0)).toEqual({
      text: "Groups appear after the AI has analysed this deployment's photos.",
      status: 'Waiting for the next GPU run, usually within 5 hours.',
    })
  })

  it('says a grouping is under way, with its job for work that runs at once', () => {
    expect(whyNoGroups(job({ kind: 'embedding', job_id: 'abcdef1234' }), 77, 40)).toEqual({
      text: "The Wildlife Brain is grouping this deployment's photos.",
      status: 'In progress (job abcdef12). Refresh shortly.',
    })
  })

  it('says why with nothing under way: no photos, no animals, or grouped soon', () => {
    expect(whyNoGroups(undefined, 0, 0).text).toBe('This deployment has no photos yet.')
    expect(whyNoGroups(undefined, 12, 0).text).toBe('The AI has found no animals to group in this deployment.')
    expect(whyNoGroups(undefined, 12, 1).text).toBe('The AI found animals in 1 photo. They are grouped automatically, usually within a day.')
    expect(whyNoGroups(undefined, 12, 5)).toEqual({
      text: 'The AI found animals in 5 photos. They are grouped automatically, usually within a day.',
      status: null,
    })
  })

  it('says groups come by themselves from a server that sends no counts', () => {
    expect(whyNoGroups(undefined, null, null).text).toBe('Groups are made automatically after the AI has analysed the photos.')
  })
})
