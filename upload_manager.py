# =============================================================================
# upload_manager.py - Upload Management Module
# =============================================================================
# Purpose: Durable upload facade, quota management, and playlist operations.
#
# Key Features:
# - Safety-hardened video upload execution with progress tracking
# - Local quota cooldown (24 hours, then hourly rechecks)
# - Automatic playlist addition after upload
# - Safe file handling (uses FileHandler)
# - Duplicate detection (uses StateManager)
# - Restart recovery support
#
# Data Flow:
# 1. Submit the file to UploadExecutor's durable job lifecycle
# 2. Create and verify an immutable staging snapshot
# 3. Upload/resume, verify processing, and verify required playlist membership
# 4. Archive only after completion evidence is durable
# 5. Preserve ambiguous jobs for explicit recovery
# =============================================================================

import json
from datetime import datetime
import config
from utils.logging import LoggerMixin
from utils.upload_utils import UploadOutcome, UploadResult
from services.batch_uploader import BatchUploader
from services.playlist_service import PlaylistService
from services.upload_executor import UploadExecutor


class UploadError(Exception):
    """
    Custom exception for upload failures.
    
    This allows calling code to distinguish between upload errors
    and other types of errors (auth, file I/O, etc.)
    """
    pass


class QuotaExceededError(Exception):
    """
    Custom exception for quota exceeded errors.
    
    This triggers the 24-hour cooldown period.
    """
    pass


class UploadManager(LoggerMixin):
    """
    Manages video uploads to YouTube with quota awareness.
    
    This class handles:
    - Video upload API calls
    - Quota exceeded detection and cooldown
    - Playlist insertion
    - File handling (via FileHandler)
    - State tracking (via StateManager)
    
    Attributes:
        youtube: Authenticated YouTube API client
        file_handler: FileHandler instance for safe file operations
        state_manager: StateManager instance for persistence
        privacy_status: Default privacy setting for uploads
    """
    
    def __init__(self, youtube_client, file_handler, state_manager, logger=None):
        """
        Initialize the UploadManager.

        Args:
            youtube_client: Authenticated YouTube API client (from AuthManager)
            file_handler: FileHandler instance
            state_manager: StateManager instance
            logger (callable, optional): Function to call for logging
        """
        self.youtube = youtube_client
        self.file_handler = file_handler
        self.state_manager = state_manager
        self.logger = logger
        self.batch_uploader = BatchUploader(self, self.file_handler, logger=self._log)
        self.playlist_service = PlaylistService(
            self.youtube,
            self.state_manager,
            logger=self._log,
            quota_recorder=self.record_quota_exceeded,
            upload_error_cls=UploadError
        )

        # Default settings (can be changed via setters)
        self.privacy_status = config.DEFAULT_PRIVACY_SETTING
        self.selected_playlist_id = None
        self.selected_category = config.DEFAULT_VIDEO_CATEGORY

        # Session statistics
        self.session_upload_count = 0

        # Client health tracking (uses config constants for maintainability)
        self.client_created_time = datetime.now()
        self.uploads_since_refresh = 0

        self.upload_executor = None
        if hasattr(self.state_manager, 'create_or_get_upload_job'):
            self.upload_executor = UploadExecutor(
                self,
                self.file_handler,
                self.state_manager,
                logger=self._log,
            )

    def set_logger(self, logger):
        """
        Update the logger callback.

        This allows changing the logger after initialization,
        e.g., to switch from startup logging to GUI logging.

        Args:
            logger (callable): Function to call for logging messages
        """
        self.logger = logger
        self.playlist_service.set_logger(self._log)
        if self.upload_executor:
            self.upload_executor.set_logger(self._log)

    def _is_transient_network_error(self, error):
        """
        Detects if an error is a transient network issue requiring immediate retry.

        Transient errors are temporary network problems (not server issues):
        - WinError 10053: Connection reset by peer (common with VPN IP changes)
        - Connection timeouts
        - Broken pipe
        - Connection refused / aborted
        - Network unreachable

        These should be retried immediately with a short delay, not exponential backoff,
        because they indicate a temporary network state change that recovers quickly.

        Args:
            error: Exception to check

        Returns:
            bool: True if error appears to be transient network-related
        """
        # Convert error to lowercase strings for case-insensitive matching
        error_str = str(error).lower()
        error_repr = repr(error).lower()

        # List of indicators for transient network errors
        # Each string is checked against both str() and repr() representations
        transient_indicators = [
            'winerror 10053',           # Windows: Connection reset by peer
            'connection reset',          # Generic: Connection reset
            'broken pipe',               # Generic: Broken pipe
            'connection aborted',        # Generic: Connection aborted
            'connection refused',        # Generic: Connection refused
            'econnreset',                # Unix: Connection reset
            'econnaborted',              # Unix: Connection aborted
            'epipe',                     # Unix: Broken pipe
            'timeout',                   # Generic: Timeout
            'temporarily unavailable',   # Generic: Temporary issue
            'network unreachable',       # Generic: Network unreachable
        ]

        # Check if any indicator is found in the error message
        for indicator in transient_indicators:
            if indicator in error_str or indicator in error_repr:
                return True

        return False

    def _client_needs_refresh(self):
        """
        Checks if the YouTube API client should be refreshed due to age or usage.

        Refresh is triggered by:
        - Client age exceeding config.CLIENT_REFRESH_INTERVAL_SECONDS (default 30 minutes)
        - Upload count exceeding config.CLIENT_REFRESH_UPLOAD_INTERVAL (default 50 uploads)

        Returns:
            bool: True if client should be refreshed
        """
        # Check if client has exceeded time limit
        client_age = (datetime.now() - self.client_created_time).total_seconds()
        if client_age > config.CLIENT_REFRESH_INTERVAL_SECONDS:
            return True

        # Check if client has exceeded upload limit
        if self.uploads_since_refresh >= config.CLIENT_REFRESH_UPLOAD_INTERVAL:
            return True

        return False

    def needs_client_refresh(self):
        """
        Public wrapper for client refresh checks.

        Returns:
            bool: True if client should be refreshed
        """
        return self._client_needs_refresh()

    def is_transient_network_error(self, error):
        """
        Public wrapper for transient network error classification.

        This lets lightweight API operations reuse the same stale-connection
        detection as uploads without duplicating string matching rules.
        """
        return self._is_transient_network_error(error)

    def set_youtube_client(self, youtube_client):
        """
        Updates the YouTube API client and resets health tracking.

        This is called when the auth manager has created a fresh client,
        typically during periodic refresh or after a network issue.

        Args:
            youtube_client: New authenticated YouTube API client
        """
        self.youtube = youtube_client
        self.playlist_service.set_youtube_client(youtube_client)
        if self.upload_executor:
            self.upload_executor.set_youtube_client(youtube_client)
        self.client_created_time = datetime.now()
        self.uploads_since_refresh = 0
        self._log("YouTube API client refreshed")
    
    # -------------------------------------------------------------------------
    # Settings Management
    # -------------------------------------------------------------------------
    
    def set_privacy(self, privacy_status):
        """
        Sets the privacy status for future uploads.
        
        Args:
            privacy_status (str): One of: 'public', 'unlisted', 'private'
            
        Raises:
            ValueError: If privacy_status is invalid
        """
        if privacy_status not in config.PRIVACY_SETTINGS:
            raise ValueError(f"Invalid privacy status: {privacy_status}")
        
        self.privacy_status = privacy_status
        self._log(f"Privacy setting changed to: {privacy_status}")
    
    def set_playlist(self, playlist_id):
        """
        Sets the playlist for future uploads.

        Args:
            playlist_id (str or None): Playlist ID, or None for no playlist
        """
        self.selected_playlist_id = playlist_id

        if playlist_id:
            self._log(f"Playlist set to ID: {playlist_id}")
        else:
            self._log("Playlist set to: No Playlist")

    def set_category(self, category_name):
        """
        Sets the video category for future uploads.

        Args:
            category_name (str): Category name (e.g., "Gaming", "Education")

        Raises:
            ValueError: If category_name is not valid
        """
        if category_name not in config.VIDEO_CATEGORIES:
            raise ValueError(f"Invalid video category: {category_name}")

        self.selected_category = category_name
        self._log(f"Video category set to: {category_name}")
    
    # -------------------------------------------------------------------------
    # Quota Cooldown Management
    # -------------------------------------------------------------------------
    
    def is_in_cooldown(self):
        """
        Checks if the app's local quota cooldown is active.

        Returns:
            bool: True if in cooldown, False otherwise
        """
        cooldown_end = self.state_manager.get_quota_cooldown_end()
        return bool(cooldown_end and datetime.now() < cooldown_end)

    def get_cooldown_end_time(self):
        """
        Returns when the current or most recent cooldown ends.

        The first quota hit waits 24 hours (+ buffer); a retry that hits the
        quota again waits ``QUOTA_RECHECK_INTERVAL_MINUTES`` more.

        Returns:
            datetime: When cooldown ends, or None if quota was never hit
        """
        return self.state_manager.get_quota_cooldown_end()

    def record_quota_exceeded(self, reason=None):
        """
        Records that quota was just exceeded.
        
        This starts the app's local cooldown period. Automatic queue dispatch
        and background recovery honor it; explicit manual attempts and Force
        Check can still call the API.
        """
        self.state_manager.record_quota_hit(reason=reason)
        self._log(config.INFO_QUOTA_EXCEEDED)

    def _classify_quota_error(self, error):
        """
        Returns quota-like error metadata for a YouTube HttpError.
        """
        raw_content = error.content if hasattr(error, 'content') else str(error)
        if isinstance(raw_content, bytes):
            error_content = raw_content.decode('utf-8', errors='replace')
        else:
            error_content = str(raw_content)

        details = {
            'reason': None,
            'domain': None,
            'code': None,
            'message': None,
        }

        try:
            parsed = json.loads(error_content)
            error_payload = parsed.get('error', {})
            details['code'] = error_payload.get('code')
            details['message'] = error_payload.get('message')
            errors = error_payload.get('errors') or []
            if errors:
                details['reason'] = errors[0].get('reason')
                details['domain'] = errors[0].get('domain')
                details['message'] = errors[0].get('message') or details['message']
        except Exception:
            pass

        if 'uploadLimitExceeded' in error_content:
            details['reason'] = details['reason'] or 'uploadLimitExceeded'
            return 'uploadLimitExceeded', error_content, details
        if 'quotaExceeded' in error_content:
            details['reason'] = details['reason'] or 'quotaExceeded'
            return 'quotaExceeded', error_content, details

        error_content_lower = error_content.lower()
        if (
            details['reason'] == 'rateLimitExceeded'
            and 'video uploads' in error_content_lower
            and 'per day' in error_content_lower
        ):
            return 'dailyUploadLimitExceeded', error_content, details

        return None, error_content, details

    # -------------------------------------------------------------------------
    # Video Upload (Core Functionality)
    # -------------------------------------------------------------------------
    
    def upload_video(
        self,
        filepath,
        progress_callback=None,
        origin='manual',
        upload_settings=None,
        phase_callback=None,
    ):
        """Runs a file through the durable executor when safety state is available."""
        if self.upload_executor:
            return self.upload_executor.submit_and_wait(
                filepath,
                progress_callback=progress_callback,
                origin=origin,
                upload_settings=upload_settings,
                phase_callback=phase_callback,
            )
        return UploadResult(
            False,
            'Durable upload safety state is unavailable; upload was not started.',
            None,
            UploadOutcome.REVIEW_REQUIRED,
            phase='review_required',
        )

    def start_upload_recovery(self):
        if self.upload_executor:
            self.upload_executor.start_recovery()

    def stop_upload_executor(self):
        if self.upload_executor:
            self.upload_executor.stop()

    def reset_upload_executor_stop(self):
        if self.upload_executor:
            self.upload_executor.reset_stop()

    def join_upload_executor(self, timeout=None):
        if self.upload_executor:
            return self.upload_executor.join(timeout)
        return True

    def get_upload_recovery_jobs(self):
        return self.upload_executor.get_recovery_jobs() if self.upload_executor else []

    def reconcile_upload_with_video(self, job_id, video_id):
        if not self.upload_executor:
            raise UploadError('Durable upload recovery is unavailable')
        self.upload_executor.reconcile_with_video(job_id, video_id)

    def retry_upload_after_confirmation(self, job_id):
        if not self.upload_executor:
            raise UploadError('Durable upload recovery is unavailable')
        self.upload_executor.retry_upload_after_confirmation(job_id)

    def retry_upload_workflow(self, job_id):
        if not self.upload_executor:
            raise UploadError('Durable upload recovery is unavailable')
        self.upload_executor.retry_workflow(job_id)

    def retry_upload_staging(self, job_id):
        if not self.upload_executor:
            raise UploadError('Durable upload recovery is unavailable')
        self.upload_executor.retry_staging(job_id)

    def abandon_upload_job(self, job_id):
        if not self.upload_executor:
            raise UploadError('Durable upload recovery is unavailable')
        self.upload_executor.abandon(job_id)

    # -------------------------------------------------------------------------
    # Playlist Operations
    # -------------------------------------------------------------------------

    def create_playlist(self, title, privacy_status):
        """
        Creates a new YouTube playlist.

        Args:
            title (str): Playlist title
            privacy_status (str): Playlist privacy status

        Returns:
            tuple: (success: bool, message: str, playlist_id: str or None)
        """
        return self.playlist_service.create_playlist(title, privacy_status)

    def sort_playlist_alphabetically(self, playlist_id, progress_callback=None):
        """Sorts a playlist using the documented tuple-returning API."""
        return self.playlist_service.sort_playlist_alphabetically(
            playlist_id,
            progress_callback=progress_callback,
        )

    def sort_playlist_with_verification(
        self,
        playlist_id,
        playlist_title=None,
        confirm_callback=None,
        progress_callback=None,
        should_stop=None,
    ):
        """Runs a fresh minimum-move sort with final remote verification."""
        return self.playlist_service.sort_playlist_with_verification(
            playlist_id,
            playlist_title=playlist_title,
            confirm_callback=confirm_callback,
            progress_callback=progress_callback,
            should_stop=should_stop,
        )
    # -------------------------------------------------------------------------
    # Session Statistics
    # -------------------------------------------------------------------------
    
    def get_session_stats(self):
        """
        Returns statistics for the current session.
        
        Returns:
            dict: Session statistics
        """
        return {
            'uploads_this_session': self.session_upload_count,
            'total_uploads_all_time': self.state_manager.get_upload_count(),
            'privacy_setting': self.privacy_status,
            'playlist_selected': bool(self.selected_playlist_id),
            'in_cooldown': self.is_in_cooldown()
        }
