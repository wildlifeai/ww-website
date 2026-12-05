// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// What to say while AI or grouping waits for the GPU batch (#460). On AWS a GPU job waits in
// the queue for the next run on the REANNZ cluster. The job API sets `batch_wait` only while a
// job waits, with `next_run_at`, the scheduled run that takes it (`store.next_batch_run_at`), and
// `usual_wait_minutes` for a server with no schedule; where the work runs at once (locally), the
// wording stays as it was. Every place that states the wait words it with `batchWaitText`; the
// upload job's final message states it in the same words (`store.batch_wait_phrase`, #432).
import type { BatchWait, JobSummary } from '../types/job'

/** A wait in words: "an hour", "2 hours", "45 minutes". */
export function waitInWords(minutes: number): string {
  if (minutes === 60) return 'an hour'
  if (minutes > 60 && minutes % 60 === 0) return `${minutes / 60} hours`
  return minutes === 1 ? 'a minute' : `${minutes} minutes`
}

/** Time left until a run: "about 4 hours", "about an hour", "about 40 minutes" (the backend's
 *  `store.until_in_words`). */
export function untilInWords(minutes: number): string {
  if (minutes >= 90) return `about ${Math.floor(minutes / 60 + 0.5)} hours`
  if (minutes >= 45) return 'about an hour'
  return `about ${Math.max(5, Math.ceil(minutes / 5) * 5)} minutes`
}

/** The one line shown while a job waits for the GPU batch: a countdown to its run, worked out
 *  again on each render, or the usual wait from a server with no schedule. */
export function batchWaitText(wait: BatchWait, now = Date.now()): string {
  const text = 'Waiting for the next GPU run'
  if (wait.next_run_at) {
    const minutes = (Date.parse(wait.next_run_at) - now) / 60_000
    return minutes > 0 ? `${text}, in ${untilInWords(minutes)}` : `${text}, starting now`
  }
  return wait.usual_wait_minutes > 0 ? `${text}, usually within ${waitInWords(wait.usual_wait_minutes)}` : text
}

/** Job kinds whose run writes a deployment's clusters: the clustering that follows an AI run on
 *  the batch and the nightly fill-in, a reprocess, and `POST /api/brain/embed` (the backend's
 *  `create_job` kinds). */
const GROUPING_KINDS = new Set(['ai_embed', 'ai_reprocess', 'embedding'])

const GROUPING_WORK = 'grouping similar animals (Wildlife Brain)'

/** What the jobs waiting for the GPU run will do, named by kind (#574): grouping for the kinds
 *  above, AI analysis for the rest (annotate, `ai_run`), both when both wait. `work` follows
 *  the wait, `after` says what the run brings, and `then` ends a banner about other work. */
export function waitingWork(jobs: readonly Pick<JobSummary, 'kind'>[]): { work: string; after: string; then: string } {
  const grouping = jobs.filter(j => GROUPING_KINDS.has(j.kind ?? '')).length
  if (grouping === 0) {
    return { work: 'AI analysis', after: 'The photos are uploaded; their labels appear after the run.', then: 'AI analysis then waits for the next GPU run.' }
  }
  if (grouping === jobs.length) {
    return { work: GROUPING_WORK, after: 'The groups appear after the run.', then: 'Grouping similar animals (Wildlife Brain) then waits for the next GPU run.' }
  }
  return {
    work: `AI analysis and ${GROUPING_WORK}`,
    after: 'The photos are uploaded; their labels and groups appear after the run.',
    then: `AI analysis and ${GROUPING_WORK} then wait for the next GPU run.`,
  }
}

/** Job kinds whose run queues a deployment's grouping once it finishes (#572): the AI analysis. */
const AI_KINDS = new Set(['ai_pipeline', 'ai_run'])

const unfinishedOn = (j: JobSummary, deploymentId: string) =>
  (j.status === 'queued' || j.status === 'processing') && j.deployment_ids.includes(deploymentId)

/** The job a deployment's groups wait for, from a newest-first list: its newest unfinished AI run,
 *  else its newest unfinished grouping. */
export function pendingGroups(jobs: readonly JobSummary[], deploymentId: string | undefined): JobSummary | undefined {
  if (!deploymentId) return undefined
  return jobs.find(j => AI_KINDS.has(j.kind ?? '') && unfinishedOn(j, deploymentId))
    ?? jobs.find(j => GROUPING_KINDS.has(j.kind ?? '') && unfinishedOn(j, deploymentId))
}

/** Why a deployment has no groups yet, for the Clusters page (#652). The Wildlife Brain groups by
 *  itself after the AI run, and the nightly fill-in groups what an older run left, so `pending` is
 *  the visitor's own job the groups wait for, and `photos` and `crops` the deployment's counts
 *  (null from a server that does not send them). `status` is the job's line: the batch wait, else
 *  work under way now. */
export function whyNoGroups(
  pending: JobSummary | undefined, photos: number | null, crops: number | null,
): { text: string; status: string | null } {
  if (pending) {
    const text = AI_KINDS.has(pending.kind ?? '')
      ? "Groups appear after the AI has analysed this deployment's photos."
      : "The Wildlife Brain is grouping this deployment's photos."
    const status = pending.batch_wait ? `${batchWaitText(pending.batch_wait)}.` : `In progress (job ${pending.job_id.slice(0, 8)}). Refresh shortly.`
    return { text, status }
  }
  if (photos === 0) return { text: 'This deployment has no photos yet.', status: null }
  if (crops === 0) return { text: 'The AI has found no animals to group in this deployment.', status: null }
  if (crops == null) return { text: 'Groups are made automatically after the AI has analysed the photos.', status: null }
  return { text: `The AI found animals in ${crops} photo${crops === 1 ? '' : 's'}. They are grouped automatically, usually within a day.`, status: null }
}
