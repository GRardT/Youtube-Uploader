# Changelog

## 2.1.0

- Keep unattended uploads going through outages. A lost connection, an
  expired Google sign-in, a YouTube server error, a full or missing drive, or a
  failed local copy no longer sends waiting clips to manual review; they retry
  until the problem clears, with one "Uploads Waiting" notification for an outage
  or blocked folder. A video YouTube is still processing after two hours no
  longer blocks the queue: later passes keep checking it. Quota errors during
  processing checks wait for the cooldown. An unchanged duplicate is no longer
  copied again on every pass.
- Fix four queue problems. Refresh Playlists no longer saves one entry's playlist into another
  entry selected during the refresh. A failed playlist fetch no longer pauses
  queue entries until restart: each pass revalidates and reloads playlists.
  A quota error while adding a clip to its playlist now waits for the cooldown
  instead of sending the uploaded clip to review. Watched uploads recheck the
  cooldown after waiting for the execution lock.

- Count the upload-limit cooldown's 24 hours from the first upload of that
  day's burst instead of from the hit, and recheck every 30 minutes (was 60)
  after a failed retry. The journal showed the limit hit
  20–60 minutes into each burst, so the old start waited that long beyond a
  24-hour rolling window. If the early retry fails, the next one lands at about
  the old time.
- Recheck the upload quota every 60 minutes once the first 24-hour cooldown
  has passed. Before, a retry that still hit the quota started another
  full 24-hour wait. Quota stops also no longer count as upload attempts: three
  in a row sent a file to manual review.
- Run the app with the project's `.venv` when it is launched by double-click or
  **Start with Windows**. Double-clicking `main.pyw` ran the newest installed
  Python, so daily runs used older, untested dependency versions than `.venv`;
  `main.pyw` now relaunches itself with `.venv\Scripts\pythonw.exe`, and the
  startup shortcut targets that interpreter.
- Finish each queued upload's YouTube processing, playlist membership, and
  archive before starting the next file. Since 2026-11-24, uploads
  waiting on processing were counted as skipped and, after the daily upload
  limit, left unfinished until the next pass or a Force Check.
- Simplify watched-file intake so the ready-marker and settled-file checks each
  run once. Readiness review reasons are named constants because they are
  persisted in `upload_jobs.last_error` and matched on retry; their text,
  including the earlier `'Ready marker is missing'`, must not change without
  migrating saved jobs. Duplicate staging-cleanup failures are now logged.
- Call collaborator methods directly instead of probing with
  `getattr(obj, 'method', None)`, so a renamed method fails loudly. Test fakes
  gained the missing methods; one queue test that relied on a fake's missing
  `get_playlist_label_for_id` now covers the real title lookup instead.
- Remove the batch uploader's legacy `upload_state.json` retry filter and the
  unused JSON-era retry helpers.
- Split `gui.py` into `ui/` section mixins; no behavior change.
- Upgrade dependencies: google-api-python-client 2.202.0 (its `HttpRequest`
  resume internals are unchanged from 2.108.0), google-auth-oauthlib 1.5.0,
  google-auth-httplib2 0.4.4, requests 2.34.2, Pillow 13.0.0, pywin32 312, and
  win11toast 0.36.3. Python 3.11+ is now required (Pillow 13); CI tests 3.11,
  3.12, and 3.13.

- Correct setup/interpreter, cooldown, recovery, state validation, and notification
  guidance after a documentation review. The follow-up aligns CI with the Pillow
  Python minimum, redacts Discord webhook credentials, yields between remote
  processing checks, and distinguishes duplicate playlist titles by ID.

- Reconcile stale queue submissions with completed recovery jobs, preventing
  false missing-source reviews and repeated success counts after archival.
- Preserve normal uploads for new content at reused filenames and add coverage
  for recovery/queue overlap through shared and separate database connections.
- Add a guarded **Retry Local Staging** recovery action for jobs that never reached
  an upload-ready state, preserving the normal cooldown and duplicate safeguards.
- Stop replaying persisted review jobs as fresh queue failure notifications, and
  report the specific copy operation and byte count when staging raises an error.
- Begin upload lifecycle hardening with explicit safety invariants and a durable implementation checklist.
- Add a transactional SQLite upload journal with fail-closed integrity checks and legacy-state migration.
- Require watched files to have either a current `.ready` marker or a settled
  modified timestamp before uploading verified staging snapshots.
- Persist resumable session URIs before media transfer and quarantine ambiguous remote outcomes.
- Require successful YouTube processing and selected-playlist membership before archival.
- Add deterministic non-overwriting archival, restart recovery, and an operator Recovery window.
- Surface playlist insertion failures as upload warnings instead of silent success.
- Persist `uploaded_move_failed` when a video uploads but the local file cannot be moved.
- Route the manual upload error dialog through the Tkinter UI thread helper.
- Add tuple-compatible typed upload results so batch statistics no longer depend on user-facing message text.
- Add Windows CI for supported Python versions.
- Document project-local test setup, temp-directory fallback, Discord webhook sensitivity, dependency audits, and diagnostics.
- Rework playlist sorting to rescan every attempt, compute a minimum-move plan, pace writes, stop safely on uncertainty, and verify final remote order.
- Rotate the plaintext runtime log daily with 180-day retention and remove the
  unused `auto_close_when_empty` preference scaffold.

## 2.0.1 - Baseline

- Baseline version before review-driven reliability work.
