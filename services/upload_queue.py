"""Sequential watch-folder queue configuration and dispatch."""

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional, TypedDict

import config
from utils.upload_utils import STOP_QUEUE, UploadOutcome, UploadOutcomeValue

PLAYLIST_UNAVAILABLE_REASON = 'Selected playlist is unavailable; entry needs attention.'
PLAYLISTS_NOT_LOADED_REASON = (
    'Could not load playlists from YouTube; will retry on the next check.'
)


@dataclass(frozen=True)
class QueueEntry:
    entry_id: str
    folder_path: str
    playlist_title: str = "No Playlist"
    playlist_id: str = None
    privacy_status: str = config.DEFAULT_PRIVACY_SETTING
    category: str = config.DEFAULT_VIDEO_CATEGORY
    enabled: bool = True
    paused_reason: str = None
    last_status: str = ""
    last_checked_at: str = None

    @classmethod
    def from_dict(cls, data):
        return cls(
            entry_id=str(data.get('entry_id') or uuid.uuid4()),
            folder_path=str(data.get('folder_path') or ''),
            playlist_title=str(data.get('playlist_title') or 'No Playlist'),
            playlist_id=data.get('playlist_id') or None,
            privacy_status=data.get('privacy_status') or config.DEFAULT_PRIVACY_SETTING,
            category=data.get('category') or config.DEFAULT_VIDEO_CATEGORY,
            enabled=bool(data.get('enabled', True)),
            paused_reason=data.get('paused_reason') or None,
            last_status=data.get('last_status') or '',
            last_checked_at=data.get('last_checked_at') or None,
        )

    def to_dict(self):
        return {
            'entry_id': self.entry_id,
            'folder_path': self.folder_path,
            'playlist_title': self.playlist_title,
            'playlist_id': self.playlist_id,
            'privacy_status': self.privacy_status,
            'category': self.category,
            'enabled': self.enabled,
            'paused_reason': self.paused_reason,
            'last_status': self.last_status,
            'last_checked_at': self.last_checked_at,
        }

    def upload_settings(self):
        return {
            'privacy_status': self.privacy_status,
            'playlist_id': self.playlist_id,
            'category': self.category,
        }


class QueueCallbacks(TypedDict, total=False):
    refresh_client: Callable[[], None]
    on_entry_start: Callable[[QueueEntry], None]
    on_entry_paused: Callable[[QueueEntry, str], None]
    on_entry_empty: Callable[[QueueEntry], None]
    on_entry_no_ready: Callable[[QueueEntry], None]
    on_entry_batch_found: Callable[[QueueEntry, int], None]
    on_entry_batch_cancelled: Callable[[QueueEntry], None]
    on_entry_batch_stopped: Callable[[QueueEntry, int, int], None]
    on_file_start: Callable[[QueueEntry, str, int, int], None]
    on_progress: Callable[[QueueEntry, int, int, int], None]
    on_upload_phase: Callable[
        [QueueEntry, str, int, int, str, Optional[str], Optional[dict]],
        None,
    ]
    on_file_result: Callable[
        [QueueEntry, bool, str, str, Optional[str], UploadOutcomeValue],
        None,
    ]
    on_file_error: Callable[[QueueEntry, str, Exception], None]
    on_quota_exceeded: Callable[[QueueEntry], None]
    on_uploads_waiting: Callable[[QueueEntry, str], None]
    on_entry_review: Callable[[QueueEntry, str, str], None]
    on_entry_complete: Callable[[QueueEntry, dict], None]


class QueueSleepCallbacks(TypedDict, total=False):
    set_next_check: Callable[[str], None]


SUPPORTED_QUEUE_CALLBACKS = frozenset(QueueCallbacks.__annotations__)
SUPPORTED_QUEUE_SLEEP_CALLBACKS = frozenset(QueueSleepCallbacks.__annotations__)


class UploadQueueConfig:
    """Validates and updates durable queue configuration."""

    @staticmethod
    def normalize_entries(entries):
        normalized = []
        seen_enabled = set()
        for item in entries or []:
            entry = item if isinstance(item, QueueEntry) else QueueEntry.from_dict(item)
            if not entry.folder_path:
                continue
            folder_key = os.path.normcase(os.path.abspath(entry.folder_path))
            if entry.enabled:
                if folder_key in seen_enabled:
                    raise ValueError(f"Duplicate enabled queue folder: {entry.folder_path}")
                seen_enabled.add(folder_key)
            normalized.append(entry)
        return normalized

    @staticmethod
    def to_preferences(entries, current_entry_id=None):
        normalized = UploadQueueConfig.normalize_entries(entries)
        return {
            'entries': [entry.to_dict() for entry in normalized],
            'current_entry_id': current_entry_id,
        }


class UploadQueueDispatcher:
    """Runs enabled queue entries sequentially through the existing batch uploader."""

    def __init__(self, upload_manager, file_handler, auth_manager=None, logger=None):
        self.upload_manager = upload_manager
        self.file_handler = file_handler
        self.auth_manager = auth_manager
        self.logger = logger
        self.should_stop = False
        self.current_entry_id = None

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _current_playlist_id(self, entry):
        """Returns the entry's playlist ID if the playlist cache still has it."""
        if not self.auth_manager:
            return entry.playlist_id
        if entry.playlist_id:
            if self.auth_manager.get_playlist_label_for_id(entry.playlist_id):
                return entry.playlist_id
            return None
        return self.auth_manager.get_playlist_id(entry.playlist_title)

    @staticmethod
    def _entry_log_label(entry):
        return (
            f"id={entry.entry_id}, folder='{entry.folder_path}', "
            f"playlist='{entry.playlist_title}', privacy='{entry.privacy_status}', "
            f"category='{entry.category}'"
        )

    @staticmethod
    def _format_next_check(check_time):
        now = datetime.now()
        if check_time.date() != now.date():
            return check_time.strftime('%Y-%m-%d %H:%M:%S')
        return check_time.strftime('%H:%M:%S')

    def request_stop(self):
        self.should_stop = True

    def reset_stop(self):
        self.should_stop = False

    @staticmethod
    def _validate_callbacks(callbacks, supported, contract_name):
        if callbacks is None:
            return {}
        if not isinstance(callbacks, dict):
            raise TypeError(f"{contract_name} callbacks must be provided as a dictionary")

        unknown = sorted(set(callbacks) - supported)
        if unknown:
            raise ValueError(
                f"Unsupported {contract_name} callback(s): " + ", ".join(unknown)
            )

        non_callable = sorted(
            name for name, callback in callbacks.items() if not callable(callback)
        )
        if non_callable:
            raise TypeError(
                f"{contract_name} callback(s) must be callable: "
                + ", ".join(non_callable)
            )
        return callbacks

    def run_once(
        self,
        entries,
        callbacks: Optional[QueueCallbacks] = None,
        force_cooldown_check=False,
    ):
        """Runs one sequential queue pass.

        ``force_cooldown_check`` is an explicit user override. When true, the
        dispatcher bypasses the app's conservative local cooldown and propagates
        ``ignore_cooldown`` to uploads so YouTube can be tried again. It is not a
        read-only status refresh and may initiate a real upload attempt.
        """
        callbacks = self._validate_callbacks(
            callbacks,
            SUPPORTED_QUEUE_CALLBACKS,
            "queue",
        )
        if self.upload_manager.is_in_cooldown() and not force_cooldown_check:
            self._log("Queue dispatch skipped: upload manager is already in cooldown")
            return {'quota_exceeded': True, 'uploaded': 0, 'entries_checked': 0}
        if self.upload_manager.is_in_cooldown() and force_cooldown_check:
            self._log("Queue force check bypassing local cooldown")

        enabled = [entry for entry in UploadQueueConfig.normalize_entries(entries) if entry.enabled]
        total_entries = len(entries or [])
        self._log(
            f"Queue dispatch pass starting: {len(enabled)} enabled of {total_entries} configured entr"
            f"{'y' if total_entries == 1 else 'ies'}"
        )
        if not enabled:
            self._log("Queue dispatch pass skipped: no enabled entries")
            return {'quota_exceeded': False, 'uploaded': 0, 'entries_checked': 0}

        totals = {'quota_exceeded': False, 'uploaded': 0, 'entries_checked': 0}
        # None until this pass reloads playlists; then whether the reload worked.
        playlists_reloaded = None
        for entry in enabled:
            if self.should_stop:
                self._log("Queue dispatch stop requested before next entry")
                break
            # Every pause is a playlist pause, so revalidate instead of
            # skipping: a pause saved after a failed fetch must not stick.
            if entry.playlist_title != 'No Playlist':
                playlist_id = self._current_playlist_id(entry)
                if not playlist_id and playlists_reloaded is None:
                    fetch_playlists = getattr(self.auth_manager, 'fetch_playlists', None)
                    if fetch_playlists:
                        self._log(
                            "Queue entry playlist is not cached; reloading playlists "
                            f"from YouTube: {self._entry_log_label(entry)}"
                        )
                        playlists_reloaded = bool(fetch_playlists())
                        if playlists_reloaded:
                            playlist_id = self._current_playlist_id(entry)
                if not playlist_id:
                    reason = (
                        PLAYLISTS_NOT_LOADED_REASON
                        if playlists_reloaded is False
                        else PLAYLIST_UNAVAILABLE_REASON
                    )
                    self._log(
                        f"Queue entry paused: {self._entry_log_label(entry)}; "
                        f"reason='{reason}'"
                    )
                    callbacks.get('on_entry_paused', lambda *_: None)(entry, reason)
                    continue
                if playlist_id != entry.playlist_id:
                    self._log(
                        f"Queue entry playlist id refreshed: {self._entry_log_label(entry)}"
                    )
                    entry = QueueEntry(**{**entry.to_dict(), 'playlist_id': playlist_id})

            totals['entries_checked'] += 1
            self._log(f"Queue entry dispatching: {self._entry_log_label(entry)}")
            callbacks.get('on_entry_start', lambda *_: None)(entry)
            self.current_entry_id = entry.entry_id

            upload_settings = entry.upload_settings()
            if force_cooldown_check:
                # Preserve the Force Check contract through the upload executor;
                # otherwise its own cooldown guard would silently defeat the
                # user's explicit retry attempt.
                upload_settings['ignore_cooldown'] = True

            try:
                result = self.upload_manager.batch_uploader.upload_folder(
                    entry.folder_path,
                    callbacks=self._wrap_callbacks(callbacks, entry),
                    should_stop=lambda: self.should_stop,
                    upload_settings=upload_settings,
                )
            finally:
                self.current_entry_id = None
            totals['uploaded'] += result.get('success_count', 0)
            self._log(
                f"Queue entry completed: id={entry.entry_id}, "
                f"success={result.get('success_count', 0)}, "
                f"failed={result.get('fail_count', 0)}, "
                f"skipped={result.get('skip_count', 0)}, "
                f"total={result.get('total_files', 0)}, "
                f"quota_exceeded={result.get('quota_exceeded', False)}"
            )
            if result.get('quota_exceeded'):
                totals['quota_exceeded'] = True
                self._log(f"Queue dispatch paused by quota at entry id={entry.entry_id}")
                callbacks.get('on_quota_exceeded', lambda *_: None)(entry)
                break
            callbacks.get('on_entry_complete', lambda *_: None)(entry, result)
            stop_scope = result.get('stop_scope')
            if stop_scope:
                self._log(
                    f"Queue entry id={entry.entry_id} stopped early: "
                    f"{result.get('stop_message')}"
                )
                callbacks.get('on_uploads_waiting', lambda *_: None)(entry, stop_scope)
                if stop_scope == STOP_QUEUE:
                    break

        self.current_entry_id = None
        self._log(
            f"Queue dispatch pass finished: checked={totals['entries_checked']}, "
            f"uploaded={totals['uploaded']}, quota_exceeded={totals['quota_exceeded']}"
        )
        return totals

    def sleep_after_run(self, callbacks: Optional[QueueSleepCallbacks] = None):
        callbacks = self._validate_callbacks(
            callbacks,
            SUPPORTED_QUEUE_SLEEP_CALLBACKS,
            "queue sleep",
        )
        if self.upload_manager.is_in_cooldown():
            cooldown_end = self.upload_manager.get_cooldown_end_time()
            if cooldown_end:
                next_check = self._format_next_check(cooldown_end)
                callbacks.get('set_next_check', lambda *_: None)(f"Next check: {next_check}")
                seconds = (cooldown_end - datetime.now()).total_seconds()
                self._log(f"Queue sleeping for cooldown until {next_check}")
                return seconds
        next_check_time = datetime.now() + timedelta(seconds=config.WATCH_FOLDER_POLL_INTERVAL)
        callbacks.get('set_next_check', lambda *_: None)(
            f"Next check: {self._format_next_check(next_check_time)}"
        )
        self._log(
            f"Queue sleeping until next poll at {self._format_next_check(next_check_time)}"
        )
        return config.WATCH_FOLDER_POLL_INTERVAL

    def _wrap_callbacks(self, callbacks, entry):
        wrapped = {}

        def on_batch_cancelled():
            callbacks.get('on_entry_batch_cancelled', lambda *_: None)(entry)

        def on_batch_stopped(success_count, total_files):
            callbacks.get('on_entry_batch_stopped', lambda *_: None)(
                entry, success_count, total_files
            )

        def on_batch_found(total_files):
            callbacks.get('on_entry_batch_found', lambda *_: None)(entry, total_files)

        def on_file_start(filepath, index, total_files):
            callbacks.get('on_file_start', lambda *_: None)(
                entry, filepath, index, total_files
            )

        def on_progress(current_index, total_files, percent):
            callbacks.get('on_progress', lambda *_: None)(
                entry, current_index, total_files, percent
            )

        def on_upload_phase(filepath, index, total_files, phase, message=None, job=None):
            callbacks.get('on_upload_phase', lambda *_: None)(
                entry, filepath, index, total_files, phase, message, job
            )

        def on_no_files():
            callbacks.get('on_entry_empty', lambda *_: None)(entry)

        def on_no_ready_files():
            callbacks.get('on_entry_no_ready', lambda *_: None)(entry)

        def on_file_error(filepath, error):
            callbacks.get('on_file_error', lambda *_: None)(entry, filepath, error)

        def on_file_result(success, message, filepath, video_id, outcome):
            callbacks.get('on_file_result', lambda *_: None)(
                entry, success, message, filepath, video_id, outcome
            )
            if outcome == UploadOutcome.REVIEW_REQUIRED:
                callbacks.get('on_entry_review', lambda *_: None)(entry, filepath, message)

        wrapped['on_batch_cancelled'] = on_batch_cancelled
        wrapped['on_batch_stopped'] = on_batch_stopped
        wrapped['on_batch_found'] = on_batch_found
        wrapped['on_file_start'] = on_file_start
        wrapped['on_progress'] = on_progress
        wrapped['on_upload_phase'] = on_upload_phase
        wrapped['on_no_files'] = on_no_files
        wrapped['on_no_ready_files'] = on_no_ready_files
        wrapped['on_file_error'] = on_file_error
        wrapped['on_file_result'] = on_file_result
        refresh_client = callbacks.get('refresh_client')
        if refresh_client:
            wrapped['refresh_client'] = refresh_client
        return wrapped
