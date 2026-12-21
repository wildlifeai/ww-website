# Frontend architecture

Hooks, the API client, and the abstractions to reuse rather than duplicate.

Preferred flow:

```text
pages
  ↓
components
  ↓
hooks
  ↓
apiClient
```

Rules:

* Use `apiClient` for backend communication
* Use TanStack Query for server state
* Keep route components thin
* Prefer reusable components
* Prefer hooks for complex state management
* Avoid direct `fetch()` calls when `apiClient` already provides the functionality
* Avoid duplicating API response parsing logic
* `useAuth` keeps one `user` object per signed-in person (`lib/authUser.ts`): Supabase re-sends
  the session on every token refresh, and a new object reset every effect keyed on `user`
  (#154). Keep that guard, and key new effects on `user?.id` where the object is not needed.
  Drop what must not outlive a session in the `SIGNED_OUT` listener at the top of
  `hooks/useAuth.ts`, not in `logout`: it runs once for the app and also sees a sign-out in
  another tab and a session that can no longer refresh (#558).
* A page filtered by the top-bar project picker reads `queryProjectIds` and `noProjectSelected`
  from `useProjectSelection` and renders `NoProjectSelected` when nothing is ticked. An empty
  selection means none, never all; the rule lives in `lib/projectSelection.ts` (#214). Sign-in
  selects one project, the one whose newest deployment started last (`defaultProjectId`), read
  in the same request as the project list. The list leaves archived projects out (#657), and so
  does Home; a new list of the user's projects does too, and only Settings shows them.
* The project list refetches when the user returns to the tab, at most every 30 s
  (`lib/tabReturnRefresh.ts`), without a loading state. A website write that creates, deletes,
  restores or renames a project calls `reloadProjects()`, or the top-bar and upload pickers miss
  it (#299).
* What the user may do in a project comes from `useProjectRoles()` (`canView`, `canWrite`,
  `isProjectAdmin`, `isOrgManager`, `managesAnyOrg`, `isSystemAdmin`, `loading`), one shared
  query of the user's own `user_roles`, with the rules in `lib/projectRoles.ts` mirroring
  `has_project_role`. Hide what the role cannot do rather than show it and fail; don't read
  `user_roles` again in a component. `useIsAdmin` is a thin wrapper over it.
* Every Supabase update asks for the changed rows (`.select('id')`) and treats none as a refusal:
  RLS refuses an update as "0 rows, no error". Observations go through `updateObservations` and
  `deleteObservation` (`lib/observationWrites.ts`), which throw on 0 rows.
* Read observations for a count, chart or species list through `fetchLiveObservations`
  (`lib/liveObservations.ts`), never a bare `from('observations')`: a deleted photo leaves its
  observations behind ([03-DATA-AND-SYNC](../../../documentation/onboarding/03-DATA-AND-SYNC.md), #198).
  Where ww-backend counts them for you, call its function instead of reading every row: Insights
  uses `insights_observation_counts` and `deployment_daily_counts` (`lib/insightsReads.ts`, #334).
* A route whose feature flag is off answers HTTP 200 with `FEATURE_DISABLED`, which `apiClient`
  throws; read it with `isFeatureDisabled` (`lib/featureFlags.ts`), never a 404 or a message
  (#559). Show a link to a flagged feature (the GBF report card) only when
  `useFeatureEnabled(feature, id)` is true: one cached probe per feature, not one per row
  (`lib/featureFlags.ts`, UI audit decision 6). The probe can take seconds on Lambda. The
  Wildlife Brain has no flag, so its pages (Cluster Review, UMAP) need no probe (#563).
* A route that raises `HTTPException` reaches `apiClient` as code `UNKNOWN` with the `detail` as
  its message, and the status is lost, so match the message (`inatErrorNotice` in
  `lib/inatPublish.ts`).
* A guide's text is a chunk of its own: the public guides index in the first-load chunk imports
  only each guide's frontmatter (the `ww-guide-meta` plugin in `vite.config.ts`, `?meta`), and
  `GuideDetailPage` loads the text. Don't import a guide's markdown anywhere eager, or every
  guide lands in the 175 kB first-load budget again (about 1.3 kB brotlied for a 4 KB guide).
* On AWS a GPU job (AI analysis, grouping) stays `queued` until a REANNZ batch leases it, and
  the job API sets `batch_wait` meanwhile, with the run that takes it (`next_run_at`, from
  `BATCH_CRON_UTC_TIMES`) and a fallback wait (`usual_wait_minutes`): word it with `batchWaitText`
  (`lib/batchWait.ts`), never as a run at 0% or a hard-coded hour (#460), and name what waits by
  the job's `kind` with `waitingWork`: AI analysis, the Wildlife Brain's grouping, or both
  (#574). The upload job's final message states the same wait with the backend's
  `store.batch_wait_phrase`, so change the two together (#432). A batch job (`gpu_batch`) reports every few minutes, so the dock's 15 s stall
  rule skips it. The upload dock keeps a polled job only when `jobChanged`
  (`components/toolkit/pipelineProgress.ts`) counts a change, so a new job field the dock shows
  must count there, or a job whose status stays `queued` never shows it. Read several jobs with
  one `POST /api/jobs/status` (`lib/jobStatusPoll.ts`), never a request per job, and start the next
  poll after the last one answered: the API runs at most 10 at once on Lambda, and a throttled
  answer reaches the browser as "Could not reach the server". A poll that changes nothing waits
  1.5 times longer before the next, up to 30 s (`nextPollDelay`), and a hidden tab does not poll
  at all: every poll is logged by Supabase against the organisation's log ingestion quota, and a
  dock left open on a long AI job used half of a day's quota. Apply the answer to the job list as
  it is then (`applyPoll`), never write back the list the poll started from: a batch sent
  meanwhile lost its job, and a lost AI job was never followed (#602).
* A job's final `message` shows on the site only for a job with no events, or beside a
  `result_url`'s download link: the dock and Processing history show an upload's events. So a
  line the uploader must read is an event, and a fact the dock acts on is a field of the job's
  `result`, as `result.ai` is (`aiNotRun` and `aiQueued` in `pipelineProgress.ts`, #432). The
  dock can finish without following the AI job the upload queued, so its title and AI step read
  `result.ai`, not the absence of an AI job (#573), and state the wait from
  `result.usual_wait_minutes` (#602).
* A page that listens to Supabase Realtime reads again after every re-subscribe and on return to
  the tab: Realtime does not resend changes missed while disconnected, and `refetchOnWindowFocus`
  is off site-wide (`lib/queryClient.ts`). LoRaWAN values arrive in `lorawan_parsed_messages`, a
  moment after their `lorawan_messages` row, so listen for the decoded row. The Realtime page's
  `hooks/useFieldLive.ts` does both.
* A camera's health (`health_state`, `health_reasons` in `deployment_latest_lorawan`) is worked
  out once in ww-backend for the website, the app and the alerts (ww-backend#381); don't decode
  self-test bits or compare counters here. The page adds only silence, from the deployment's
  `lorawan_ping_minutes`, and "Not registered for LoRaWAN" for a camera with no `device_eui`, whose
  messages lorawan-ingest cannot link (#525), and words the reason codes, all in
  `lib/cameraState.ts` (#427). `devices.device_eui` has no format check or unique index in
  ww-backend, so Admin Devices checks both before it writes (`lib/deviceEui.ts`).
* A camera's settings go to it by LoRaWAN downlink through ww-backend's `lorawan-downlink` function,
  which does every check; the Realtime page only hides the controls from non-admins and words the
  refusals and each request's status (`lib/lorawanDownlinks.ts`, #521). `functions.invoke` turns a
  non-2xx answer into an error whose `context` is the response, so read the function's code from
  `error.context.json()`, as `camtrapExport.ts` does.
* React Doctor's command and gate are in `AGENTS.md`, "Validate before committing". Rules
  switched off for the repo are in `frontend/doctor.config.json`.

Frontend should focus on presentation and user interaction rather than business logic.
