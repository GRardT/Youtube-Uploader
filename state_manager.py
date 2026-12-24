# =============================================================================
# state_manager.py - State Persistence Module
# =============================================================================
# Purpose: Coordinates JSON compatibility state and the authoritative SQLite
#          upload-job journal.
#
# State Files Managed:
# 1. upload_history.json - Legacy MD5 history mirror imported into SQLite
# 2. upload_state.json - Legacy retry state, read once as migration input
# 3. quota_state.json - Timestamp used for the app's local upload cooldown
# 4. playlist_sort_state.json - Interrupted playlist-sort diagnostics
# 5. user_preferences.json - Persisted UI/automation/notification preferences
# 6. upload_jobs.sqlite3 - Authoritative safety-hardened upload lifecycle
#
# Key Features:
# - Atomic writes (write to temp file, then rename)
# - JSON schema validation
# - Backward compatible with existing state files
# - Transactional upload lifecycle, recovery, and cross-process lease state
# - Centralized cooldown and preference state
#
# Data Integrity:
# JSON writes use atomic replacement; durable upload-job changes use SQLite
# transactions to preserve consistency if the app crashes.
# =============================================================================

import os
from datetime import datetime, timedelta
import shutil
import config
from utils.logging import LoggerMixin
from storage.json_store import JsonStore
from storage.upload_history_store import UploadHistoryStore
from storage.upload_state_store import UploadStateStore
from storage.quota_state_store import QuotaStateStore
from storage.playlist_sort_store import PlaylistSortStore
from storage.preferences_store import PreferencesStore
from storage.upload_job_store import UploadJobStore, UploadJobStoreError


class StateManagerError(Exception):
    """
    Custom exception for state management errors.
    
    This allows calling code to distinguish between state management errors
    and other types of errors (network, API, etc.)
    """
    pass


class StateManager(LoggerMixin):
    """
    Coordinates persistent state for the YouTube Uploader.
    
    JSON compatibility stores provide atomic writes, validation, and backups of
    malformed JSON. The SQLite upload journal is the authoritative durable
    lifecycle store and fails closed when its integrity cannot be verified.

    This class also provides centralized in-memory cooldown state.

    Attributes:
        upload_history (dict): Legacy MD5 hash -> video metadata mirror
        upload_states (dict): Legacy filepath -> retry metadata, used only
            as one-time migration input; it does not drive uploads
        quota_state (dict): Contains 'last_quota_hit' timestamp
    """
    
    def __init__(self, logger=None):
        """
        Initialize the StateManager.
        
        Args:
            logger (callable, optional): Function to call for logging messages.
                                        If None, no logging is performed.
        """
        self.logger = logger
        self.json_store = JsonStore(self.logger, StateManagerError)
        self.upload_history_store = UploadHistoryStore(self.json_store, self.logger)
        self.upload_state_store = UploadStateStore(self.json_store, self.logger)
        self.quota_state_store = QuotaStateStore(self.json_store, self.logger)
        self.playlist_sort_store = PlaylistSortStore(self.json_store, self.logger)
        self.preferences_store = PreferencesStore(self.json_store, self.logger)
        self._closed = False
        try:
            self.upload_job_store = UploadJobStore(config.UPLOAD_JOB_DB_FILE, self.logger)
        except UploadJobStoreError as error:
            raise StateManagerError(str(error)) from error

        try:
            # In-memory state (loaded from files)
            self.upload_history = {}  # { md5_hash: { filename, upload_date, video_id } }
            self.upload_states = {}   # { filepath -> retry metadata }
            self.quota_state = {}     # { last_quota_hit: ISO timestamp }
            self.playlist_sort_state = self._empty_playlist_sort_state()

            # Load existing state from disk
            self._load_all_state()
            self._migrate_legacy_upload_data()
        except BaseException:
            try:
                self.close()
            except BaseException as cleanup_error:
                try:
                    self._log(
                        "Warning: Could not close upload job store after "
                        f"state initialization failure: {cleanup_error}"
                    )
                except BaseException:
                    pass
            raise
    
    # -------------------------------------------------------------------------
    # Load State from Disk
    # -------------------------------------------------------------------------
    
    def _load_all_state(self):
        """
        Loads all state files from disk into memory.
        
        This is called during initialization. Invalid compatibility state such
        as preferences is backed up and reset; malformed or invalid upload
        history/state raises so the authoritative safety state is not discarded.
        """
        # Load upload history
        self.upload_history = self.upload_history_store.load()
        
        # Load upload states
        self.upload_states = self.upload_state_store.load()
        
        # Load quota state
        self.quota_state = self.quota_state_store.load()

        # Load playlist sort state
        loaded_sort_state = self.playlist_sort_store.load()
        self.playlist_sort_state = self._normalize_playlist_sort_state(
            loaded_sort_state
        )
        if loaded_sort_state and loaded_sort_state != self.playlist_sort_state:
            self.playlist_sort_store.save(self.playlist_sort_state)

        # Load user preferences
        self.user_preferences = self.preferences_store.load()

        self._log("State loading complete")

    def close(self):
        """Closes durable resources after upload workers have stopped."""
        if self._closed:
            return
        self.upload_job_store.close()
        self._closed = True

    def _migrate_legacy_upload_data(self):
        """Backs up and imports legacy upload state exactly once."""
        if self.upload_job_store.get_meta('legacy_migration_complete') == '1':
            return

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup_directory = os.path.join(config.UPLOAD_STATE_BACKUP_DIR, timestamp)
        legacy_files = [config.UPLOAD_HISTORY_FILE, config.UPLOAD_STATE_FILE]

        try:
            existing_files = [path for path in legacy_files if os.path.exists(path)]
            if existing_files:
                os.makedirs(backup_directory, exist_ok=False)
                for path in existing_files:
                    shutil.copy2(path, os.path.join(backup_directory, os.path.basename(path)))
                self._log(f"Backed up legacy upload state to {backup_directory}")

            self.upload_job_store.import_legacy_history(self.upload_history)

            for filepath, state_info in self.upload_states.items():
                state = state_info.get('state')
                if state == 'completed' or not os.path.exists(filepath):
                    continue

                job, _ = self.upload_job_store.create_or_get_job(
                    filepath,
                    origin='legacy',
                )
                self.upload_job_store.transition(
                    job['job_id'],
                    'review_required',
                    message=(
                        f"Imported legacy {state!r} state; remote acceptance cannot be "
                        "proven safely, so automatic retry is disabled."
                    ),
                    last_error=f"Legacy state requires reconciliation: {state}",
                )

            self.upload_job_store.set_meta('legacy_migration_complete', '1')
            self.upload_job_store.set_meta('legacy_migration_timestamp', datetime.now().isoformat())
        except Exception as error:
            raise StateManagerError(
                f"Legacy upload-state migration failed; uploads are disabled: {error}"
            ) from error
    
    # -------------------------------------------------------------------------
    # Upload History Management
    # -------------------------------------------------------------------------
    
    def record_completed_upload(self, sha256, md5, filename, video_id, job_id):
        """Records a terminal upload fingerprint in the transactional journal."""
        self.upload_job_store.record_fingerprint(
            sha256,
            md5,
            filename,
            video_id,
            job_id,
        )
        try:
            self._record_upload_window_success(sha256=sha256, md5=md5)
        except Exception as error:
            self._log(f"Warning: could not update observed upload window: {error}")

        # Keep the legacy history file current during the 2.1 transition.
        if md5:
            self.upload_history[md5] = {
                'filename': filename,
                'upload_date': datetime.now().isoformat(),
                'video_id': video_id,
            }
            self.upload_history_store.save(self.upload_history)

    def is_upload_fingerprint_known(self, sha256=None, md5=None):
        return self.upload_job_store.is_uploaded(sha256=sha256, md5=md5)

    def find_upload_fingerprint(self, sha256=None, md5=None):
        return self.upload_job_store.find_fingerprint(sha256=sha256, md5=md5)

    def create_or_get_upload_job(self, *args, **kwargs):
        return self.upload_job_store.create_or_get_job(*args, **kwargs)

    def transition_upload_job(self, *args, **kwargs):
        return self.upload_job_store.transition(*args, **kwargs)

    def get_upload_job(self, job_id):
        return self.upload_job_store.get_job(job_id)

    def get_active_upload_job(self, filepath):
        return self.upload_job_store.get_active_job_for_source(filepath)

    def get_recoverable_upload_jobs(self):
        return self.upload_job_store.list_recoverable_jobs()

    def get_upload_recovery_jobs(self):
        return self.upload_job_store.list_review_jobs()

    def get_upload_job_events(self, job_id):
        return self.upload_job_store.list_events(job_id)

    def claim_upload_job(self, job_id, owner, lease_expires_at):
        return self.upload_job_store.claim_job(job_id, owner, lease_expires_at)

    def claim_upload_execution_lease(self, owner, lease_expires_at):
        return self.upload_job_store.claim_execution_lease(owner, lease_expires_at)

    def renew_upload_job_lease(self, job_id, owner, lease_expires_at):
        return self.upload_job_store.renew_job_lease(
            job_id, owner, lease_expires_at
        )

    def renew_upload_execution_lease(self, owner, lease_expires_at):
        return self.upload_job_store.renew_execution_lease(owner, lease_expires_at)

    def renew_active_upload_leases(self, job_id, owner, lease_expires_at):
        return self.upload_job_store.renew_active_leases(
            job_id, owner, lease_expires_at
        )

    def release_upload_job(self, job_id, owner):
        self.upload_job_store.release_job(job_id, owner)

    def release_upload_execution_lease(self, owner):
        self.upload_job_store.release_execution_lease(owner)

    def mark_upload_workflow_complete(self, job_id, filename, lease_owner=None):
        job = self.upload_job_store.mark_workflow_complete(
            job_id, filename, lease_owner=lease_owner
        )

        # The SQLite journal is authoritative. Legacy history is compatibility
        # data, so a failure here must not undo a verified archive.
        try:
            if job.get('md5'):
                self.upload_history[job['md5']] = {
                    'filename': filename,
                    'upload_date': datetime.now().isoformat(),
                    'video_id': job.get('video_id'),
                }
                self.upload_history_store.save(self.upload_history)
        except Exception as error:
            self._log(f"Warning: could not update legacy upload history: {error}")

        try:
            self._record_upload_window_success(
                sha256=job.get('sha256'),
                md5=job.get('md5'),
            )
        except Exception as error:
            self._log(f"Warning: could not update observed upload window: {error}")

        return job
    
    def get_upload_count(self):
        """
        Returns the total number of files uploaded (all time).
        
        Returns:
            int: Number of uploads in history
        """
        return len(self.upload_history)

    def get_upload_count_for_date(self, target_date=None):
        """
        Returns the number of successful uploads recorded on a local date.

        Args:
            target_date (date, optional): Date to count. Defaults to today.
        """
        target_date = target_date or datetime.now().date()
        count = 0

        for upload_info in self.upload_history.values():
            if not isinstance(upload_info, dict):
                continue

            upload_date = upload_info.get('upload_date')
            if not upload_date:
                continue

            try:
                if datetime.fromisoformat(upload_date).date() == target_date:
                    count += 1
            except Exception:
                continue

        return count

    def get_upload_count_since_resume(self):
        """Returns completions in the observed upload window, if known."""
        started_at = self.quota_state.get('upload_window_started_at')
        if not started_at:
            return None

        try:
            datetime.fromisoformat(started_at)
        except (TypeError, ValueError):
            return None

        return self.upload_job_store.count_fingerprints_completed_since(started_at)

    def _record_upload_window_success(self, sha256=None, md5=None):
        """Starts a new observed window on the first completion after a limit."""
        limit_hit = self.quota_state.get('last_upload_limit_hit')
        if not limit_hit:
            return

        fingerprint = self.upload_job_store.find_fingerprint(
            sha256=sha256,
            md5=md5,
        )
        if not fingerprint:
            return

        completed_at = fingerprint.get('completed_at')
        try:
            limit_hit_dt = datetime.fromisoformat(limit_hit)
            completed_at_dt = datetime.fromisoformat(completed_at)
        except (TypeError, ValueError):
            return

        if completed_at_dt <= limit_hit_dt:
            return

        current_start = self.quota_state.get('upload_window_started_at')
        if current_start:
            try:
                if datetime.fromisoformat(current_start) > limit_hit_dt:
                    return
            except (TypeError, ValueError):
                pass

        self.quota_state['upload_window_started_at'] = completed_at
        self.quota_state_store.save(self.quota_state)
        self._log(f"Observed uploads resume at {completed_at}")
    
    # -------------------------------------------------------------------------
    # Quota State Management (24-Hour Cooldown)
    # -------------------------------------------------------------------------
    
    def get_last_quota_hit(self):
        """
        Returns the timestamp of the last quota hit.
        
        Returns:
            str: ISO format timestamp, or None if never hit quota
            
        Example:
            >>> sm = StateManager()
            >>> last_hit = sm.get_last_quota_hit()
            >>> if last_hit:
            ...     print(f"Last quota hit: {last_hit}")
        """
        return self.quota_state.get('last_quota_hit')
    
    def record_quota_hit(self, reason=None):
        """
        Records that quota was hit right now and, when classified, records an
        upload-limit boundary separately from API-unit quota exhaustion.
        
        A new cooldown starts from the first upload YouTube accepted in the
        24 hours before an upload-limit hit, because the channel's upload count
        appears to roll off 24 hours after each upload. Other quota hits, or a
        hit with no accepted upload in that window, start from the hit itself.

        A hit with no successful upload since the previous hit, soon enough
        after it, continues that cooldown and keeps its start; after the 24
        hours, retries come every ``QUOTA_RECHECK_INTERVAL_MINUTES``. See
        ``get_quota_cooldown_end``.

        Example:
            >>> sm = StateManager()
            >>> sm.record_quota_hit()  # Starts 24-hour cooldown
        """
        now_dt = datetime.now()
        now = now_dt.isoformat()
        started_at = now
        if reason in {'uploadLimitExceeded', 'dailyUploadLimitExceeded'}:
            window_start = (
                now_dt - timedelta(hours=config.QUOTA_COOLDOWN_HOURS)
            ).isoformat()
            started_at = (
                self.upload_job_store.earliest_remote_accept_since(window_start)
                or now
            )
        if self._quota_hit_continues_cooldown(now_dt):
            started_at = self.quota_state.get(
                'quota_cooldown_started_at',
                self.quota_state['last_quota_hit'],
            )
        self.quota_state['quota_cooldown_started_at'] = started_at
        self.quota_state['last_quota_hit'] = now
        if reason in {'uploadLimitExceeded', 'dailyUploadLimitExceeded'}:
            self.quota_state['last_upload_limit_hit'] = now
        
        # Persist immediately (critical for cooldown enforcement)
        self.quota_state_store.save(self.quota_state)
        self._log(f"Recorded quota hit at {now}")

    def _quota_hit_continues_cooldown(self, now_dt):
        """True when a new quota hit is a failed retry of the current cooldown."""
        previous = self.quota_state.get('last_quota_hit')
        if not previous:
            return False
        try:
            previous_dt = datetime.fromisoformat(previous)
        except (TypeError, ValueError):
            return False
        # A hit long after the previous one (for example, the app was off for
        # days) starts over with the full conservative cooldown.
        max_gap = timedelta(
            hours=config.QUOTA_COOLDOWN_HOURS,
            minutes=(
                config.QUOTA_COOLDOWN_BUFFER_MINUTES
                + config.QUOTA_RECHECK_INTERVAL_MINUTES
            ),
        )
        if now_dt - previous_dt > max_gap:
            return False
        # Any upload completed since the previous hit proves quota came back.
        return self.upload_job_store.count_fingerprints_completed_since(previous) == 0

    def get_quota_cooldown_end(self):
        """
        Returns when the local quota cooldown ends, or None without a hit.

        The cooldown ends 24 hours (+ buffer) after its start. A hit at or
        after that point is a failed retry, so the next check comes
        ``QUOTA_RECHECK_INTERVAL_MINUTES`` after it. A hit before that point
        (for example a Force Check) keeps the original end.
        """
        last_hit = self.quota_state.get('last_quota_hit')
        if not last_hit:
            return None
        try:
            last_hit_dt = datetime.fromisoformat(last_hit)
            started_dt = datetime.fromisoformat(
                self.quota_state.get('quota_cooldown_started_at', last_hit)
            )
        except (TypeError, ValueError) as error:
            self._log(f"Error reading quota cooldown state: {error}")
            return None
        full_end = started_dt + timedelta(
            hours=config.QUOTA_COOLDOWN_HOURS,
            minutes=config.QUOTA_COOLDOWN_BUFFER_MINUTES,
        )
        if last_hit_dt < full_end:
            return full_end
        return last_hit_dt + timedelta(minutes=config.QUOTA_RECHECK_INTERVAL_MINUTES)
    
    def clear_quota_state(self):
        """
        Clears the quota state (removes cooldown).
        
        This can be used for manual reset, though normally the cooldown
        expires automatically after 24 hours.
        
        Example:
            >>> sm = StateManager()
            >>> sm.clear_quota_state()  # Removes cooldown
        """
        self.quota_state = {}
        self.quota_state_store.save(self.quota_state)
        self._log("Cleared quota state")

    # -------------------------------------------------------------------------
    # Playlist Sort State Management (Resume Capability)
    # -------------------------------------------------------------------------

    @staticmethod
    def _empty_playlist_sort_state():
        return {'schema_version': 2, 'playlists': {}}

    def _normalize_playlist_sort_state(self, data):
        if not data:
            return self._empty_playlist_sort_state()
        if data.get('schema_version') == 2:
            return data

        playlist_id = data.get('playlist_id')
        if not playlist_id:
            return self._empty_playlist_sort_state()
        now = datetime.now().isoformat()
        last_position = data.get('last_position', -1)
        planned_updates = len(data.get('sorted_items') or [])
        self._log(
            'Legacy playlist sort position was discarded; the next attempt '
            'will rescan YouTube'
        )
        return {
            'schema_version': 2,
            'playlists': {
                playlist_id: {
                    'playlist_title': None,
                    'status': 'interrupted',
                    'reason': 'legacy_resume_discarded',
                    'started_at': now,
                    'updated_at': now,
                    'planned_updates': planned_updates,
                    'accepted_updates': min(
                        planned_updates, max(0, last_position + 1)
                    ),
                    'last_error': (
                        'Legacy positional resume state requires a fresh scan'
                    ),
                }
            },
        }

    def get_playlist_sort_markers(self):
        return {
            playlist_id: dict(marker)
            for playlist_id, marker in self.playlist_sort_state.get(
                'playlists', {}
            ).items()
        }

    def save_playlist_sort_marker(
        self,
        playlist_id,
        playlist_title,
        status,
        reason,
        started_at,
        planned_updates,
        accepted_updates,
        last_error=None,
    ):
        marker = {
            'playlist_title': playlist_title,
            'status': status,
            'reason': reason,
            'started_at': started_at,
            'updated_at': datetime.now().isoformat(),
            'planned_updates': planned_updates,
            'accepted_updates': accepted_updates,
            'last_error': last_error,
        }
        playlists = self.playlist_sort_state.setdefault('playlists', {})
        playlists[playlist_id] = marker
        self.playlist_sort_store.save(self.playlist_sort_state)
        self._log(
            f"Saved diagnostic playlist sort marker for {playlist_id}: "
            f"{status}/{reason}, accepted={accepted_updates}"
        )

    def clear_playlist_sort_marker(self, playlist_id):
        playlists = self.playlist_sort_state.setdefault('playlists', {})
        if playlist_id in playlists:
            del playlists[playlist_id]
            self.playlist_sort_store.save(self.playlist_sort_state)
            self._log(f"Cleared playlist sort marker for {playlist_id}")

    # Compatibility readers remain diagnostic-only; no caller may execute them.
    def get_playlist_sort_state(self, playlist_id):
        return self.get_playlist_sort_markers().get(playlist_id)

    def clear_playlist_sort_state(self):
        self.playlist_sort_state = self._empty_playlist_sort_state()
        self.playlist_sort_store.save(self.playlist_sort_state)
        self._log("Cleared all playlist sort markers")

    # -------------------------------------------------------------------------
    # Utility Methods
    # -------------------------------------------------------------------------
    
    def get_statistics(self):
        """
        Returns statistics about the current state.
        
        Useful for displaying in GUI or logs.
        
        Returns:
            dict: Statistics including upload counts, pending uploads, etc.
            
        Example:
            >>> sm = StateManager()
            >>> stats = sm.get_statistics()
            >>> print(f"Total uploads: {stats['total_uploads']}")
        """
        job_stats = self.upload_job_store.get_statistics()
        phases = job_stats['phases']
        pending_phases = {
            'discovered', 'staging', 'staged', 'uploading', 'remote_accepted',
            'processing', 'playlist_pending', 'archive_pending', 'cleanup_pending',
            'retry_wait',
        }
        cooldown_end = self.get_quota_cooldown_end()
        in_quota_cooldown = bool(cooldown_end and datetime.now() < cooldown_end)

        stats = {
            'total_uploads': job_stats['fingerprints'],
            'pending_uploads': sum(phases.get(phase, 0) for phase in pending_phases),
            'uploading_now': phases.get('uploading', 0),
            'completed_uploads': phases.get('completed', 0),
            'failed_uploads': phases.get('failed', 0) + phases.get('review_required', 0),
            'move_failed_uploads': phases.get('archive_pending', 0),
            'in_quota_cooldown': in_quota_cooldown,
        }
        
        return stats
    
    def export_state_for_backup(self, backup_dir):
        """
        Exports all state files to a backup directory.
        
        Useful for manual backups before major changes.
        
        Args:
            backup_dir (str): Directory to store backup files
            
        Returns:
            bool: True if backup succeeded, False otherwise
        """
        try:
            os.makedirs(backup_dir, exist_ok=True)
            
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            
            # Backup each state file
            files_to_backup = [
                config.UPLOAD_HISTORY_FILE,
                config.UPLOAD_STATE_FILE,
                config.QUOTA_STATE_FILE,
                config.PLAYLIST_SORT_STATE_FILE
            ]
            
            for filename in files_to_backup:
                if os.path.exists(filename):
                    backup_name = f"{filename}.{timestamp}.backup"
                    backup_path = os.path.join(backup_dir, backup_name)
                    shutil.copy2(filename, backup_path)
                    self._log(f"Backed up {filename} to {backup_path}")

            database_backup = os.path.join(
                backup_dir, f"upload_jobs.{timestamp}.sqlite3.backup"
            )
            self.upload_job_store.backup_to(database_backup)
            self._log(f"Backed up upload job database to {database_backup}")
            
            return True

        except Exception as e:
            self._log(f"Error creating backup: {str(e)}")
            return False

    # -------------------------------------------------------------------------
    # User Preferences Management
    # -------------------------------------------------------------------------

    def get_preference(self, key, default=None):
        """
        Gets a user preference value.

        Args:
            key (str): Preference key
            default: Default value if key doesn't exist

        Returns:
            The preference value, or default if not found

        Example:
            >>> sm = StateManager()
            >>> folder = sm.get_preference('last_watch_folder', 'C:/Videos')
        """
        return self.user_preferences.get(key, default)

    def set_preference(self, key, value):
        """
        Sets a user preference and saves to disk.

        Args:
            key (str): Preference key
            value: Preference value

        Example:
            >>> sm = StateManager()
            >>> sm.set_preference('last_watch_folder', 'C:/Videos/Gaming')
        """
        self.user_preferences[key] = value
        self.preferences_store.save(self.user_preferences)
        self._log(f"Saved preference: {key}")

    def get_all_preferences(self):
        """
        Gets all user preferences with defaults applied.

        Returns:
            dict: All preferences with defaults for missing keys
        """
        defaults = {
            'last_watch_folder': '',
            'privacy_setting': config.DEFAULT_PRIVACY_SETTING,
            'playlist_title': 'No Playlist',
            'video_category': config.DEFAULT_VIDEO_CATEGORY,
            'autonomous_mode': config.DEFAULT_AUTONOMOUS_MODE,
            'auto_start_watching': config.DEFAULT_AUTO_START_WATCHING,
            'start_minimized': config.DEFAULT_START_MINIMIZED,
            'notify_when_empty': config.DEFAULT_NOTIFY_WHEN_EMPTY,
            'start_with_windows': False,
            'notify_upload_success': config.DEFAULT_NOTIFY_UPLOAD_SUCCESS,
            'notify_upload_failed': config.DEFAULT_NOTIFY_UPLOAD_FAILED,
            'notify_quota_exceeded': config.DEFAULT_NOTIFY_QUOTA_EXCEEDED,
            'notify_batch_complete': config.DEFAULT_NOTIFY_BATCH_COMPLETE,
            'discord_webhook_url': config.DEFAULT_DISCORD_WEBHOOK_URL,
            'playlist_folder_pairs': {},
            'upload_queue': {'entries': [], 'current_entry_id': None},
        }

        # Merge user preferences with defaults
        prefs = defaults.copy()
        prefs.update(self.user_preferences)
        return prefs

    def get_upload_queue(self):
        return self.get_all_preferences().get(
            'upload_queue', {'entries': [], 'current_entry_id': None}
        )

    def save_upload_queue(self, queue_config):
        self.user_preferences['upload_queue'] = queue_config
        self.preferences_store.save(self.user_preferences)
        self._log("Saved upload queue")

    def save_all_preferences(self, preferences):
        """
        Saves all preferences at once.

        Args:
            preferences (dict): Dictionary of preferences to save

        Example:
            >>> sm = StateManager()
            >>> prefs = {
            ...     'last_watch_folder': 'C:/Videos',
            ...     'autonomous_mode': True
            ... }
            >>> sm.save_all_preferences(prefs)
        """
        self.user_preferences = preferences
        self.preferences_store.save(self.user_preferences)
        self._log("Saved all user preferences")
