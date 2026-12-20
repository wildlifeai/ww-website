// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
/** Pure helpers over PipelineState — kept out of the component file so they can be shared
 *  (e.g. the Insights live banner) without tripping react-refresh's component-only rule. */
import { batchWaitText } from '../../lib/batchWait'
import type { BatchWait } from '../../types/job'
import type { PipelineJob, PipelineState } from './PipelineStatusBox'

const TERMINAL_STATUSES = ['completed', 'completed_with_errors', 'failed', 'skipped']

/**
 * The offloaded AI-analysis job(s). The upload spawns one via `child_job_id` and the dock
 * chains it in with `fileCount: 0` (it processes deployments, not a file count) — so a
 * 0-fileCount job is the analysis phase. Returns its aggregate progress and whether it's
 * still running: drives the "Analysing…" phase of the dock indicator and the Insights banner.
 */
export function aiAnalysisStatus(state: PipelineState): { active: boolean; progress: number } | null {
  const ai = state.jobs.filter((j) => j.fileCount === 0)
  if (ai.length === 0) return null
  const active = ai.some((j) => !TERMINAL_STATUSES.includes(j.status))
  const progress = ai.reduce((s, j) => s + Math.max(0, Math.min(1, j.progress || 0)), 0) / ai.length
  return { active, progress }
}

/**
 * The GPU batch wait while every running AI job waits for it (AWS, #460), else null. The dock
 * then says the analysis waits for the next GPU run instead of showing it at 0%.
 */
export function aiBatchWait(state: PipelineState): BatchWait | null {
  const running = state.jobs.filter((j) => j.fileCount === 0 && !TERMINAL_STATUSES.includes(j.status))
  if (running.length === 0 || !running.every((j) => j.batchWait)) return null
  return running[0].batchWait ?? null
}

/** Why an upload job did not run the AI, from its `result` (`{ ai: 'not_run', ai_reason }`, #432), else null. */
export function aiNotRunReason(result: Record<string, unknown> | null | undefined): string | null {
  return result?.ai === 'not_run' ? String(result.ai_reason ?? '') : null
}

/**
 * Why the upload's AI was not run, once every upload job has finished without running it, else
 * null: the dock then says so instead of "Species identified".
 */
export function aiNotRun(state: PipelineState): string | null {
  const uploads = state.jobs.filter((j) => j.fileCount > 0)
  return uploads.length > 0 && uploads.every((j) => j.aiNotRun != null) ? uploads[0].aiNotRun ?? null : null
}

/**
 * The upload queued its AI (`result.ai` is `queued`) and the dock follows no AI job, so the panel
 * can finish while that job still waits for the GPU run: it then says so (#573). A followed AI
 * job says where it is itself.
 */
export function aiQueued(state: PipelineState): boolean {
  return !state.jobs.some((j) => j.fileCount === 0) && state.jobs.some((j) => j.fileCount > 0 && j.aiQueued)
}

/**
 * The usual wait an upload job's result states for the GPU run its AI waits for, as a followed AI
 * job's `batch_wait` gives it, for a panel that follows no AI job (#602); null without one.
 */
export function aiQueuedWait(state: PipelineState): BatchWait | null {
  const minutes = state.jobs.find((j) => j.fileCount > 0 && j.aiQueued && j.aiWaitMinutes != null)?.aiWaitMinutes
  return minutes == null ? null : { queued_at: null, usual_wait_minutes: minutes }
}

/**
 * Photos not sent when others were: the upload is partial, not failed, since what arrived is
 * stored and analysed (#647). 0 when every photo arrived or none did.
 */
export function photosNotSent(state: PipelineState): number {
  const failed = state.failedFiles ?? 0
  return state.uploadedFiles > 0 ? failed : 0
}

/**
 * The finished panel's one next step: the results after a clean run, else the log when a job has
 * one. While the upload's AI still waits for the GPU run the results would show photos without
 * labels, so it offers none then (#602).
 */
export function dockNextStep(phase: string, state: PipelineState, hasLog: boolean): 'results' | 'log' | null {
  if (phase !== 'completed' && phase !== 'failed') return null
  const hasErrors = state.jobs.some((j) => j.status === 'failed' || j.status === 'completed_with_errors')
  if (phase === 'completed' && !hasErrors) return aiQueued(state) ? null : 'results'
  return hasLog ? 'log' : null
}

/**
 * The dock's title. A finished upload whose AI was not run or still waits says only the upload is
 * complete; one that sent some photos but not all says how many were not sent.
 */
export function dockLabel(phase: string, state: PipelineState): string {
  const images = `${state.totalFiles} image${state.totalFiles !== 1 ? 's' : ''}`
  switch (phase) {
    case 'uploading':  return `Uploading ${images}…`
    case 'processing': {
      // On AWS the AI job can wait for the GPU batch first (#460).
      if (aiBatchWait(state)) return 'Waiting for the next GPU run'
      const activeJobPhase = state.jobs.find((j) => j.status === 'processing' || j.status === 'in_progress')?.currentPhase
      if (activeJobPhase === 'ai_pipeline') return 'Running AI analysis…'
      if (activeJobPhase === 'cleanup')     return 'Cleaning up…'
      return `Saving ${images} to storage…`
    }
    case 'stalled':    return 'Still working…'
    case 'completed':  return aiNotRun(state) != null || aiQueued(state) ? 'Upload complete' : 'Upload & analysis complete'
    case 'failed': {
      const notSent = photosNotSent(state)
      return notSent > 0 ? `${notSent} photo${notSent !== 1 ? 's' : ''} not sent` : 'Upload failed'
    }
    default:           return 'Upload'
  }
}

/**
 * The panel's AI step. On AWS the AI can first wait for the GPU batch, shown as pending; an upload
 * that did not run it says why (#432), and one that queued it says it waits (#573).
 */
export function deriveAiStep(state: PipelineState, phase: string): { status: 'pending' | 'active' | 'done' | 'error'; detail: string } {
  const aiJobs = state.jobs.filter((j) => j.fileCount === 0)
  const wait = aiBatchWait(state)
  const notRun = aiNotRun(state)
  const queued = aiQueued(state)
  const queuedWait = queued ? aiQueuedWait(state) : null
  let status: 'pending' | 'active' | 'done' | 'error'
  if (aiJobs.length === 0) status = phase === 'completed' && notRun == null && !queued ? 'done' : 'pending'
  else if (wait) status = 'pending'
  else if (aiAnalysisStatus(state)?.active) status = 'active'
  else if (aiJobs.some((j) => j.status === 'failed')) status = 'error'
  else status = 'done'
  const detail =
    wait ? batchWaitText(wait)
    : notRun != null ? `Not run: ${notRun}`
    : queued ? (queuedWait ? batchWaitText(queuedWait) : 'Waiting for the next GPU run')
    : status === 'pending' ? 'Waiting for upload to finish'
    : status === 'error' ? 'Analysis failed: see the technical details'
    : status === 'done' ? 'Species identified'
    : 'Detecting animals, then identifying species'
  return { status, detail }
}

/**
 * True when a poll changed what the dock shows for a job. A job that starts waiting for the GPU
 * batch stays queued, so the wait and the batch flag count as changes themselves.
 */
export function jobChanged(prev: PipelineJob, next: PipelineJob): boolean {
  return (
    prev.status !== next.status ||
    prev.serverStatus !== next.serverStatus ||
    (prev.summary?.uploaded ?? null) !== (next.summary?.uploaded ?? null) ||
    prev.progress !== next.progress ||
    prev.message !== next.message ||
    (next.eventCount ?? 0) > (prev.eventCount ?? 0) ||
    !prev.batchWait !== !next.batchWait ||
    !prev.gpuBatch !== !next.gpuBatch ||
    (prev.aiNotRun ?? null) !== (next.aiNotRun ?? null) ||
    !prev.aiQueued !== !next.aiQueued ||
    (prev.aiWaitMinutes ?? null) !== (next.aiWaitMinutes ?? null)
  )
}

/** Whether the server has finished with a job, by its own status, not the dock's 99.9% shortcut. */
export function serverDone(job: PipelineJob): boolean {
  return TERMINAL_STATUSES.includes(job.serverStatus ?? job.status)
}

/**
 * Every photo the browser sent is stored on the server: all of them uploaded, none failed, and
 * every upload job finished on the server without a failure. The SD card can come out, and the
 * grid's "uploading" cards have their rows, even while the AI still waits for the next GPU run.
 */
export function uploadsStored(state: PipelineState): boolean {
  const uploads = state.jobs.filter((j) => j.fileCount > 0)
  return state.totalFiles > 0
    && state.uploadedFiles >= state.totalFiles
    && (state.failedFiles ?? 0) === 0
    && !state.uploadError
    && uploads.length > 0
    && uploads.every((j) => serverDone(j) && (j.serverStatus ?? j.status) !== 'failed' && (j.summary?.failed ?? 0) === 0)
}

/**
 * Photos of this upload on the server for good: saved to storage, or skipped as already in the
 * library. The panel counts both its steps and its headline against the upload's whole total, so
 * "Saved to storage" can't read 94% while 330 of 3580 photos are saved: a job's own progress only
 * covers the photos sent so far.
 */
export function photosStored(state: PipelineState): number {
  return state.jobs
    .filter((j) => j.fileCount > 0)
    .reduce((n, j) => n + (j.summary?.uploaded ?? 0) + (j.summary?.skipped ?? 0), 0)
}

/**
 * The panel's headline fraction, 0 to 1, or null when it shows none. Until every photo is stored it
 * is the share of the whole upload on the server, the number the user waits on before the SD card
 * can come out. Only then does it follow the AI job, and not while that waits for the GPU run,
 * where 0% would read as stuck. Before, a followed AI job took the headline from the start, so it
 * sat at 0% while photos were still being sent.
 */
export function headlineProgress(state: PipelineState): number | null {
  const total = state.totalFiles
  if (!uploadsStored(state)) return total > 0 ? Math.min(1, photosStored(state) / total) : 0
  const ai = aiAnalysisStatus(state)
  if (!ai?.active) return 1
  return aiBatchWait(state) ? null : ai.progress
}

/**
 * The dock's line once `uploadsStored`: every photo is on the server, so the SD card can come out.
 * Until then it may hold the only copy: a photo uploaded but not yet saved is not retried if its
 * save fails (the uploading-photos guide says so). Photos already in the library count as stored.
 */
export function cardSafeText(total: number, skipped: number): string {
  const all = `All ${total} photo${total !== 1 ? 's are' : ' is'} on the server`
  const already = skipped > 0 ? ` (${skipped} ${skipped !== 1 ? 'were' : 'was'} already in your library)` : ''
  return `${all}${already}. You can remove the SD card.`
}

/**
 * The dock's line when photos were not sent: how many, the first batch's reason, and what to do.
 * Before #647 a batch with no reason left the line to the skipped note, "Nothing to do".
 */
export function notSentText(failed: number, reason?: string | null): string {
  const why = reason?.trim().replace(/\.$/, '')
  return `${failed} photo${failed !== 1 ? 's' : ''} not sent${why ? `: ${why}` : ''}. Upload the same photos again before you clear the SD card; those already in your library are skipped.`
}
