// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// The upload dock's poll (contexts/UploadContext.tsx): every unfinished job of the upload read
// with one request, POST /api/jobs/status, however many jobs it made (one per batch of 10
// photos). A request per job ran the API out of its concurrent executions on a 1,439-photo
// upload (1 Dec 2026), and the throttled answers failed the upload's own batches as "Could not
// reach the server". The next poll waits for this one's answer, so polls never pile up.
import type { PipelineJob } from '../components/toolkit/PipelineStatusBox'
import { aiNotRunReason } from '../components/toolkit/pipelineProgress'

/** How long the dock waits after one poll's answer before the next, while jobs are changing. */
export const POLL_MS = 2000
/**
 * The longest wait between polls. Each poll that changes nothing the dock shows waits 1.5 times
 * longer than the last, up to this. Every poll is a Supabase request, and Supabase logs each one
 * against the organisation's log ingestion quota: a dock left open on a long AI job polled every
 * 3 s for a whole day (19 Dec 2026), half of that day's log volume.
 */
export const POLL_MAX_MS = 30_000

/** The wait after a poll that changed nothing, given the wait before it. */
export function nextPollDelay(currentMs: number): number {
  return Math.min(POLL_MAX_MS, Math.round(currentMs * 1.5))
}
/** The most ids one poll asks for (the backend's `store.MAX_JOBS_PER_READ`). */
export const JOB_STATUS_BATCH = 200

/** A job as the API answers it; the dock reads only these fields. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type JobStatusAnswer = Record<string, any> & { job_id: string }

/**
 * The jobs' current state by id, with one request for the first `JOB_STATUS_BATCH` of `ids`
 * (the dock passes its unfinished jobs in upload order). Jobs past them are still waiting for
 * the server to take them up, so a later poll reads them as the first ones finish. A refused
 * request leaves every job out, so they keep their last state until the next poll.
 */
export async function fetchJobStatuses(
  post: (path: string, data: unknown) => Promise<unknown>,
  ids: readonly string[],
): Promise<Map<string, JobStatusAnswer>> {
  const byId = new Map<string, JobStatusAnswer>()
  if (ids.length === 0) return byId
  try {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const res: any = await post('/api/jobs/status', { job_ids: ids.slice(0, JOB_STATUS_BATCH) })
    const jobs: JobStatusAnswer[] = res?.data?.jobs ?? []
    for (const j of jobs) byId.set(j.job_id, j)
  } catch {
    // Kept as they were: the next poll asks again.
  }
  return byId
}

/** `job` updated from the API's answer `j`, with its events kept aside for the dock's log. */
export function mergeJobStatus(job: PipelineJob, j: JobStatusAnswer): PipelineJob & { _events: unknown[] } {
  const serverStatus: string = j.status ?? job.serverStatus ?? job.status
  let status: string = serverStatus
  let progress: number = j.progress ?? job.progress

  if (progress >= 0.999 && ['in_progress', 'processing'].includes(status)) {
    status = 'completed'
    progress = 1.0
  }

  return {
    ...job,
    status,
    serverStatus,
    progress,
    error: j.error ? String(j.error) : job.error,
    message: j.message ?? job.message,
    updatedAt: j.updated_at ?? job.updatedAt,
    currentPhase: j.current_phase ?? job.currentPhase,
    summary: j.summary ?? job.summary,
    eventCount: j.event_count ?? job.eventCount ?? 0,
    batchWait: j.batch_wait ?? null,
    gpuBatch: !!j.gpu_batch,
    aiNotRun: aiNotRunReason(j.result),
    aiQueued: j.result?.ai === 'queued',
    aiWaitMinutes: j.result?.usual_wait_minutes ?? null,
    // Transient: the dock reads the events, then strips them before storing the job in state.
    _events: j.events ?? [],
  } as PipelineJob & { _events: unknown[] }
}

/**
 * The dock's job list once a poll's answer is in: `current`, the list as it is now, with each job
 * the poll answered replaced by its update, then each follow-on job the poll found added once,
 * while the job whose event named it is still listed. The poll started from an older list, which
 * a batch sent since may have grown: writing that list back dropped the batch's job, and a
 * dropped AI job was never followed, since its event was already read (#602).
 */
export function applyPoll(
  current: readonly PipelineJob[],
  updates: readonly PipelineJob[],
  children: ReadonlyArray<{ parent: string; job: PipelineJob }>,
): PipelineJob[] {
  const updated = new Map(updates.map((job) => [job.id, job]))
  const jobs = current.map((job) => updated.get(job.id) ?? job)
  const listed = new Set(jobs.map((job) => job.id))
  for (const { parent, job } of children) {
    if (listed.has(parent) && !listed.has(job.id)) {
      jobs.push(job)
      listed.add(job.id)
    }
  }
  return jobs
}
