# User guide

Full reference for setup, daily use, recovery and state files. For an overview, see the [README](../README.md).

---

## Features

### Core Functionality
- **Automatic upload monitoring** - Watches a folder and uploads new videos automatically
- **Single file upload** - Upload individual videos without folder monitoring
- **Duplicate detection** - SHA-256 fingerprints prevent re-uploading the same content (with MD5 legacy compatibility)
- **Safe file handling** - Hash-verified staging plus atomic, verified archival protects source data
- **Crash recovery** - Recoverable jobs resume safely on start; ambiguous jobs require an explicit Recovery action
- **Quota management** - 24-hour cooldown for watch-mode batches, then 30-minute rechecks until uploads go through
- **Playlist support** - Automatically add uploaded videos to selected playlist
- **Playlist workflow helpers** - Refresh playlists, match/select by folder name, remember folder playlist pairs, and create playlists from folder names
- **Sequential upload queue** - Configure multiple watch folders, each with its own playlist/privacy/category settings
- **System tray** - Minimize to tray and run in background
- **User preferences** - Remembers last-used settings across sessions

### Advanced Features
- **Retry mechanism** - Retryable failures resume with exponential backoff (3 total attempts: initial + 2 retries); outages and drive problems never use up attempts
- **Snapshot verification** - Rechecks staged content before and after transfer
- **Client refresh + connection validation** - Checks clients at authentication/refresh; folder batches request refresh when the client is aging
- **Resumable uploads** - Uploads use 10MB resumable chunks with progress tracking
- **File size validation** - Pre-upload check against YouTube's 256GB limit
- **Duplicate filename handling** - Archive collisions use a deterministic job-ID suffix
- **Playlist sorting** - Freshly scan, minimally reorder, and verify playlist titles alphabetically
- **Complete playlist pagination** - Fetches all playlists regardless of count
- **Playlist checks** - Queue entries require a playlist in the current cache; duplicate titles show ID-qualified choices; required membership is checked after upload before archival
- **Category selection** - Choose video category from dropdown (Gaming, Education, etc.)

### Automation Features
- **Autonomous mode** - Enables auto-start watching and minimized startup; authentication and recovery may still require attention
- **Auto-start watching** - Automatically begin monitoring on app launch
- **Start minimized** - Launch directly to system tray for silent operation
- **Start with Windows** - Add to the current user's Startup folder for launch at sign-in
- **Comprehensive tooltips** - Every control has helpful explanations
- **Custom icon support** - Use your own icon for window and tray

### Toast Notifications
- **Upload succeeded** - Notification when video uploads successfully
- **Upload failed** - Alert when upload fails (enabled by default)
- **Quota exceeded** - Alert when API quota exceeded (enabled by default)
- **Batch complete** - Notification when a batch finishes with at least one successful upload; partial failures are included in the summary
- **Folder empty** - Notification when watch folder is empty (enabled by default)

### Security & Reliability
- **Token file protection** - On Windows with `pywin32`, attempts owner-only OAuth token ACLs; failures are logged
- **Watch-folder path validation** - Folder scans reject paths that resolve outside the selected watch folder
- **Durable state** - JSON compatibility files use temp-file-then-rename; upload jobs use SQLite transactions
- **JSON schema validation** - Protects against corrupted state files
- **Private diagnostics** - Review logs and state before sharing; error messages can contain sensitive URLs

---

## Setup and Installation

Clone or download this repository, then open PowerShell in the directory that
contains `main.pyw`. Run the commands below from that directory.

### Prerequisites
- **Python 3.11+** is required by [Pillow 13.0.0](https://pypi.org/project/pillow/13.0.0/); Python 3.11 is the verified setup
- **Windows 10/11** with Python's Tkinter support (included in the standard python.org installer); the pinned installation includes Windows-only packages. Individual modules degrade on other platforms, but there is no verified Linux/macOS installation guide
- **Google Cloud account** (for YouTube API access)
- **YouTube channel** associated with the account you authorize
- **Writable repository and video folders**; staging needs room for another full copy of each active video plus a 256 MiB reserve on that volume

### Step 1: Get Google API Credentials

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select existing
3. Enable **YouTube Data API v3**:
   - Navigate to **APIs & Services > Library**
   - Search for "YouTube Data API v3"
   - Click **Enable**
4. Configure the OAuth consent screen in **Google Auth Platform** (branding,
   audience, and data access). The app requests `youtube.upload` and `youtube`
   scopes. For an external app in Testing, add the account you will use as a
   test user. See Google's [desktop OAuth setup](https://developers.google.com/youtube/v3/guides/auth/installed-apps).
5. Create OAuth credentials:
   - Open **Google Auth Platform > Clients** (or **APIs & Services > Credentials**)
   - Click **Create Credentials > OAuth client ID**
   - Select **Desktop app** as application type
   - Click **Create**
6. Download the JSON file
7. Rename to `client_secrets.json`
8. Place in the project root directory

External OAuth apps in Testing receive refresh tokens that expire after seven
days for these scopes. See Google's [refresh-token expiration guidance](https://developers.google.com/identity/protocols/oauth2#expiration)
if authorization repeatedly stops working during unattended use.

### Step 2: Install Python Dependencies

```powershell
# From the repository root
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

These commands use the virtual environment directly, so activation is optional.
Use the same interpreter for tests and launch. If installation fails, check the
Python version and the pip error before changing pins; Python 3.10 and older
cannot install Pillow 13.0.0. The [pywin32 installation guide](https://github.com/mhammond/pywin32/blob/main/README.md)
says not to run its post-install script inside a virtual environment.

### Step 3: First Run

Run from the repository root so relative credential, state, log, and icon paths
resolve together. Launching from a different working directory can create a
separate state database and lose access to existing duplicate/recovery evidence.

**Alternative methods**:
```powershell
# Run with console window (useful for debugging)
.\.venv\Scripts\python.exe main.pyw

# Run without console window (normal use)
.\.venv\Scripts\pythonw.exe main.pyw
```

Double-clicking `main.pyw` uses Windows' `.pyw` file association, which usually
selects the newest installed Python rather than `.venv`. When a `.venv` exists
next to `main.pyw`, the app detects this and relaunches itself with
`.venv\Scripts\pythonw.exe`, so double-click launch uses the pinned
dependencies. Without a `.venv`, the associated interpreter must have them.

**First-time authorization**:
1. A browser window will open
2. Log in with your Google account
3. Grant permissions to the app
4. Browser will show "The authentication flow has completed"
5. Return to the app (it will continue automatically)

This creates `token.pickle` for future sessions while the saved credentials remain
usable. Expired or revoked refresh tokens can require browser authorization again.
Existing recoverable upload jobs can resume as soon as the GUI starts, even when
auto-start watching is off. **Stop** is enabled while watching; otherwise **Exit**
requests the executor's normal stop/join cleanup.

---

## How to Use

### Basic Workflow

1. **Start the application**:
   ```powershell
   .\.venv\Scripts\python.exe main.pyw
   ```

2. **Configure settings** (saved automatically for next session):
   - Click **Browse** to select watch folder
   - Choose **Privacy** setting (private/unlisted/public)
   - Choose **Playlist** (or "No Playlist")
   - Choose **Video Category** (Gaming, Education, etc.)

3. **Configure automation** (optional):
   - Enable **Autonomous Mode** for fully automatic operation
   - Enable **Auto-start watching on launch** to skip manual start
   - Enable **Start minimized to tray** to launch silently
   - Enable **Start with Windows** to launch on boot
   - Enable **Notify when folder is empty** for completion alerts

4. **Start watching**:
   - Click **Start Watching** (or enable auto-start in Automation Settings)
   - App monitors the selected folder or upload queue continuously
   - Minimizes to system tray when window is closed

5. **Add videos**:
   - Copy video files (`.mp4`, `.mov`, `.avi`) to watch folder
   - App detects and uploads automatically
   - Successful uploads move to `Uploaded/` subfolder

6. **Monitor progress**:
   - Progress bar shows upload status
   - Log window shows detailed activity
   - Status bar shows current state
   - Windows notification when folder is empty (if enabled)

### Controls

- **Start Watching**: Begin monitoring watch folder
- **Stop**: Request a safe pause of queue monitoring and active upload/processing
  work. Start and queue editing remain disabled until the worker confirms it has
  stopped, preventing an apparent restart while old work is still exiting.
- **Force Check Now**: Immediately check every enabled queue entry, deliberately
  bypassing the app's local quota cooldown. This may start a real upload attempt;
  use it when you have reason to believe YouTube's quota or transient limit has
  reset before the conservative local cooldown ends.
- **Upload File...**: Upload a single video without folder monitoring
- **Sort Playlist**: Sort selected playlist alphabetically by video title

### Upload Queue

The Upload Queue is optional. If you only use one folder, the app treats the
current folder/settings as a one-entry queue and the normal workflow still
applies.

To queue multiple folders:

1. Select a watch folder.
2. Choose the playlist, privacy, and category for that folder.
3. Click **Add Entry**.
4. Repeat for each folder/playlist pair.
5. Click **Start Watching**.

Queue behavior:
- Entries run sequentially; the app never starts parallel uploads.
- Each entry processes an alphabetical snapshot of ready files before the next
  enabled entry. New arrivals and deferred retries wait for a later pass.
- Empty folders stay in the queue and are checked again on later cycles.
- Disabled entries are preserved but skipped.
- A playlist missing from the current cache pauses only that entry. Deletion
  after the cache was fetched may be detected during post-upload membership
  work instead; archival then waits for verified membership.
- Quota/upload-limit cooldown pauses the whole queue until the reset time.
- Select a queue row to load it into the existing controls. Folder, playlist,
  privacy, and category handlers save changes to that selected row immediately;
  **Save Selected** explicitly saves it again and clears a persisted pause reason.
- **Delete Entry** and **Clear Queue** remove queue configuration only. They do not delete source videos, uploaded videos, staging files, fingerprints, upload jobs, or recovery evidence.

Manual **Upload File...** remains a one-off action using the currently visible
privacy, playlist, and category settings.
Settings changes apply to newly created jobs. An existing durable job retains
the privacy, playlist, and category saved when it was first submitted.

### System Tray

Right-click the tray icon:
- **Show**: Restore window from tray
- **Exit**: Close application

---

## Automation Settings

The Automation Settings panel enables "set and forget" operation:

### Autonomous Mode
When enabled, this "master switch" automatically enables:
- Auto-start watching on launch
- Start minimized to tray

Authentication failures and jobs needing review still require operator action.

### Auto-start Watching on Launch
App automatically begins monitoring the watch folder when it starts.

**Perfect for**: Skipping the manual "Start Watching" button click every time.

### Start Minimized to Tray
App minimizes the main window to the system tray after initialization. OAuth and
startup errors may still need a visible prompt before this preference can apply.

### Start with Windows
Creates a shortcut in the current user's Windows Startup folder and attempts to
register it with `StartupApproved`. It runs at user sign-in, subject to Windows
startup settings, using the project's `.venv` when one exists.

**Perfect for**: Starting the configured workflow when you sign in.

**Note**: Requires `pywin32` and `winshell`. Check Task Manager's Startup tab and
the application log after enabling; registry registration failures are warnings.

**How it works**:
- Creates a shortcut in your Windows Startup folder that runs `main.pyw` with
  `.venv\Scripts\pythonw.exe` (or opens `main.pyw` directly if there is no
  `.venv`). Turn the setting off and on once to rewrite an older shortcut.
- Registers the shortcut in Windows registry (`StartupApproved\StartupFolder`)
- Sets the shortcut working directory to the repository root
- Removes Zone.Identifier security flag to prevent Windows from blocking it

### Notify When Folder is Empty
Shows a Windows toast notification when a queue scan finds no supported video
files directly in that folder. This is not a summary of all historical jobs.

**Perfect for**: Knowing when you can add more videos without checking the app.

**Note**: Requires `win11toast` package.

### Setting Up Full Automation

For automatic startup and monitoring:

1. Configure your watch folder, privacy, playlist, and category
2. Enable **Autonomous Mode** (this enables auto-start + minimized startup)
3. Enable **Start with Windows**
4. Enable **Notify when folder is empty** (optional but helpful)
5. Verify the shortcut and `.pyw` association before the next Windows sign-in

From now on:
- User signs in → App starts in tray after authentication and GUI initialization
- App watches folder → Videos upload automatically
- You get notified when folder is empty
- Check logs and **Recovery...** when authentication or safety checks need attention

### Discord Notifications

Paste a channel webhook into **Discord webhook URL** in Automation Settings and
press Enter or leave the field to save it. Leave it blank to disable delivery.
The existing notification checkboxes control which events are mirrored; upload
success and batch completion are off by default. Delivery runs in background
threads and failures are logged without retrying the upload. The URL is stored
in `user_preferences.json`; treat that file and related error logs as private.

---

## Customization

### Custom Icon

You can replace the default icon with your own:

1. **Prepare your icon**:
   - Format: PNG with transparency
   - Size: 256x256 pixels (recommended)
   - Name it: `icon.png`

2. **Install the icon**:
   ```powershell
   # Place your icon in the assets folder
   Copy-Item -LiteralPath "C:\Icons\icon.png" -Destination .\assets\icon.png
   ```

3. **Restart the app** - Your icon will appear in:
   - Window title bar and taskbar
   - System tray notification area

**No icon file?** The window keeps its platform default; the tray uses a red square.
Executable packaging is not implemented in this repository.

---

## Configuration Options

Use GUI controls for preferences; constants such as polling, readiness, retry,
size, and path settings live in `config.py` and take effect after restart. There
is no application environment-variable or `.env` configuration interface.
Watch scans are non-recursive, wait 30 seconds between passes outside cooldown, and accept
`.mp4`, `.mov`, and `.avi` (case-insensitive). New upload titles use the filename
without its extension; descriptions and tags are empty. New installations
default to **private**, **No Playlist**, and **People & Blogs**.

### Privacy Settings
- **Private**: Only you can see the video
- **Unlisted**: Anyone with the link can see it
- **Public**: Anyone can find and watch it

### Video Categories
Choose from popular YouTube categories:
- Film & Animation
- Music
- Gaming
- Education
- Science & Technology
- Entertainment
- And more...

### Playlists
- Paginated playlist loading removes the 50-item page limit
- All pages are fetched. Duplicate remote titles appear as separate choices with
  their playlist IDs, and saved queue entries retain their selected ID. A legacy
  title-only preference that becomes ambiguous resets to **No Playlist** and can
  be selected again in the dropdown.
- Videos are automatically added after upload
- "No Playlist" = don't add to any playlist
- **Playlist Sorting**: Sort playlist videos alphabetically by title
  - Useful for date-based filenames (e.g., "2025-01-15_clip.mp4")
  - Computes the minimum required position updates locally
  - Uses zero update calls when the playlist is already sorted
  - Stops safely on quota/rate/API uncertainty and rescans on every later attempt
  - Verifies the final order with a fresh remote read

---

## File Size & Upload Performance

### File Size Limits
- **App size guard**: `256 * 1024**3` bytes (256 GiB), checked before staging and against the verified snapshot
- **Pre-upload validation**: App checks file size before attempting upload
- **Error handling**: Clear error message if file exceeds limit

YouTube also applies account eligibility and duration limits; the app does not
preflight duration. See [YouTube's current upload limits](https://support.google.com/youtube/answer/71673).

### Upload Performance
- **Resumable transport**: Every upload uses 10MB resumable chunks
- **Progress tracking**: Real-time progress updates during transfer
- **Resumable uploads**: Network interruptions can be recovered
- **Verified staging**: Uploads read from a separately hash-verified snapshot

### Watched-File Readiness

By default, watch mode accepts a video whose modified timestamp is at least five
minutes old; it does not observe the producer closing the file or measure five
minutes across scans. Staging separately checks size and modification time for
changes during the copy. This supports existing
recording workflows without renaming files or creating sidecars.

For automation that needs immediate handoff, `video.mp4.ready` is also supported.
Create the marker only after the producer has closed and finished writing the
video. The marker must not be older than the video.

PowerShell example:

```powershell
New-Item -ItemType File -Path "C:\Videos\video.mp4.ready"
```

Selecting **Upload File...** is itself an explicit ready declaration and does not
require a settle wait or sidecar marker.

### Duplicate File Handling
- **Original uploads**: Files moved to `Uploaded/` folder after success
- **Archive collisions**: A deterministic job-ID suffix avoids overwriting an existing file
  - Example: `video.mp4` → `video__<job-id>.mp4`
- **No data loss**: Source and staging copies are preserved when the archive cannot be verified

---

## Data Integrity Guarantees

For phase transitions, staging and archive paths, and journal tables, see
[Upload Lifecycle and Storage Layout](../ARCHITECTURE.md#upload-lifecycle-and-storage-layout).

### File Safety
1. **Safe intake**: Watched files require either stable file age or a current `.ready` marker
2. **Immutable snapshot**: A SHA-256-verified staging copy is created before upload
3. **Remote verification**: YouTube must report both processed and succeeded
4. **Playlist gate**: A selected playlist must contain the returned video ID
5. **Verified archive**: `Uploaded/` is published without overwriting unrelated data
6. **Atomic archive**: The verified source is atomically renamed through a durable claim path into `Uploaded/`; normal archival never uses copy-then-delete
7. **Unknown outcome**: Source and staging data remain available for explicit recovery

### State Persistence
- **Transactional journal**: Upload phases and evidence are stored in SQLite with full synchronous writes and WAL recovery
- **Crash recovery**: Existing resumable sessions and post-upload phases resume without creating a new upload
- **Cross-process serialization**: A durable global lease allows only one upload job
  to advance across all app instances; a per-job lease prevents two processes from
  advancing the same job
- **Fail closed**: Corrupt or schema-invalid upload safety state stops startup instead of being treated as empty
- **Validation**: Schema validation before loading state
- **Backups**: Malformed JSON files are backed up with `.corrupt.<ts>`; schema-invalid safety files use `.invalid.<ts>`
- **Legacy migration**: Existing upload history/state is backed up before import
- **Retry tracking**: Durable jobs store `attempt_count` and `next_action_at` in SQLite; legacy JSON retry fields are compatibility data only

### Recovery

The **Recovery...** window lists `review_required` and `failed` jobs. Choose a
job and attach a confirmed video ID, retry workflow-only work, confirm that a
brand-new upload is safe, or abandon the job while preserving remaining files.
Use **Reconcile Video ID...** only for the exact source. **Retry Workflow** needs
an existing video ID; **Confirm New Upload...** requires checking YouTube Studio
for a matching upload and a valid saved snapshot. **Abandon** preserves remaining
files, but does not disable the queue or prevent a still-present source from being
discovered as a new job on a later pass; move it outside the watched folder if
you want to stop automatic intake.

Resumed work can proceed through normal archival and staging cleanup. Active
`processing`, `archive_pending`, and `cleanup_pending` jobs resume automatically
and are reported in logs, rather than listed in this intervention window.
Each processing check makes one YouTube status request, stores the next check
time, and releases the shared executor between checks. The delay grows from 15
seconds to five minutes. A queue stays on each file until it is processed, added
to its playlist, and archived before uploading the next one, so reaching the
daily upload limit normally never leaves earlier uploads unfinished. If YouTube
is still processing a video two hours after accepting it, the queue moves on to
the next file. The stuck clip stays in the watch folder and is checked again on
later passes until it finishes; it is never uploaded twice. If it stays stuck for
days, look at the video in YouTube Studio.

**Retry Local Staging** retries preparation after a local disk/read/copy failure.
It is available only when the job journal and saved fields prove the job never
reached a verified upload-ready state. The original must still exist. A successful
retry continues through normal upload processing, respecting the existing
quota/upload-limit cooldown; this is not just a disk check. Jobs with prior upload
evidence must use remote reconciliation or the explicit new-upload confirmation.

Queue scans label intervention-required jobs **Recovery review** in the queue
table. A new review transition also produces one **Upload Needs Review**
notification when failure notifications are enabled; repeated scans and
application restarts do not resend the same persisted review as a fresh upload
failure. Existing reviews remain visible in **Recovery...** and are summarized
in the startup log.

If recovery finishes and archives a file already listed in a queue pass, that
queued item is reported as skipped using its completed job. It does not create a
new missing-source failure or another success notification. A new recording at
the same path still goes through normal staging and content verification.

### Opt-In Live Safety Smoke Test

The live harness copies the supplied video into isolated temporary state, uploads
that copy as unlisted, waits for processing, optionally verifies playlist
membership, and exercises archival. It consumes upload quota and leaves the
remote video in the account, so explicit confirmation is mandatory:

```powershell
.\.venv\Scripts\python.exe scripts\live_upload_smoke.py --file "C:\Videos\disposable.mp4" --confirm-create-unlisted-video
```

Add `--playlist-id PL...` to exercise required-playlist completion. Failed runs
preserve their isolated work directory for diagnosis; the original input is never
modified.

The harness uses the repository's real `client_secrets.json` and `token.pickle`;
authentication may update that token. Its upload journal and cooldown state are
isolated from the normal app, so the app's saved cooldown is not applied. Run it
only when a real test upload is intended. Use `--keep-workdir` to retain successful
local evidence too. Validate arguments safely with `--help`.

### Duplicate Prevention
- **Stable fingerprints**: The staging snapshot is fingerprinted with SHA-256 and MD5 before upload
- **History check**: SHA-256 proves an exact duplicate; an MD5-only legacy match requires review instead of silently skipping
- **Skip duplicates**: Already-uploaded files skipped automatically
- **Source retention**: A fingerprint duplicate stays in the source folder; it is not archived as a new success

---

## Quota Management

### YouTube Quota and Upload Limits
- **Remote limits**: Project API quotas and channel upload limits are distinct; the app does not determine a remaining upload allowance
- **Detection**: Automatic via API error codes
- **Cooldown**: 24 hours + 5-minute buffer from the first upload of the day's burst, then rechecks every 30 minutes
- **Enforcement scope**: Queue dispatch and background recovery honor the local cooldown

For a channel upload-limit hit, the 24 hours count from the first upload
YouTube accepted in the 24 hours before the hit (the start of that day's burst),
because the channel's upload count appears to roll off 24 hours after each
upload. Other quota errors count from the hit itself. The exact reset varies,
so the app does not wait for a fixed reset time such as midnight Pacific Time. Consult [Google's quota documentation](https://developers.google.com/youtube/v3/determine_quota_cost)
and your project's Quotas page rather than assuming a fixed video allowance.

### Cooldown Behavior
When quota is exceeded:
1. App records exact timestamp
2. Stops watch-mode batch upload attempts
3. Displays next check time
4. Waits until 24 hours 5 minutes after the burst's first upload
5. Automatically resumes watch-mode processing
6. If YouTube rejects that retry for quota again (and no upload has completed
   since the previous hit), waits only 30 minutes before the next recheck, so a
   failed retry never restarts a full day's wait. A quota hit after a
   successful upload, or more than about a day after the previous hit, starts
   a new cooldown.

Quota stops do not count toward the retry attempts below, so a file waiting for
quota never ends up needing manual review just because the quota stayed out.

Manual actions can still call the API while cooldown is active. A daily/shared
quota failure during playlist sorting records the normal upload cooldown because
processing verification and playlist insertion use that shared quota bucket;
short-window rate-limit responses stop only the sort.

**Force Check Now** is also an explicit cooldown override. The local cooldown is
deliberately ignored for that queue pass and enabled entries may attempt real
uploads. This supports quota windows that reset earlier than the app's conservative
24-hour-plus-buffer estimate, as well as retrying after a transient limit. If
YouTube still rejects the upload during the cooldown, the cooldown keeps its
original end time.

### Retry Logic
For failed durable uploads (non-quota errors):
- **Automatic retry**: 3 total attempts (initial + 2 retries)
- **Exponential backoff**: 1 min, then 2 min
- **Smart tracking**: `attempt_count` and `next_action_at` stored in `upload_jobs.sqlite3`
- **Outages do not count**: A lost connection, an expired Google sign-in, or a
  YouTube server error (5xx) keeps the file waiting without using an attempt.
  The queue pass stops at the first one and tries again after about a minute
- **Drive problems do not count**: If the watch folder is unavailable or its drive
  is full, the queue skips that folder until it recovers. A file that cannot be
  copied is retried with growing delays (up to 1 hour) while other files continue
- **One notification per problem**: "Uploads Waiting" appears once per outage or
  blocked folder when failure notifications are enabled
- **Manual intervention**: Required for jobs whose remote or local outcome cannot be proven safely

The legacy `upload_state.json` retry fields are read only during the one-time
startup migration; they do not schedule, defer, or skip uploads.

---

## Troubleshooting

### "client_secrets.json not found"
- Download OAuth credentials from Google Cloud Console
- Rename to exactly `client_secrets.json`
- Place in same directory as `main.pyw`

### "Authentication failed"
- Check internet connection
- Check VPN if using one
- Delete `token.pickle` and re-authenticate
- Verify `client_secrets.json` is valid

### "Quota exceeded" too soon
- Distinguish the app's rolling cooldown from Google's daily quota reset and channel upload limits
- Check `last_quota_hit` and `last_upload_limit_hit` in `quota_state.json`
- The normal queue resumes 24 hours **plus five minutes** after `quota_cooldown_started_at` (or `last_quota_hit` when that is missing), then rechecks every 30 minutes
- `upload_window_started_at` marks the first completion after an upload-limit
  hit and drives the **Since uploads resumed** count

### "Playlist no longer exists" error
- Selected playlist was deleted from YouTube
- Refresh playlists, then choose a valid destination or "No Playlist" for new jobs
- Existing jobs retain their saved playlist ID; changing the dropdown does not
  repair their workflow. Inspect them in **Recovery...** before considering a new upload

### Upload fails repeatedly
- Check log window for specific error
- Failed uploads are attempted up to 3 total times (initial + 2 retries).
  Connection, Google sign-in, YouTube server, and drive problems do not count
  and are retried until they clear
- Manual intervention is needed after those attempts are exhausted
- Check file permissions and disk space

### File locked errors
- Wait for the producer, antivirus, or another application to release the file,
  then use **Recovery...** if the job is awaiting intervention.
- Check for:
  - Antivirus software locking files
  - Other programs accessing the file
  - Slow disk I/O or failing drive

### System tray icon doesn't appear
- Check if `pystray` is installed: `.\.venv\Scripts\python.exe -m pip show pystray`
- Check if Pillow is installed: `.\.venv\Scripts\python.exe -m pip show pillow`
- Run `.\.venv\Scripts\python.exe main.pyw` (not `pythonw.exe`) to see errors

### Automation features not working
- **Start with Windows**: Requires `pywin32` and `winshell` packages
  - Install with: `.\.venv\Scripts\python.exe -m pip install pywin32 winshell`
  - After enabling, verify the shortcut appears in Task Manager → Startup tab
  - If not appearing: Disable and re-enable the setting to recreate the shortcut
  - Restart Windows after enabling
  - The app registers itself in the Windows StartupApproved registry automatically
- **Notifications**: Requires `win11toast` package
  - Install with: `.\.venv\Scripts\python.exe -m pip install win11toast`
  - Only works on Windows 10/11
  - Fixes WPARAM errors from the unmaintained win10toast library
- **Auto-start not working**: Check that watch folder is configured in preferences
  - App won't auto-start watching if no folder is set

### Settings not persisting between sessions
- Check if `user_preferences.json` exists in app directory
- Check file permissions (should be writable)
- Check log for "Could not save preference" errors
- After a normal exit, preserve a private copy before resetting preferences;
  resetting removes queue configuration, folder/playlist pairs, and webhook settings

### Startup reports corrupted upload safety state
- `upload_history.json`, `upload_state.json`, and `upload_jobs.sqlite3` fail closed;
  deleting them can remove duplicate and recovery evidence
- Exit normally before repair and preserve the originals, any SQLite `-wal`/`-shm`
  files, and `.corrupt.*` / `.invalid.*` backups
- Restore a known-good, consistent backup or investigate the reported error;
  do not replace upload safety files with empty JSON to force startup

### App doesn't start minimized even when enabled
- Make sure you're using `main.pyw`
- Check "Start minimized to tray" checkbox is enabled
- System tray must be working for minimized start to work

---

## Security Best Practices

### Credential Protection
- Never commit `client_secrets.json` to git
- Never commit `token.pickle` to git
- `.gitignore` included for protection
- Token saves use a flushed, synced same-directory temporary file and atomic
  replacement, so a failed write does not truncate the last valid token
- Token file ACL hardening is attempted before publication on Windows when
  `pywin32` is installed; failure is logged as a warning for compatibility
- `token.pickle` is trusted local state and deserialized with Python `pickle`
- Treat `user_preferences.json` as private if Discord webhook notifications are configured, because webhook URLs allow posting to the target Discord channel.
- Do not paste webhook URLs into issues, screenshots, logs, or support bundles. Rotate the webhook in Discord if it is accidentally shared.
- SQLite jobs and backups contain resumable session URLs and private file paths.
  Protect them too. Discord request errors redact the configured webhook URL and
  its ID/token path parts. Other exception text can still contain sensitive
  context, so review logs before sharing them.

### File Permissions
On Windows with `pywin32` available, the app attempts to set `token.pickle` to
owner-only access before publishing it:
```
Owner: FULL_CONTROL
Everyone else: No access
```

### Network Security
- YouTube and Google OAuth API calls use HTTPS
- OAuth tokens refreshed automatically
- Inspect error logs before sharing; the app does not provide universal secret redaction

### Dependency Security
- Runtime dependencies are pinned in `requirements.txt`.
- `google-api-python-client` is an explicit resumable-upload compatibility
  boundary. Run the resumable and upload-executor suites before changing it;
  they verify session persistence and probe-before-resume behavior against the
  real client implementation. Also diff `googleapiclient.http.HttpRequest`
  against the previous pin, since the adapter relies on its private resume
  state. A guard test fails until the expected version is updated on purpose.
- Optional audit check:
  ```powershell
  .\.venv\Scripts\python.exe -m pip install pip-audit
  .\.venv\Scripts\python.exe -m pip_audit -r requirements.txt
  ```
- Review audit results before upgrading packages, especially Windows-specific packages used for tray, notifications, startup integration, and token ACL hardening.

---

## State File Formats

`ARCHITECTURE.md` is the canonical reference for state-file ownership and
loading rules; the examples below are the user-facing view for diagnosis.

| File | Writer | Loading behavior | Purpose |
| --- | --- | --- | --- |
| `upload_jobs.sqlite3` | `UploadJobStore` / `UploadExecutor` | Fail closed on integrity or open errors | Authoritative upload lifecycle, evidence, fingerprints, events, and leases |
| `upload_history.json` | `StateManager` on completion | Fail closed for malformed or schema-invalid safety data | Legacy MD5 history mirror |
| `upload_state.json` | Not written by current production code; import only | Fail closed for malformed or schema-invalid safety data | Legacy retry migration input |
| `quota_state.json` | `StateManager` on quota/upload-limit events and completions | Non-strict; malformed data resets to defaults | Local cooldown and observed upload-window evidence |
| `playlist_sort_state.json` | `StateManager` / `PlaylistService` | Non-strict; malformed data resets to defaults | Interrupted-sort diagnostics only |
| `user_preferences.json` | `StateManager` / GUI | Non-strict; invalid data resets to defaults | UI, automation, notification, folder-pair, and queue settings |
| `app_runtime.log` | GUI `RuntimeLogWriter` | Not validated | Plaintext runtime diagnostics with daily rotation |

### upload_jobs.sqlite3

This is the authoritative upload-lifecycle journal. It records upload phases,
evidence, fingerprints, resumable-session information, recovery jobs, and
cross-process execution leases. It is a SQLite database, not a JSON file; do
not edit it manually. If legacy `upload_history.json` or `upload_state.json`
exists on the first 2.1 startup, the app copies it into `state-backups/` before
importing compatible data.

### upload_history.json

This is a legacy-compatible history mirror. New safety-critical duplicate and
recovery decisions use `upload_jobs.sqlite3`.
```json
{
  "abc123def456...": {
    "filename": "video.mp4",
    "upload_date": "2025-10-22T14:30:00",
    "video_id": "dQw4w9WgXcQ"
  }
}
```

### upload_state.json

This is a legacy retry-state input, not a file created by current 2.1 installs.
If it exists on startup, the app backs it up and imports compatible records once.
Active safety-hardened upload jobs and their phases are stored in
`upload_jobs.sqlite3`.
```json
{
  "C:/Videos/video.mp4": {
    "state": "failed",
    "timestamp": "2025-10-22T14:30:00",
    "retry_count": 1,
    "next_retry_time": "2025-10-22T14:31:00"
  }
}
```

Legacy states may be `pending`, `uploading`, `completed`, `failed`, or
`uploaded_move_failed`. They are retained for compatibility only; incomplete
legacy records become review jobs rather than automatic retries. Current
archival and recovery phases, including `archive_pending` and
`review_required`, are stored in `upload_jobs.sqlite3` and shown in the
**Recovery...** window.

### quota_state.json
```json
{
  "last_quota_hit": "2025-10-22T14:30:00",
  "last_upload_limit_hit": "2025-10-22T14:30:00",
  "upload_window_started_at": "2025-10-23T14:31:00",
  "quota_cooldown_started_at": "2025-10-22T14:30:00"
}
```

`quota_cooldown_started_at` is when the current cooldown's 24 hours started
counting: for an upload-limit hit, the first upload YouTube accepted in the
24 hours before it; otherwise the hit itself. `last_quota_hit` is the latest
hit. The cooldown ends 24 hours plus the buffer after
`quota_cooldown_started_at`; a hit at or after that time is a failed retry, and
the next check comes 30 minutes after it. Files without `quota_cooldown_started_at` treat
`last_quota_hit` as the start. `last_upload_limit_hit` is set only when the
error is classified as an upload-limit response. `upload_window_started_at`
marks the first successful completion after that limit; the GUI’s **Since
uploads resumed** count is derived from it. The file is local policy and
evidence, not a model of YouTube’s remaining quota.

### playlist_sort_state.json
```json
{
  "schema_version": 2,
  "playlists": {
    "PLxxxxxxxxxxxxxxxx": {
      "playlist_title": "Archive",
      "status": "interrupted",
      "reason": "rate_limit",
      "started_at": "2026-07-10T10:00:00",
      "updated_at": "2026-07-10T10:04:12",
      "planned_updates": 48,
      "accepted_updates": 17,
      "last_error": "rateLimitExceeded"
    }
  }
}
```

This file is diagnostic only. Saved positions and item snapshots are never used
to continue a sort; every attempt fetches the current playlist and builds a new
minimum-move plan.

### user_preferences.json
```json
{
  "last_watch_folder": "C:/Videos/ToUpload",
  "privacy_setting": "unlisted",
  "playlist_title": "My Gaming Clips",
  "playlist_folder_pairs": {
    "c:/videos/toupload": "My Gaming Clips"
  },
  "video_category": "Gaming",
  "autonomous_mode": true,
  "auto_start_watching": true,
  "start_minimized": true,
  "notify_when_empty": true,
  "start_with_windows": true,
  "notify_upload_success": false,
  "notify_upload_failed": true,
  "notify_quota_exceeded": true,
  "notify_batch_complete": false,
  "discord_webhook_url": "",
  "upload_queue": {
    "current_entry_id": "queue-entry-id",
    "entries": [
      {
        "entry_id": "queue-entry-id",
        "folder_path": "C:/Videos/ToUpload",
        "playlist_title": "My Gaming Clips",
        "playlist_id": "PLxxxxxxxxxxxxxxxx",
        "privacy_status": "unlisted",
        "category": "Gaming",
        "enabled": true,
        "paused_reason": null,
        "last_status": "Empty",
        "last_checked_at": "2026-11-24T14:30:00"
      }
    ]
  }
}
```

`entry_id` and `playlist_id` are stable identifiers. `playlist_title` is the
current dropdown label and may be ID-qualified when remote titles collide.
`paused_reason` is a persisted pause explanation cleared by **Save Selected**.
`last_status` and `last_checked_at` are runtime presentation state, not queue
configuration.

`app_runtime.log` rotates at local midnight. Up to 180 daily backup files are
retained beside the active log.

### Backing Up and Restoring State

The SQLite journal uses WAL mode. Copying only `upload_jobs.sqlite3` while the
app is running can omit committed transactions that are still in
`upload_jobs.sqlite3-wal`.

For a reliable backup:

1. Prefer a normal app exit first, so workers and the journal are idle.
2. Back up the whole state set together: `upload_jobs.sqlite3`,
   `upload_history.json` (if present), `upload_state.json` (if present),
   `quota_state.json`, `playlist_sort_state.json`, and
   `user_preferences.json`. Include the SQLite `-wal` and `-shm` files if the
   app was stopped while they still exist.
3. If a live backup is required, use a SQLite backup tool or the SQLite backup
   API rather than a plain file copy. The codebase's
   `StateManager.export_state_for_backup` uses that API and copies the upload
   history/state, quota, and playlist-sort JSON files; it does not include
   `user_preferences.json`. It is currently a developer/support helper, not a
   GUI action.
4. Verify the database backup with `PRAGMA integrity_check;` before relying on
   it.

To restore, stop the app, preserve the current files for diagnosis, replace the
state set from the same backup, and remove stale `-wal`/`-shm` files only after
confirming they belong to the replaced database. Restore only a backup taken
from the same working directory/account context. Do not force startup by
replacing safety files with empty JSON.

`state-backups/` contains one-time legacy migration copies; it is not a rolling
application backup.
