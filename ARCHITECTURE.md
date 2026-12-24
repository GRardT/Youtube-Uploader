# Architecture Guide

This document describes the current runtime architecture, module boundaries, and internal contracts for the YouTube Uploader desktop application.

## Goals

- Keep upload behavior stable during refactors.
- Make cross-module contracts explicit.
- Document where business logic lives vs. where persistence/UI plumbing lives.
- Keep upload lifecycle safety and queue orchestration reflected in this current
  architecture guide rather than old implementation plan documents.

## Runtime Flow

1. `main.pyw` validates config, initializes managers, then starts GUI.
2. `AuthManager` initializes YouTube client and playlist cache.
3. GUI loads preferences and the persisted queue, wires callbacks, applies
   automation settings, and starts background recovery even if watching is off.
4. `UploadQueueRuntime` owns the queue worker lifecycle and runs
   `UploadQueueDispatcher`, which polls enabled entries sequentially and calls
   `BatchUploader`.
5. `BatchUploader` submits files that have either a current `.ready` marker or
   a settled modified timestamp through `UploadManager`.
6. `UploadExecutor` serializes durable jobs and advances their safety phases.
7. Resumable upload, processing verification, playlist membership, and verified archival run in that order.
8. `StateManager` persists upload jobs transactionally and retains the existing stores for non-upload state and compatibility.

## Upload Lifecycle and Storage Layout

This section is the canonical reference for the durable upload phase model,
where working files live, and what the SQLite journal guarantees. The
executor is the only production component that advances job phases; the
Recovery window is an operator interface over the same journal.

### Phase Model

The phase dispatch is implemented in
[`UploadExecutor._process_claimed_job`](services/upload_executor.py). Terminal
phases for automatic processing are defined by `TERMINAL_PHASES` in
[`UploadJobStore`](storage/upload_job_store.py).

| Phase | Meaning | Automatic recovery | Recovery window | Typical next phase |
| --- | --- | --- | --- | --- |
| `discovered` | A durable job was created from a queue scan or manual selection. | Yes | No | `staging` |
| `staging` | Source readiness is being checked and a verified snapshot is being created, or a failed copy is waiting for its next attempt. | Yes | No | `staged`, `review_required`, `failed` |
| `staged` | The staging snapshot is hash-verified and ready to upload. | Yes | No | `uploading` |
| `uploading` | Media is transferring through a resumable session. | Yes | No | `remote_accepted`, `retry_wait`, `review_required` |
| `retry_wait` | The upload is scheduled for retry after a transient or quota failure, resuming the persisted resumable session when one exists. | Yes | No | `uploading` |
| `remote_accepted` | YouTube returned a video ID; remote verification has not finished. | Yes | No | `processing` |
| `processing` | The executor is checking YouTube's upload and processing status. After `PROCESSING_WAIT_LIMIT_SECONDS` the queue moves on and later passes check it again. | Yes | No | `playlist_pending`, `archive_pending`, `failed`, `review_required` |
| `playlist_pending` | Required playlist membership is being inserted or verified. | Yes | No | `archive_pending`, `review_required` |
| `archive_pending` | The verified source is being atomically archived. | Yes | No | `cleanup_pending`, `review_required` |
| `cleanup_pending` | The archive is verified; staging files and claimed markers are being removed. | Yes | No | `completed` |
| `completed` | Upload, remote workflow, verified archive, and cleanup all succeeded. | No | No | Terminal |
| `duplicate` | The verified fingerprint already has a completed upload; the source remains in place and is not copied again while its size and modified time are unchanged. | No | No | Terminal |
| `abandoned` | An operator abandoned the job; remaining files were preserved. | No | No | Terminal |
| `failed` | The job reached a proven terminal failure. | No | Yes | Operator action or `abandoned` |
| `review_required` | Remote or local safety evidence is ambiguous and requires explicit operator action. | No | Yes | Operator action or `abandoned` |

`failed` and `review_required` are not terminal states in the database, but
they are excluded from automatic recovery and are the only phases shown in the
Recovery window. `completed`, `duplicate`, and `abandoned` are terminal and do
not appear there. A later queue submission can still revalidate a watch-readiness
`review_required` job when the source marker or file age now satisfies the
readiness rule. An `abandoned` source that remains on disk can be discovered as
a new job on a later scan.

### On-Disk Layout

Watch-mode work is confined to the selected watch folder and its immediate
`Uploaded/` subfolder:

```text
<watch folder>/
├── <source file>                         # original recording
├── <source file>.ready                   # optional producer handoff marker
├── <source file>.ready.claimed.<job-id>  # marker claimed by an active job
├── .youtube-uploader-staging/<job-id>/
│   ├── <source file>.part                # temporary copy, never uploaded
│   ├── <source file>                     # read-only, SHA-256-verified snapshot
│   └── source__<source file>             # temporary archive claim path
└── Uploaded/
    ├── <source file>                     # verified archive
    └── <stem>__<job-id><ext>             # collision-free archive name
```

Details:

- A watched source is accepted only when it has a current `.ready` marker or
  has been unchanged for `WATCH_FILE_SETTLE_SECONDS` (five minutes by default).
  A marker older than the source is ignored for the age-based fallback.
- `.part` is written, flushed, synced, hashed, and then atomically published as
  the read-only staging snapshot. A failed copy removes the temporary file.
- Staging lives inside the source volume so archival can use same-volume
  renames. Staging needs room for one full source copy plus the configured
  256 MiB reserve on that volume.
- The source is moved to `.youtube-uploader-staging/<job-id>/source__<name>`
  before publication to `Uploaded/`. This claim path prevents copy-then-delete
  archival and preserves the source if verification fails.
- `Delete Entry` and `Clear Queue` only remove queue configuration. They do not
  remove source files, staging snapshots, claimed markers, archive files,
  fingerprints, jobs, or recovery evidence.
- A fingerprint duplicate remains in the source folder; its staging snapshot
  and claimed marker are removed. While its size and modified time are
  unchanged, later passes reuse that `duplicate` job. A new recording at the
  same path is staged and fingerprinted again.

### Journal Tables

`upload_jobs.sqlite3` is the authoritative upload journal. It uses WAL mode,
`PRAGMA synchronous = FULL`, an integrity check on open, and a partial unique
index that allows only one active job per source path.

| Table | Purpose | Important invariant |
| --- | --- | --- |
| `upload_jobs` | One row per durable job, including phase, source/staging/archive paths, fingerprints, remote IDs, retry timing, and lease fields. | `source_path` is unique among non-terminal phases; `phase` is the lifecycle state. |
| `upload_job_events` | Append-only event trail for phase changes and diagnostic context. | Every transition records a phase and timestamp; events are read through `list_events`. |
| `upload_fingerprints` | Completed upload identity used for duplicate prevention. | SHA-256 and MD5 are each unique; a conflicting fingerprint blocks completion. |
| `upload_meta` | Migration and journal metadata. | `legacy_migration_complete` prevents repeated legacy import. |
| `upload_execution_leases` | The global single-executor lease row (`upload-executor`). | Only one process may hold the global lease with an unexpired owner record. |

Job leases are stored on each `upload_jobs` row. The global lease serializes
executor work across application processes; the per-job lease prevents two
processes from advancing the same job. Both are renewed before remote or
filesystem side effects.

`mark_workflow_complete(...)` atomically records the completion fingerprint
and moves `archive_pending` or `cleanup_pending` to `cleanup_pending`. It
requires a SHA-256, video ID, and archive path, and rejects a fingerprint that
belongs to another completed job. Cleanup then removes staging content and the
claimed marker before the job becomes `completed`.

For read-only diagnosis, use a SQLite client that opens the database in
read-only mode. Useful checks include:

```sql
SELECT job_id, source_path, phase, next_action_at, last_error
FROM upload_jobs
WHERE phase IN ('review_required', 'failed')
ORDER BY updated_at DESC;

SELECT event_id, phase, message, created_at
FROM upload_job_events
WHERE job_id = ?
ORDER BY event_id;
```

Do not edit the database manually. Use the Recovery window for intervention,
and preserve `-wal`/`-shm` files if a support copy is needed.

### Adding a Phase or Persisted Field

When changing the durable lifecycle:

1. Add the phase to the executor dispatch in
   `services/upload_executor.py` and to every terminal/automatic-recovery
   condition it affects.
2. Update `UploadJobStore.list_recoverable_jobs`,
   `list_review_jobs`, `TERMINAL_PHASES`, and any statistics phase sets.
3. Update GUI phase labels, queue status mapping, and notification behavior.
4. For a new persisted field, update the `upload_jobs` schema, `_UPDATABLE_FIELDS`,
   the transition call sites, and existing-database migration handling.
5. Add focused tests for the transition, recovery classification, and failure
   paths; run the full suite for lifecycle changes.
6. Update this section and the state-file summary in the user guide.

## Layered Responsibilities

### Entry and Composition

- `main.pyw`
  - Composes all managers and the GUI.
  - Owns startup sequencing and fatal startup error handling.
  - Owns `StateManager` cleanup until GUI construction succeeds. The GUI then
    owns worker-aware normal shutdown.

### UI and Platform Integration

- `gui.py`
  - Owns Tkinter UI state, user actions, and notification preferences.
  - Owns construction, the UI-event queue, logging, single-file upload, tray
    and window handling, and shutdown.
  - Its window sections live in mixins under `ui/` that share the same
    instance state and run on the Tk main thread:
    - `ui/layout.py`: widget construction, one builder per section.
    - `ui/upload_settings_panel.py`: privacy/playlist/category controls and
      playlist Refresh/Match/Create/Sort.
    - `ui/queue_panel.py`: queue entries and persistence, worker control,
      activity display, and the active queue dispatcher callback map; adapts
      queue-runtime completion and activity back into Tk presentation.
    - `ui/preferences_panel.py`: preference load/save; applies stored
      automation preferences on startup.
    - `ui/recovery_panel.py`: startup review checks and the recovery dialog.
- `dialog_manager.py`
  - Message boxes and file/folder pickers.
- `system_tray_manager.py`, `window_manager.py`, `notification_manager.py`
  - Tray behavior, window visibility, toast notifications.
- `windows_integration.py`
  - Windows startup shortcut and `StartupApproved` registry integration.
  - Relative process shutdown ordering only; it does not register a Windows
    session-end handler or invoke GUI cleanup.

### Auth and API Client

- `auth_manager.py`
  - OAuth lifecycle, credential refresh, YouTube client lifecycle, playlist refresh.
- `auth/token_store.py`
  - Token persistence + Windows ACL hardening (best effort).
- `auth/oauth_flow.py`, `auth/youtube_client_factory.py`, `auth/playlist_repository.py`
  - Focused auth/client/playlist sub-operations.
  - The playlist repository gives duplicate remote titles ID-qualified dropdown
    labels and retains real titles by playlist ID.

### Upload and Orchestration

- `services/batch_uploader.py`
  - Folder batch sequencing and per-file callback dispatch.
  - Submits every ready file; it does not filter by retry state. Retry
    scheduling belongs to `UploadExecutor` and `UploadRecoveryRunner`.
  - Maps typed upload outcomes into success/skip/fail counters; message-text
    classification is only a compatibility fallback.
- `services/upload_queue.py`
  - Validates persisted queue entries and dispatches enabled folders sequentially.
- `services/upload_queue_runtime.py`
  - Owns the GUI queue dispatcher's worker publication, stop/wake events,
    atomic active-pass/Force Check decision, one-pass override consumption, and
    bounded join.
  - Schedules matching completion through the GUI's existing main-thread queue;
    it owns no Tk state or widgets.
- `services/upload_executor.py`
  - Owns the serialized durable upload state machine and shared execution lock.
  - Is the only production path allowed to advance upload lifecycle phases.
- `services/upload_lease.py`
  - Owns global/job lease acquisition, heartbeat renewal, loss signaling, and
    reverse-order release for each active executor job.
  - Preserves the primary processing/acquisition error if secondary lease
    cleanup also fails.
- `services/upload_recovery.py`
  - Owns the background recovery thread, cooldown/retry scheduling, and
    stop-aware backoff around the executor's serialized job callback.
  - Waits for persisted `next_action_at` times after a scheduled result so
    processing checks yield the executor lock between remote status requests.
  - Waits out an active quota/upload cooldown before resuming any job.
  - Reports shutdown idle only after both recovery and manual execution stop
    within the caller's single timeout budget.
- `services/resumable_upload.py`
  - Persists resumable session identity before media transfer and resumes the same session.
  - Isolates the unavoidable pinned-client status-probe hook and closes media
    through the public stream API. Real-client compatibility tests guard the
    pinned `google-api-python-client` contract (2.202.0 since 2026-11-27).
- `services/upload_workflow.py`
  - Verifies remote processing and idempotent required-playlist membership.
- `services/playlist_service.py`
  - Playlist membership lookup/insertion, creation, fresh scans, and sorting
    through the YouTube API.
- `services/playlist_sort_planner.py`
  - Pure minimum-move planning and structured sort analysis/results.
- `upload_manager.py`
  - Facade for durable upload submission, queue settings, quota detection,
    client refresh, playlist operations, and recovery actions.
  - Delegates active lifecycle work to `UploadExecutor`.

### State and Persistence

- `state_manager.py`
  - In-memory state coordinator plus persistence adapter.
  - Owns legacy JSON retry helpers, cooldown metadata, playlist-sort diagnostics,
    and preference defaults. Durable retry scheduling is in `UploadExecutor`.
  - Closes its SQLite job store when construction fails after the store opens;
    normal `close()` is idempotent.
- `storage/json_store.py`
  - Atomic JSON write and validated load behavior.
- `storage/*_store.py`
  - JSON stores provide per-file schema validation and save/load wrappers.
- `storage/upload_job_store.py`
  - SQLite integrity checks, transactional job/evidence updates, and leases.
  - One private immediate-transaction boundary owns locking, commit, rollback,
    and primary-error preservation for every multi-statement operation.
  - Owns local connection cleanup until initialization publishes the connection
    on the store instance.

### File Safety and Utilities

- `file_handler.py`
  - Hashing, copy verification, safe move semantics, file operation retries.
- `utils/*`
  - Shared small helpers (`logging`, `youtube_api`, `config_utils`, `upload_utils`).
- `network/connectivity.py`
  - Internet connectivity wait loop used by auth flow.
- `utils/runtime_log.py`
  - Thread-safe daily rotation and retention for GUI runtime diagnostics.
- `discord_webhook_notifier.py`
  - Optional background HTTP delivery of enabled notification events, reached
    through `NotificationManager`.

## Internal Contracts

### Queue Force Check Contract

**Force Check Now** is a deliberate user override, not a read-only status refresh.
When the queue is sleeping, it wakes the worker and allows one queue pass to bypass
the app's conservative local quota cooldown. The dispatcher propagates
`ignore_cooldown` into upload settings, so any enabled entry may initiate a real
YouTube upload attempt. The override exists because YouTube's actual quota or
transient limit window can recover before the locally estimated cooldown ends.

Force Check is ignored while a queue pass is already active. If YouTube still
rejects the attempt, normal quota recording and cooldown behavior apply again.

### BatchUploader Callback Contract

`BatchUploader.upload_folder(...)` accepts a partial callback dictionary, but
every supplied key must be listed below and every value must be callable.
Validation occurs before refresh, file scanning, or upload side effects.

- `refresh_client()`
- `on_no_files()`
- `on_no_ready_files()`
- `on_batch_found(total_files)`
- `on_batch_cancelled()`
- `on_batch_stopped(success_count, total_files)`
- `on_file_start(filepath, index, total_files)`
- `on_progress(current_index, total_files, percent)`
- `on_upload_phase(filepath, index, total_files, phase, message, job)`
- `on_file_result(success, message, filepath, video_id, outcome)`
- `on_file_error(filepath, error)`

`outcome` is an `UploadOutcomeValue` string exposed by the `UploadOutcome`
constants. Each emitted result callback is invoked once;
their exceptions are integration failures and propagate to the queue-pass error
boundary rather than entering `on_file_error`.

`UploadQueueDispatcher` adapts its entry-aware callbacks into this exact batch
map instead of forwarding unrelated GUI keys. It owns the single queue-facing
`on_quota_exceeded(entry)` notification after reading the batch result.
`sleep_after_run(...)` has a separate one-key callback contract:
`set_next_check(message)`.

### UploadManager/StateManager Contract

`BatchUploader` does not read retry state from `StateManager`. Legacy
`upload_state.json` records are read only by the one-time startup migration,
which imports unfinished records as `review_required` jobs.

`UploadManager` uses quota and statistics queries, including:

- `record_quota_hit(reason=None)`
- `get_last_quota_hit()`
- `get_upload_count()`

Active upload persistence goes through the executor and lease coordinator into
the durable `StateManager` facade: job creation/lookup/transitions, recoverable
and review-job queries, events, fingerprints, lease acquisition/renewal/release,
and `mark_upload_workflow_complete(...)`. The JSON-era per-file retry and
history helpers were removed.
See [StateManager](state_manager.py) and
[UploadJobStore](storage/upload_job_store.py) for the exact interfaces.

### Retry Paths

There is one retry mechanism: the durable upload journal. Durable jobs use the
`attempt_count` and `next_action_at` fields on `upload_jobs`. `UploadExecutor._schedule_upload_retry` transitions to
`retry_wait`. For ordinary failures it increments the attempt count and applies
the 60-second/120-second backoff. For a quota stop it leaves the attempt count
unchanged and sets `next_action_at` to the local cooldown end
(`StateManager.get_quota_cooldown_end`: 24 hours plus buffer after the
cooldown start, which for an upload-limit hit is the first upload YouTube
accepted in the previous 24 hours; or 30 minutes after a failed retry at or
after that time). `UploadRecoveryRunner` waits for
`next_action_at`; processing checks persist the same field between remote status
requests, and `remote_check_failures` limits unknown status responses.
`UploadExecutor.submit_and_wait` (queue and manual uploads) repeats the same job
while processing is pending, waiting for `next_action_at` outside the executor
lock, so each file finishes processing, playlist, and archive before the next
starts.
That wait ends `PROCESSING_WAIT_LIMIT_SECONDS` (two hours) after YouTube accepted
the video: the result is marked `processing_overdue`, and the job stays in
`processing` for later passes. Playlist
membership retries use the same durable job fields.

Failures that say nothing about the file do not use up attempts.
`utils.youtube_api.is_service_unavailable_error` recognizes connection, sign-in,
and 5xx errors; local copy failures keep the job in `staging`. When the next file
would fail the same way, the result carries `stop_scope`: `folder` ends that
entry's batch, and `queue` ends the whole pass. The authoritative retry
state is the SQLite journal, not `upload_state.json`.

`UploadManager.upload_video(...)` returns a tuple-compatible `UploadResult`
with `success`, `message`, `video_id`, and typed `outcome` metadata.

### Upload Outcome Classification Contract

- `BatchUploader` treats an upload as "skip" when `UploadResult.outcome` is
  `duplicate` or `retry_scheduled`.
- Message-text classification in `utils.upload_utils.is_skip_message(...)`
  remains as a compatibility fallback for legacy tuple results and callbacks.
- Quota stop behavior normally uses `UploadOutcome.QUOTA_STOP`, which ends the
  current batch. `QuotaExceededError` remains a compatibility fallback.
- These internal contracts should be updated together if changed.

## State Files and Ownership

- `upload_history.json`
  - Owner: `UploadHistoryStore` + `StateManager`.
  - Purpose: legacy-compatible MD5 upload-history mirror.
- `upload_state.json`
  - Owner: `UploadStateStore` + `StateManager` migration path.
  - Purpose: legacy-compatible per-file retry metadata input. Current
    production code does not write this file. Authoritative active upload
    phases, retry scheduling, and archival recovery state are in
    `upload_jobs.sqlite3`.
- `upload_jobs.sqlite3`
  - Owner: `UploadJobStore` + `StateManager` + `UploadExecutor`.
  - Purpose: authoritative job phases, evidence, events, dedupe fingerprints,
    resumable sessions, and recovery state.
- `quota_state.json`
  - Owner: `QuotaStateStore` + `StateManager`.
  - Purpose: local cooldown evidence (`quota_cooldown_started_at`,
    `last_quota_hit`, `last_upload_limit_hit`) and the observed upload window
    (`upload_window_started_at`).
- `playlist_sort_state.json`
  - Owner: `PlaylistSortStore` + `StateManager`/`PlaylistService`.
  - Purpose: non-authoritative diagnostics for interrupted playlist sorts.
  - Contract: the initial marker must persist before any remote update. Every
    later checkpoint/interruption marker is best effort and cannot replace the
    primary sort result or its positively confirmed update count.
- `user_preferences.json`
  - Owner: `PreferencesStore` + `StateManager`/`gui.py` (via
    `ui/preferences_panel.py` and `ui/queue_panel.py`).
  - Purpose: persisted UI/automation/notification settings, remembered
    folder/playlist pairs, and upload queue configuration. Queue entries also
    carry runtime presentation fields (`last_status`, `last_checked_at`).
- `state-backups/`
  - Owner: `StateManager` during one-time legacy migration.
  - Purpose: copies legacy upload history/state before compatible data is imported.
- `app_runtime.log`
  - Owner: `RuntimeLogWriter` + GUI logging.
  - Purpose: thread-safe plaintext runtime diagnostics, rotated daily with 180
    daily backups retained.

Notes:

- JSON writes are atomic (temp file + replace/rename); the upload journal uses
  SQLite transactions with full synchronous writes and WAL mode.
- Malformed JSON files are backed up with `.corrupt.<timestamp>`.
- Upload history and retry JSON use `fail_closed=True`: malformed data is copied
  to `.corrupt.<timestamp>`, schema-invalid data to `.invalid.<timestamp>`, and
  either failure stops startup while retaining the original. Read failures also
  stop startup. This remains true after migration into SQLite.
- Preferences, quota, and sort diagnostics use non-strict JSON loading: malformed
  files are moved to `.corrupt.<timestamp>` where possible; invalid schemas or
  read failures are logged and return empty data/defaults.
- Default paths in `config.py` are relative to the process working directory.
  Launch from the repository root; the app does not automatically change there.
- SQLite review queries return only `review_required` and `failed` jobs. Active
  `processing`, `archive_pending`, and `cleanup_pending` jobs belong to automatic
  recovery, not the Recovery window's intervention list.

## Threading Model

- Tkinter UI runs on the main thread.
- Queue polling and uploads run on background threads.
- Worker and tray callbacks put UI work onto one Python `queue.Queue`. A bounded
  pump scheduled and drained only by the Tk main thread performs every queued
  Tk variable, widget, dialog, window, and log-window update. Workers never call
  Tk scheduling methods directly.
- Notification choices are mirrored into plain values by main-thread preference
  handlers. Workers read those mirrors rather than Tk variables, so changes take
  effect immediately without crossing the Tk boundary.
- `UploadQueueRuntime` owns the one published queue-worker reference. Stop keeps
  Start and queue editing disabled until the runtime processes matching
  completion on the main thread; stale completion events cannot clear a newer
  worker.
- Force Check atomically rejects an active pass; when accepted during queue
  sleep it wakes the worker and bypasses local cooldown for exactly the next
  pass. The GUI retains the visible status and explicit-user-action contract.
- The active queue worker serializes enabled folders, including the one-entry
  queue used for single-folder operation.
- Each `UploadExecutor` owns an execution lock shared by its manual, watched,
  retry, and recovery work. Production composes one executor; separate executor
  instances coordinate through leases in their shared SQLite database.
- `UploadRecoveryRunner` shares the executor's stop event and execution lock;
  it does not create a parallel serialization domain.
- Playlist sorting and membership insertion share per-playlist mutation locks
  within one `PlaylistService` instance. These locks do not coordinate separate
  app processes. Every sort rescans before planning and verifies after updates.
- `UploadLeaseCoordinator` gives each active executor job one lease session;
  SQLite execution/job leases and its heartbeat prevent a second application
  process from advancing durable upload work concurrently.

## Security Boundaries and Assumptions

- OAuth tokens are written through a same-directory temporary file. The empty
  file is permission-hardened where available before serialization, then
  flushed, synced, and atomically published as `token.pickle`. A failed save
  leaves the prior token intact.
- `token.pickle` is loaded via Python `pickle`; this assumes trusted local file integrity.
- Malformed pickle data is moved to a collision-resistant backup beside the
  configured token. File access errors leave the token in place.
- On Windows with `pywin32`, ACL hardening attempts owner-only access before
  publication; the attempt remains best effort for limited cross-platform use.
- Authentication and periodic refresh test candidate YouTube clients before
  publishing them. A failed periodic refresh retains the prior client and does
  not open an interactive OAuth flow. Periodic refresh renews expired
  credentials only when a refresh token is available; invalid or corrupt state
  fails closed while leaving the current client intact.
- Watch-folder scans validate that candidate paths resolve inside the selected
  folder. Manual file selection remains subject to the operating system dialog.
- Logs should not include OAuth credentials/tokens. Discord request errors
  redact the configured webhook URL and its ID/token path parts; other exception
  text is not universally redacted. Treat logs, resumable-session state, and
  backups as private before sharing.
- Queue dispatch and background recovery enforce the local cooldown. Manual
  actions can still call the API; Force Check overrides one queue pass.
- Cross-process upload leases coordinate instances using the same journal.
  Launching with another working directory creates a separate coordination and
  duplicate-history domain.

## Extension Guidance

1. Prefer adding business logic to `services/` or `upload_manager.py` instead of GUI orchestration code.
2. Keep persistence changes behind `storage/*_store.py` and `state_manager.py`.
3. Preserve callback keys and signatures unless all producers/consumers are updated together.
4. If adding new state fields, update:
   - corresponding store schema validator
   - user guide state-file section
   - this architecture document
5. If changing retry/cooldown behavior, update:
   - `upload_manager.py`
   - `state_manager.py`
   - user-facing docs (`docs/guide.md`)

## Refactor Safety Checklist

1. App launches without import/runtime startup errors.
2. Single file upload works end-to-end.
3. Folder watch batch uploads work end-to-end.
4. Quota cooldown gate blocks uploads and resumes after cooldown window.
5. Retry scheduling fields persist and are honored.
6. Preferences persist across restart (including automation and notification flags).
7. Playlist sorting uses the minimum move plan, stops on uncertainty, and
   verifies current remote order; interrupted diagnostics never drive resume.
8. Archival work remains `archive_pending` for automatic recovery when safe;
   uncertainty becomes `review_required` and is visible in the Recovery window.
