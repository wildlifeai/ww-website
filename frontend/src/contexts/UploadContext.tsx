/* eslint-disable react-refresh/only-export-components */
/**
 * UploadContext, the global upload pipeline state.
 *
 * Holds everything that must outlive the /upload-data page (UploadFlow):
 * the multi-batch API loop, upload-job polling and the progress dock, so an
 * upload keeps going while the user navigates away.
 *
 * Usage:
 *   const { startUpload, dockState, pipelineState, phase } = useUploadStore()
 */
import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from 'react'
import { apiClient } from '../lib/apiClient'
import { MAX_PREVIEWS, registerLocalPreviews } from '../lib/localPreviewStore'
import { derivePhase, type UploadPhase } from '../lib/uploadPhase'
import { assignedPerFile, planBatches } from '../lib/uploadPlanning'
import type { PipelineState, PipelineJob, LogEntry } from '../components/toolkit/PipelineStatusBox'
import { jobChanged, serverDone, uploadsStored } from '../components/toolkit/pipelineProgress'
import { applyPoll, fetchJobStatuses, mergeJobStatus, nextPollDelay, POLL_MS } from '../lib/jobStatusPoll'

// Re-exported for existing consumers; implementations live in lib/ so they
// can be unit-tested without React or the API client.
export { derivePhase } from '../lib/uploadPhase'
export type { UploadPhase } from '../lib/uploadPhase'

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

export type DockState = 'hidden' | 'minimised' | 'medium'

/** One just-uploaded file bound to its deployment, used to render optimistic grid cards. */
export interface PendingUpload {
  fileName: string
  deploymentId: string
}

/** Minimal deployment shape needed for coordinate fallback and stats. */
export interface UploadDeployment {
  id: string
  project_id: string
  name: string | null
  location_name: string | null
  latitude: number | null
  longitude: number | null
  deployment_start: string | null
  timezone?: string | null
}

/** The browser's "leave site?" prompt while batches are still sending. */
function warnWhileSending(e: BeforeUnloadEvent) {
  e.preventDefault()
}

export interface StartUploadOptions {
  /** Precise deployment ids the images belong to (for the annotations filter/redirect). */
  resolvedDeploymentIds?: string[]
  /** Per-file → deployment mapping, for the optimistic Annotations grid before DB rows exist,
   *  in send order: each row that lands retires the first card of its deployment. */
  pending?: PendingUpload[]
  /** Capture-session bindings from the triage step, one deployment per group of files, by place
   *  in `files`. A batch ends where the assigned deployment changes, because
   *  assigned_deployment_id is one value per request. This is the only source of a deployment
   *  assignment. */
  sessionAssignments?: { deploymentId: string; indices: number[] }[]
  /** Run the AI pipeline + Wildlife Brain after upload (the server's default is true). */
  runAi?: boolean
}

interface UploadContextValue {
  // ── Pipeline ───────────────────────────────────────────────────────────────
  pipelineState: PipelineState
  phase: UploadPhase
  /** True while a batch loop is running or upload jobs are still in-flight. */
  isActive: boolean

  // ── Actions ────────────────────────────────────────────────────────────────
  /** Kick off a multi-batch image upload, sending `files` in the order given, and show the dock. */
  startUpload: (
    files: File[],
    paths: string[],
    archive: boolean,
    deployments: UploadDeployment[],
    options?: StartUploadOptions,
  ) => Promise<void>
  clearUpload: () => void

  // ── Dock ───────────────────────────────────────────────────────────────────
  dockState: DockState
  setDockState: (s: DockState) => void

  /** Files still uploading, keyed to their deployment — powers the optimistic Annotations grid. */
  pendingUploads: PendingUpload[]
  /** When the current upload started (ms since epoch), or null; real rows created after it retire the optimistic cards. */
  pendingSince: number | null

  // ── WS5-T6: deployment IDs from the most recent upload ────────────────────
  /** IDs of deployments included in the last upload batch. */
  uploadedDeploymentIds: string[]
}

// ─────────────────────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────────────────────

const EMPTY_PIPELINE: PipelineState = {
  totalFiles: 0,
  uploadedFiles: 0,
  failedFiles: 0,
  jobs: [],
  logs: [],
  lastUpdateTs: 0,
  uploadError: null,
}

// ─────────────────────────────────────────────────────────────────────────────
// Context
// ─────────────────────────────────────────────────────────────────────────────

const UploadContext = createContext<UploadContextValue | null>(null)

// ─────────────────────────────────────────────────────────────────────────────
// Provider
// ─────────────────────────────────────────────────────────────────────────────

const BATCH_SIZE = 10

export function UploadProvider({ children }: { children: React.ReactNode }) {
  const [pipelineState, setPipelineState] = useState<PipelineState>(EMPTY_PIPELINE)
  const [dockState, setDockState] = useState<DockState>('hidden')
  const [uploadedDeploymentIds, setUploadedDeploymentIds] = useState<string[]>([])
  const [pendingUploads, setPendingUploads] = useState<PendingUpload[]>([])
  const [pendingSince, setPendingSince] = useState<number | null>(null)

  // Guards and tracking refs (don't need re-render)
  const busyRef = useRef(false)
  const lastSeenSeqRef = useRef<Record<string, number>>({})

  const phase = derivePhase(pipelineState)
  const isActive =
    phase === 'uploading' || phase === 'processing' || phase === 'stalled'

  // ── Clear ──────────────────────────────────────────────────────────────────
  const clearUpload = useCallback(() => {
    if (busyRef.current) return          // don't clear mid-upload
    setPipelineState(EMPTY_PIPELINE)
    setDockState('hidden')
    setUploadedDeploymentIds([])
    setPendingUploads([])
    setPendingSince(null)
    lastSeenSeqRef.current = {}
  }, [])

  // Once the pipeline is terminal every batch has registered its media rows, so the optimistic
  // grid cards are redundant (the real rows dedup them out): drop them. This runs during render
  // on the phase change rather than in an effect, so the cards never outlive the terminal render.
  // The dock follows the same edges: it folds to the pill once every batch is sent and the
  // server is processing, so it stops covering the page, and opens again on the result
  // (UI audit 01 E3). A user who opens it while processing keeps it open.
  const [lastPhase, setLastPhase] = useState(phase)
  if (phase !== lastPhase) {
    setLastPhase(phase)
    if (phase === 'completed' || phase === 'failed') {
      setPendingUploads([])
      setPendingSince(null)
      if (dockState === 'minimised') setDockState('medium')
    }
    if (phase === 'processing' && lastPhase === 'uploading' && dockState === 'medium') setDockState('minimised')
  }
  // Once every photo is stored the grid's uploading cards have their rows, though the pipeline may
  // wait hours more for the GPU run (AWS): drop them then, or the page counts "74 uploading".
  const stored = uploadsStored(pipelineState)
  const [lastStored, setLastStored] = useState(stored)
  if (stored !== lastStored) {
    setLastStored(stored)
    if (stored) {
      setPendingUploads([])
      setPendingSince(null)
    }
  }

  // ── Job polling ────────────────────────────────────────────────────────────
  useEffect(() => {
    const { jobs } = pipelineState
    if (jobs.length === 0) return

    // Polled until the server says each job ended, not the dock's 99.9% shortcut: an upload job
    // writes its summary (the "saved" count) as it finishes.
    if (jobs.every(serverDone)) return

    // One request per poll for every unfinished job, and the next poll only after this one's
    // answer (lib/jobStatusPoll.ts): a request per job, every 2 s, throttled the API on a large
    // upload and failed the upload's own batches. A poll that changes nothing waits longer before
    // the next one, up to 30 s; a change sets the jobs, which starts this effect again at 2 s.
    // While the tab is hidden the dock does not poll, and it polls at once when the tab is shown.
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let delay = POLL_MS
    let waitingForTab = false
    const tick = () => {
      if (document.visibilityState === 'hidden') waitingForTab = true
      else void poll()
    }
    const onVisibilityChange = () => {
      if (cancelled || !waitingForTab || document.visibilityState !== 'visible') return
      waitingForTab = false
      delay = POLL_MS
      void poll()
    }
    const poll = async () => {
      try {
        const answers = await fetchJobStatuses(apiClient.post, jobs.flatMap((job) => (serverDone(job) ? [] : [job.id])))
        if (cancelled) return
        const updates = jobs.map((job): PipelineJob => {
          const j = serverDone(job) ? undefined : answers.get(job.id)
          return j ? mergeJobStatus(job, j) : job
        })

        let changed = false
        const logsToAdd: LogEntry[] = []
        // Jobs spawned by a running job (e.g. AI analysis offloaded to the GPU
        // worker) that the dock should chain onto so it keeps polling + the dock
        // stays open until the follow-on finishes, each with the job that named it.
        const childJobsToAdd: { parent: string; job: PipelineJob }[] = []

        for (let i = 0; i < jobs.length; i++) {
          const prev = jobs[i]
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          const next = updates[i] as any

          if (jobChanged(prev, next)) changed = true

          // Structured event consumption (seq-based de-dup)
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          const events: any[] = next._events ?? []
          const prevSeq = lastSeenSeqRef.current[next.id] ?? -1
           
          const newEvents = events
            .sort((a: any, b: any) => a.seq - b.seq)
            .filter((e: any) => e.seq > prevSeq)

          if (newEvents.length > 0) {
            lastSeenSeqRef.current[next.id] = newEvents[newEvents.length - 1].seq
            changed = true

            for (const evt of newEvents) {
              let level: LogEntry['level'] = 'info'
              if (evt.type === 'file_success' || evt.type === 'phase_complete')
                level = 'success'
              if (evt.type === 'file_failure' || evt.type === 'stall_warning')
                level = 'error'
              if (evt.type === 'file_skip') level = 'warning'
              if (evt.type === 'heartbeat') level = 'warning'

              logsToAdd.push({
                ts: new Date(evt.timestamp).getTime() || Date.now(),
                level,
                message: evt.message,
              })

              // Chain onto a spawned follow-on job (e.g. offloaded AI analysis).
              const childId: string | undefined = evt.child_job_id
              if (
                childId &&
                !jobs.some((j) => j.id === childId) &&
                !childJobsToAdd.some((c) => c.job.id === childId)
              ) {
                childJobsToAdd.push({ parent: next.id, job: { id: childId, status: 'queued', progress: 0, fileCount: 0 } })
              }
            }
          } else if (next.message && next.message !== prev.message && events.length === 0) {
            // Fallback for job types without structured events
            let level: LogEntry['level'] = 'info'
            if (
              next.status === 'completed' ||
              next.status === 'completed_with_errors'
            )
              level = 'success'
            if (next.status === 'failed') level = 'error'
            logsToAdd.push({ ts: Date.now(), level, message: next.message })
          }

          delete next._events
        }

        // De-duplicate simultaneous identical log messages
        const seen = new Set<string>()
        const deduped = logsToAdd.filter((l) => {
          if (seen.has(l.message)) return false
          seen.add(l.message)
          return true
        })

        if (!changed && childJobsToAdd.length === 0) delay = nextPollDelay(delay)
        if (changed || childJobsToAdd.length > 0) {
          setPipelineState((prev) => ({
            ...prev,
            // Into the list as it is now, not the one this poll started from: a batch sent
            // meanwhile keeps its job (#602). Newly-spawned follow-on jobs are appended so the
            // dock keeps polling them; the effect re-runs on the new jobs list and the dock stays
            // open until every job (including the chained AI job) is terminal.
            jobs: applyPoll(prev.jobs, updates, childJobsToAdd),
            logs: [...prev.logs, ...deduped],
            lastUpdateTs: Date.now(),
          }))
        }
      } catch (e) {
        console.error('[UploadContext] polling failed', e)
      } finally {
        if (!cancelled) timer = setTimeout(tick, delay)
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    timer = setTimeout(tick, delay)

    return () => {
      cancelled = true
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pipelineState.jobs])

  // ── startUpload ────────────────────────────────────────────────────────────
  const startUpload = useCallback(
    async (
      files: File[],
      paths: string[],
      archive: boolean,
      deployments: UploadDeployment[],
      { resolvedDeploymentIds, pending, sessionAssignments, runAi = true }: StartUploadOptions = {},
    ): Promise<void> => {
      if (busyRef.current) return
      busyRef.current = true
      // A reload or tab close while the batch loop runs drops every batch not yet sent. The
      // upload page guards only its staged selection and unmounts long before the loop ends, so
      // the loop guards the tab itself until its last batch (#143). Server-side processing
      // carries on without the tab, so it is not guarded.
      window.addEventListener('beforeunload', warnWhileSending)

      // Files arrive in the grid's order (selectForUpload). Remember which deployment each
      // position was assigned in triage, so a batch never mixes two.
      const perFileDeployment = assignedPerFile(files.length, sessionAssignments)

      // Deployment IDs for the post-upload annotations filter/redirect: prefer the precise set
      // the page resolved (folder-prefix matches ∪ manual assignment); fall back to all.
      setUploadedDeploymentIds(
        resolvedDeploymentIds && resolvedDeploymentIds.length ? resolvedDeploymentIds : deployments.map(d => d.id),
      )
      setPendingUploads(pending ?? [])
      setPendingSince(Date.now())

      // Instant thumbnails: mint object URLs from the user's own files now, so the
      // Annotations grid can show them within ~1s (before any server rendition). Only the
      // first files to be sent: the store's cap would evict the first of a large upload (#620).
      registerLocalPreviews(files.slice(0, MAX_PREVIEWS))

      // Batch boundaries must never span two deployments — see lib/uploadPlanning.
      const batchPlan = planBatches(files.length, perFileDeployment, BATCH_SIZE)
      const totalBatches = batchPlan.length
      lastSeenSeqRef.current = {}

      // Initialise state, show dock
      setPipelineState({
        totalFiles: files.length,
        uploadedFiles: 0,
        failedFiles: 0,
        uploadError: null,
        jobs: [],
        logs: [
          {
            ts: Date.now(),
            level: 'info',
            message: `Starting upload for ${files.length} image${files.length !== 1 ? 's' : ''} (${totalBatches} batch${totalBatches !== 1 ? 'es' : ''})…`,
          },
        ],
        lastUpdateTs: Date.now(),
      })
      setDockState('medium')

      try {
        for (const [planIdx, plan] of batchPlan.entries()) {
          const i = plan.start
          const batchNum = planIdx + 1
          const batchEnd = plan.end
          const chunk = files.slice(plan.start, plan.end)
          const chunkPaths = paths.slice(plan.start, plan.end)

          setPipelineState((prev) => ({
            ...prev,
            logs: [
              ...prev.logs,
              {
                ts: Date.now(),
                level: 'info',
                message: `Batch ${batchNum}/${totalBatches}: images ${i + 1}–${batchEnd}…`,
              },
            ],
            lastUpdateTs: Date.now(),
          }))

          // Each batch's previews as it is sent, so the photos landing next have theirs.
          registerLocalPreviews(chunk)

          const formData = new FormData()
          for (const f of chunk) formData.append('files', f)
          for (const p of chunkPaths) formData.append('paths', p)
          if (archive) formData.append('archive', 'true')
          formData.append('run_ai', String(runAi))
          // Every file in this batch shares one deployment by construction (see batchPlan).
          if (plan.assigned) formData.append('assigned_deployment_id', plan.assigned)

          try {
            // A batch the API refuses for its rate limit waits and goes again, never failed for
            // it (#647): a folder already in the library answers each batch at once.
            const response = await apiClient.upload('/api/exif/parse', formData, (seconds) =>
              setPipelineState((prev) => ({
                ...prev,
                logs: [
                  ...prev.logs,
                  { ts: Date.now(), level: 'warning', message: `Batch ${batchNum}: the server asks to slow down, sending it again in ${seconds} s.` },
                ],
                lastUpdateTs: Date.now(),
              })),
              // A dropped connection sends the batch again too, a few times, before it counts as
              // failed: photos the server already took are skipped on the next try.
              (seconds, attempt) => setPipelineState((prev) => ({
                ...prev,
                logs: [
                  ...prev.logs,
                  { ts: Date.now(), level: 'warning', message: `Batch ${batchNum}: the connection dropped, sending it again in ${seconds} s (try ${attempt}).` },
                ],
                lastUpdateTs: Date.now(),
              })),
            )
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const data: any = response.data ?? {}
            const uploadJob = data.upload_job

            setPipelineState((prev) => {
              const logs = [...prev.logs]
              const jobs = [...prev.jobs]
              let uploadError = prev.uploadError ?? null
              // Files in this batch the server accepted but will never store (no upload job).
              let failedInBatch = 0

              if (uploadJob) {
                // The server can refuse the whole storage step: no archive
                // configured (S3_BUCKET unset), or not requested.
                // Images are then never stored AND never get a media row (the
                // upload job is what creates them), so this must read as a
                // failure rather than passing silently: production ran this
                // branch for weeks while the dock showed a green tick.
                if (uploadJob.enabled === false) {
                  const why = uploadJob.reason === 'server_disabled'
                    ? 'Image storage is not configured on this server, so nothing was saved. Contact an administrator.'
                    : `Image storage was not used (${uploadJob.reason ?? 'unknown reason'}), so nothing was saved.`
                  logs.push({ ts: Date.now(), level: 'error', message: why })
                  uploadError = uploadError || why
                }
                // Server blocked images whose deployment the user can't access (enforced
                // regardless of the client-side warning).
                if (uploadJob.blocked_deployments?.length) {
                  logs.push({
                    ts: Date.now(),
                    level: 'warning',
                    message: `${uploadJob.blocked_deployments.length} deployment${uploadJob.blocked_deployments.length !== 1 ? 's' : ''} skipped: you can't upload to them.`,
                  })
                }
                if (uploadJob.status === 'skipped') {
                  const reason =
                    uploadJob.reason === 'no_files_stored'
                      ? 'images already exist (duplicates)'
                      : uploadJob.reason
                  logs.push({
                    ts: Date.now(),
                    level: 'warning',
                    message: `Batch ${batchNum} skipped: ${reason}`,
                  })
                } else if (uploadJob.job_id) {
                  jobs.push({
                    id: uploadJob.job_id,
                    status: uploadJob.status || 'queued',
                    progress: 0,
                    fileCount: uploadJob.file_count || chunk.length,
                  })
                  if ((uploadJob.duplicates_skipped ?? 0) > 0) {
                    logs.push({
                      ts: Date.now(),
                      level: 'warning',
                      message: `${uploadJob.duplicates_skipped} already exist (skipped).`,
                    })
                  }
                  if ((uploadJob.file_count ?? 0) > 0) {
                    logs.push({
                      ts: Date.now(),
                      level: 'success',
                      message: `Buffered. Saving ${uploadJob.file_count} images to storage.`,
                    })
                  }
                } else if (uploadJob.status === 'error') {
                  // The server took the files but could not start their upload job (on the bench
                  // run: a dropped database connection while enqueueing). Nothing in this batch
                  // gets a media row, so count it as failed and say so in the dock; a log line
                  // alone left "2 photos missing" invisible.
                  const why = `Batch ${batchNum} was not saved: ${uploadJob.error || 'unknown error'}`
                  logs.push({ ts: Date.now(), level: 'error', message: why })
                  uploadError = uploadError || why
                  failedInBatch = batchEnd - i
                }
              } else if (!archive) {
                logs.push({
                  ts: Date.now(),
                  level: 'success',
                  message: `Images ${i + 1}–${batchEnd} extracted.`,
                })
              }

              // Count this batch's files, don't jump to the absolute position:
              // batchEnd re-absorbs any earlier batch that failed, so uploaded +
              // failed exceeded the total and derivePhase went terminal while
              // later batches were still sending (dropping the optimistic grid
              // early and overstating "X of Y photos" in the dock).
              return {
                ...prev,
                uploadedFiles: prev.uploadedFiles + (batchEnd - i) - failedInBatch,
                failedFiles: (prev.failedFiles ?? 0) + failedInBatch,
                jobs,
                logs,
                uploadError,
                lastUpdateTs: Date.now(),
              }
            })

            // enabled:false is a server-wide condition (no archive configured, or
            // not requested), not a property of this batch - every remaining
            // batch would upload its bytes just to get the same refusal. Stop
            // here and count the unsent files as failed so the dock's totals
            // stay honest.
            if (uploadJob && uploadJob.enabled === false) {
              const remaining = files.length - batchEnd
              if (remaining > 0) {
                setPipelineState((prev) => ({
                  ...prev,
                  logs: [
                    ...prev.logs,
                    {
                      ts: Date.now(),
                      level: 'error',
                      message: `Stopping, not sending the remaining ${remaining} photo${remaining === 1 ? '' : 's'}: the server refuses image storage, so they would be discarded too.`,
                    },
                  ],
                  failedFiles: (prev.failedFiles ?? 0) + remaining,
                  lastUpdateTs: Date.now(),
                }))
              }
              break
            }
          } catch (e: unknown) {
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const err = e as any
            const msg =
              err?.response?.data?.detail ??
              err?.response?.data?.error?.message ??
              err?.message ??
              String(err)
            const batchCount = plan.end - plan.start
            setPipelineState((prev) => ({
              ...prev,
              logs: [
                ...prev.logs,
                {
                  ts: Date.now(),
                  level: 'error',
                  message: `Batch ${batchNum} failed: ${msg}`,
                },
              ],
              // Count the batch as FAILED - never as uploaded. Advancing
              // uploadedFiles here made a total failure render as
              // "N of N photos · Pipeline Complete 100%".
              failedFiles: (prev.failedFiles ?? 0) + batchCount,
              // Surface the first error where the user can see it without
              // expanding the technical log
              uploadError: prev.uploadError || msg,
              lastUpdateTs: Date.now(),
            }))
          }
        }
      } finally {
        busyRef.current = false
        window.removeEventListener('beforeunload', warnWhileSending)
      }
    },
    [],
  )

  return (
    <UploadContext.Provider
      value={{
        pipelineState,
        phase,
        isActive,
        startUpload,
        clearUpload,
        dockState,
        setDockState,
        uploadedDeploymentIds,
        pendingUploads,
        pendingSince,
      }}
    >
      {children}
    </UploadContext.Provider>
  )
}

// ─────────────────────────────────────────────────────────────────────────────
// Hook
// ─────────────────────────────────────────────────────────────────────────────

export function useUploadStore(): UploadContextValue {
  const ctx = useContext(UploadContext)
  if (!ctx) throw new Error('useUploadStore must be used within <UploadProvider>')
  return ctx
}

