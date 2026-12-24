# YouTube Uploader

Windows desktop app that uploads large batches of clips to YouTube on its own.

I record hundreds of one-minute clips and wanted them archived on YouTube without watching over the process. YouTube only accepts a limited number of uploads a day, so a batch takes days. This app runs from the system tray until every clip is uploaded, in the right playlist and safe to delete from the PC.

## What it does

- **Upload queue:** several folders, each with its own playlist, privacy and category.
- **Runs for days:** when YouTube's daily limit is reached, it waits and carries on by itself.
- **Survives failures:** a lost connection, an expired sign-in, a full drive or a restart does not lose its place.
- **No duplicates:** files are identified by their SHA-256 hash, not by name.
- **Clear end state:** a clip only moves to `Uploaded/` once YouTube has processed it and it is in its playlist.
- **Extras:** playlist sorting, Windows and Discord notifications, and start with Windows.

## Design decisions

Priorities, in order: lose no files, put every clip in the right playlist, need no attention, and only then be fast.

- **Every upload is a durable job.** Each step is recorded in SQLite before moving on: copy, upload, processing, playlist, archive. After a crash, the app resumes from the last confirmed step.
- **When the outcome is unknown, it stops and asks.** If the app cannot prove whether YouTube received a clip, it does not guess. The job goes to a recovery window and the files stay where they are.
- **Problems that are not the file's fault do not count against it.** Network outages, sign-in errors and quota limits never use up a clip's retry attempts.
- **The daily limit is measured, not assumed.** In my logs it varied between about 10 and 22 videos and did not reset at a fixed hour. The app counts 24 hours from the first upload of the day, then checks every 30 minutes.
- **One upload at a time.** A lease in the database stops two copies of the app from working on the same clip.

[ARCHITECTURE.md](ARCHITECTURE.md) describes the job phases, modules and internal contracts.

## Getting started

You need Windows 10 or 11, Python 3.11 or later, and your own Google API credentials.

1. Create a desktop OAuth client with the YouTube Data API enabled. The [guide](docs/guide.md#step-1-get-google-api-credentials) has every step.
2. Save the file as `client_secrets.json` next to `main.pyw`.
3. Install and run:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.pyw
```

The first run opens the browser to sign in. Then choose a folder, a playlist and a privacy setting, and press **Start Watching**.

The [user guide](docs/guide.md) covers the queue, automation, recovery, backups and troubleshooting.

## Tests

493 tests cover the upload steps, recovery, the queue and the interface. They use fakes, so they need neither a network connection nor a Google account.

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

CI runs them on Windows with Python 3.11, 3.12 and 3.13.

## Limits

- Windows only.
- Titles come from the file name. There is no editing of descriptions or tags.
- Google sign-ins expire after seven days while the OAuth app is in testing mode.

## License

[MIT](LICENSE)
