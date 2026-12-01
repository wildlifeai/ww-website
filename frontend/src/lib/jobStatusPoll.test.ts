import { describe, expect, it } from 'vitest'
import { fetchJobStatuses, JOB_STATUS_BATCH, mergeJobStatus } from './jobStatusPoll'
import type { PipelineJob } from '../components/toolkit/PipelineStatusBox'

const ids = (n: number) => Array.from({ length: n }, (_, i) => `job-${i}`)

describe('fetchJobStatuses', () => {
  it('reads every job with one request', async () => {
    const calls: unknown[] = []
    const post = async (path: string, data: unknown) => {
      calls.push([path, data])
      return { data: { jobs: [{ job_id: 'job-0', status: 'processing' }, { job_id: 'job-1', status: 'completed' }] } }
    }
    const got = await fetchJobStatuses(post, ids(2))
    expect(calls).toEqual([['/api/jobs/status', { job_ids: ['job-0', 'job-1'] }]])
    expect(got.get('job-1')?.status).toBe('completed')
  })

  it(`asks for the first ${JOB_STATUS_BATCH} only, in one request; the rest wait for a later poll`, async () => {
    const sent: string[][] = []
    const post = async (_path: string, data: unknown) => {
      const jobIds = (data as { job_ids: string[] }).job_ids
      sent.push(jobIds)
      return { data: { jobs: jobIds.map(job_id => ({ job_id, status: 'queued' })) } }
    }
    const got = await fetchJobStatuses(post, ids(JOB_STATUS_BATCH + 5))
    expect(sent).toHaveLength(1)
    expect(sent[0]).toEqual(ids(JOB_STATUS_BATCH))
    expect(got.has(`job-${JOB_STATUS_BATCH}`)).toBe(false)
  })

  it('leaves every job out when the request is refused, so they keep their last state', async () => {
    const post = async () => { throw new Error('Could not reach the server') }
    expect((await fetchJobStatuses(post, ids(3))).size).toBe(0)
  })

  it('sends nothing for no jobs', async () => {
    const post = async () => { throw new Error('should not be called') }
    expect((await fetchJobStatuses(post, [])).size).toBe(0)
  })
})

describe('mergeJobStatus', () => {
  const job: PipelineJob = { id: 'j', status: 'queued', progress: 0, fileCount: 10 }

  it('takes the answer and keeps its events aside', () => {
    const merged = mergeJobStatus(job, {
      job_id: 'j', status: 'processing', progress: 0.4, message: 'Saving', event_count: 3,
      events: [{ seq: 2 }], result: { ai: 'queued', ai_job_id: 'k' }, gpu_batch: true,
    })
    expect(merged).toMatchObject({ status: 'processing', serverStatus: 'processing', progress: 0.4, message: 'Saving', eventCount: 3, aiQueued: true, gpuBatch: true })
    expect(merged._events).toEqual([{ seq: 2 }])
  })

  it('reads a running job at 99.9% as completed, keeping the server status', () => {
    const merged = mergeJobStatus(job, { job_id: 'j', status: 'processing', progress: 0.9995 })
    expect(merged).toMatchObject({ status: 'completed', serverStatus: 'processing', progress: 1 })
  })

  it('keeps what the answer leaves out', () => {
    const before = { ...job, message: 'Uploading', summary: { uploaded: 4 } } as PipelineJob
    const merged = mergeJobStatus(before, { job_id: 'j', status: 'queued' })
    expect(merged.message).toBe('Uploading')
    expect(merged.summary).toEqual({ uploaded: 4 })
  })
})
