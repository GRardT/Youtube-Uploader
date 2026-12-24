"""Serialized, restart-safe upload lifecycle execution."""

import os
import stat
import threading
from datetime import datetime, timedelta

import config
from googleapiclient.errors import HttpError

from services.upload_lease import UploadLeaseCoordinator
from services.upload_recovery import UploadRecoveryRunner
from services.resumable_upload import AmbiguousUploadError, ResumableUploadAdapter
from services.upload_workflow import UploadWorkflowService
from utils.config_utils import format_file_size
from utils.upload_utils import (
    STOP_FOLDER,
    STOP_QUEUE,
    CallbackExecutionError,
    UploadOutcome,
    UploadResult,
)
from utils.youtube_api import is_service_unavailable_error


# Review reasons are persisted in `upload_jobs.last_error`, and saved jobs are
# matched against this exact text, so rewording one requires migrating rows.
STALE_MARKER_REVIEW = 'Ready marker predates the source file'
UNSETTLED_SOURCE_REVIEW = (
    'Watched source is not old enough and has no current ready marker'
)
WATCH_READINESS_REVIEW_REASONS = frozenset({
    'Ready marker is missing',  # Written only by earlier versions.
    STALE_MARKER_REVIEW,
    UNSETTLED_SOURCE_REVIEW,
})


class UploadExecutor:
    """Serializes upload jobs, including recovery, to a safe next state."""

    OTHER_PROCESS_MESSAGE = 'Upload job is active in another application process.'
    # Phases whose next step can send media to YouTube.
    MEDIA_TRANSFER_PHASES = frozenset(
        {'discovered', 'staging', 'staged', 'uploading', 'retry_wait'}
    )

    def __init__(
        self,
        upload_manager,
        file_handler,
        state_manager,
        logger=None,
        session_adapter=None,
        workflow_service=None,
        sleep=None,
    ):
        self.upload_manager = upload_manager
        self.file_handler = file_handler
        self.state_manager = state_manager
        self.logger = logger
        self.session_adapter = session_adapter or ResumableUploadAdapter(
            upload_manager.youtube, logger=self._log
        )
        self.workflow = workflow_service or UploadWorkflowService(
            upload_manager.youtube,
            upload_manager.playlist_service,
            logger=self._log,
        )
        self._sleep = sleep
        self._execution_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._lease_coordinator = UploadLeaseCoordinator(
            state_manager,
            logger=self._log,
        )
        self._active_lease = None
        self._phase_callback = None
        self._recovery_runner = UploadRecoveryRunner(
            get_recoverable_jobs=lambda: (
                self.state_manager.get_recoverable_upload_jobs()
            ),
            get_job=self.state_manager.get_upload_job,
            process_job=lambda job_id: self._process_job(job_id),
            is_in_cooldown=lambda: self.upload_manager.is_in_cooldown(),
            get_cooldown_end_time=lambda: (
                self.upload_manager.get_cooldown_end_time()
            ),
            stop_event=self._stop_event,
            execution_lock=self._execution_lock,
            logger=self._log,
        )

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def set_logger(self, logger):
        self.logger = logger
        self.session_adapter.logger = self._log
        self.workflow.logger = self._log

    def set_youtube_client(self, youtube):
        self.session_adapter.youtube = youtube
        self.workflow.youtube = youtube
        self.workflow.playlist_service.set_youtube_client(youtube)

    def stop(self):
        self._recovery_runner.stop()

    def reset_stop(self):
        self._recovery_runner.reset_stop()

    def start_recovery(self):
        self._recovery_runner.start()

    def join(self, timeout=None):
        return self._recovery_runner.join(timeout)

    def submit_and_wait(
        self,
        filepath,
        progress_callback=None,
        origin='manual',
        upload_settings=None,
        phase_callback=None,
    ):
        filepath = os.path.abspath(filepath)
        marker_path = filepath + config.READY_MARKER_SUFFIX if origin == 'watch' else None
        upload_settings = upload_settings or {}
        ignore_cooldown = bool(upload_settings.get('ignore_cooldown'))
        job, _ = self.state_manager.create_or_get_upload_job(
            filepath,
            origin=origin,
            marker_path=marker_path,
            privacy_status=upload_settings.get('privacy_status', self.upload_manager.privacy_status),
            playlist_id=upload_settings.get('playlist_id', self.upload_manager.selected_playlist_id),
            category=upload_settings.get('category', self.upload_manager.selected_category),
        )

        # Finish this file before returning: while YouTube processing is
        # pending, wait for the persisted next check outside the execution
        # lock so manual uploads and recovery are never blocked by the wait.
        # A video still processing after the wait limit is left for later.
        while True:
            with self._execution_lock:
                if origin == 'watch' and not ignore_cooldown:
                    held = self._hold_transfer_for_cooldown(job['job_id'])
                    if held:
                        return held
                previous_phase_callback = self._phase_callback
                self._phase_callback = phase_callback
                try:
                    result = self._process_job(
                        job['job_id'],
                        progress_callback,
                        ignore_cooldown=ignore_cooldown,
                    )
                finally:
                    self._phase_callback = previous_phase_callback
            if not self._is_processing_pending(result):
                return result
            if not self._wait_for_processing_check(job['job_id']):
                return result

    def _hold_transfer_for_cooldown(self, job_id):
        """Rechecks the cooldown once this submission holds the lock.

        The queue checks the cooldown before submitting, but background
        recovery can hit the quota while this submission waits for the lock.
        Only media transfer waits; processing, playlist, and archive steps
        for an already uploaded video carry on.
        """
        job = self.state_manager.get_upload_job(job_id)
        if (
            not job
            or job['phase'] not in self.MEDIA_TRANSFER_PHASES
            or not self.upload_manager.is_in_cooldown()
        ):
            return None
        return UploadResult(
            False,
            'Upload deferred: quota/upload-limit cooldown is active.',
            job.get('video_id'),
            UploadOutcome.QUOTA_STOP,
            job_id=job_id,
            phase=job['phase'],
        )

    def _is_processing_pending(self, result):
        return (
            result.outcome == UploadOutcome.RETRY_SCHEDULED
            and result.phase == 'processing'
            and result.message != self.OTHER_PROCESS_MESSAGE
            and not result.processing_overdue
        )

    def _wait_for_processing_check(self, job_id):
        """Waits until the job's scheduled processing check; False if stopped."""
        job = self.state_manager.get_upload_job(job_id)
        seconds = 0
        if job and job.get('next_action_at'):
            try:
                seconds = max(0, (
                    datetime.fromisoformat(job['next_action_at']) - datetime.now()
                ).total_seconds())
            except (TypeError, ValueError):
                seconds = 0
        if self._sleep:
            self._sleep(seconds)
            return not self._should_stop()
        return self._interruptible_sleep(seconds)

    def get_recovery_jobs(self):
        return self.state_manager.get_upload_recovery_jobs()

    def reconcile_with_video(self, job_id, video_id):
        if not video_id or not video_id.strip():
            raise ValueError('A YouTube video ID is required')
        job = self.state_manager.get_upload_job(job_id)
        if not job or job['phase'] not in {'review_required', 'failed'}:
            raise ValueError('Only intervention-required jobs can be reconciled')
        self._transition(
            job_id,
            'remote_accepted',
            'Operator supplied a video ID for remote reconciliation',
            video_id=video_id.strip(),
            attempt_count=0,
            remote_check_failures=0,
            next_action_at=None,
            last_error=None,
            require_active_lease=False,
        )
        self.start_recovery()

    def retry_upload_after_confirmation(self, job_id):
        job = self.state_manager.get_upload_job(job_id)
        if not job or job['phase'] not in {'review_required', 'failed'}:
            raise ValueError('Only intervention-required jobs can be retried')
        if not job.get('staging_path') or not os.path.isfile(job['staging_path']):
            raise ValueError('The verified staging snapshot is unavailable')
        hashes = self.file_handler.compute_file_hashes(job['staging_path'])
        if not hashes or hashes['sha256'] != job.get('sha256'):
            raise ValueError('The staging snapshot no longer matches the durable hash')
        self._transition(
            job_id,
            'staged',
            'Operator confirmed no matching remote upload exists',
            resumable_uri=None,
            video_id=None,
            playlist_item_id=None,
            archive_path=None,
            source_claim_path=None,
            attempt_count=0,
            remote_check_failures=0,
            next_action_at=None,
            last_error=None,
            require_active_lease=False,
        )
        self.start_recovery()

    def retry_staging(self, job_id):
        """Retry a local preparation failure only when no upload was attempted."""
        job = self.state_manager.get_upload_job(job_id)
        if not job or job['phase'] not in {'review_required', 'failed'}:
            raise ValueError('Only intervention-required jobs can retry local staging')
        events = self.state_manager.get_upload_job_events(job_id)
        local_phases = {'discovered', 'staging', 'review_required', 'failed'}
        if (
            not events
            or not any(event['phase'] == 'staging' for event in events)
            or any(event['phase'] not in local_phases for event in events)
            or any(job.get(field) for field in (
                'sha256', 'md5', 'resumable_uri', 'video_id', 'archive_path',
                'source_claim_path',
            ))
        ):
            raise ValueError(
                'This job may have reached YouTube. Use remote reconciliation '
                'or Confirm New Upload instead.'
            )
        if not os.path.isfile(job['source_path']):
            raise ValueError('The original source file is unavailable')
        self._transition(
            job_id,
            'staging',
            'Operator requested local staging retry; no upload was previously attempted',
            expected_phases={'review_required', 'failed'},
            attempt_count=0,
            next_action_at=None,
            last_error=None,
            require_active_lease=False,
        )
        self.start_recovery()

    def retry_workflow(self, job_id):
        job = self.state_manager.get_upload_job(job_id)
        if not job or job['phase'] not in {'review_required', 'failed'}:
            raise ValueError('Only intervention-required jobs can retry workflow steps')
        if not job.get('video_id'):
            raise ValueError('No durable video ID is available for workflow retry')
        self._transition(
            job_id,
            'remote_accepted',
            'Operator requested remote workflow reconciliation',
            attempt_count=0,
            remote_check_failures=0,
            next_action_at=None,
            last_error=None,
            require_active_lease=False,
        )
        self.start_recovery()

    def abandon(self, job_id):
        job = self.state_manager.get_upload_job(job_id)
        if not job or job['phase'] not in {'review_required', 'failed'}:
            raise ValueError('Only intervention-required jobs can be abandoned')
        self._transition(
            job_id,
            'abandoned',
            'Operator abandoned the job; all remaining files were preserved',
            next_action_at=None,
            require_active_lease=False,
        )

    def _transition(
        self, job_id, phase, message=None, require_active_lease=True, **updates
    ):
        self._log(f"Upload job {job_id}: {phase}: {message or ''}".rstrip())
        job = self.state_manager.transition_upload_job(
            job_id,
            phase,
            message=message,
            lease_owner=(
                self._active_lease.owner_id
                if require_active_lease and self._active_lease is not None
                else None
            ),
            **updates,
        )
        if self._phase_callback:
            try:
                self._phase_callback(phase, message, job)
            except CallbackExecutionError:
                raise
            except Exception as error:
                self._log(f"WARNING: Upload phase callback failed: {error}")
        return job

    def _review(self, job, message):
        self._transition(
            job['job_id'],
            'review_required',
            message,
            last_error=message,
            next_action_at=None,
        )
        return UploadResult(
            False,
            f"Upload requires review: {message}",
            job.get('video_id'),
            UploadOutcome.REVIEW_REQUIRED,
            job_id=job['job_id'],
            phase='review_required',
        )

    def _failed(self, job, message):
        self._transition(job['job_id'], 'failed', message, last_error=message)
        return UploadResult(
            False,
            message,
            job.get('video_id'),
            UploadOutcome.FAILED,
            job_id=job['job_id'],
            phase='failed',
        )

    def _interruptible_sleep(self, seconds):
        remaining = max(0, seconds)
        while remaining > 0:
            interval = min(1, remaining)
            if self._stop_event.wait(interval):
                return False
            if self._active_lease and self._active_lease.is_lost():
                return False
            remaining -= interval
        return not self._should_stop()

    def _should_stop(self):
        return self._stop_event.is_set() or bool(
            self._active_lease and self._active_lease.is_lost()
        )

    def _renew_active_lease(self, job_id):
        active_lease = self._active_lease
        if active_lease is None or active_lease.job_id != job_id:
            self._log(f"Upload job {job_id}: side effect blocked after lease loss")
            return False
        return active_lease.renew()

    @staticmethod
    def _lease_lost_result(job, action):
        return UploadResult(
            False,
            f'{action} paused because the durable execution lease was lost.',
            job.get('video_id'),
            UploadOutcome.RETRY_SCHEDULED,
            job_id=job['job_id'],
            phase=job.get('phase'),
        )

    @staticmethod
    def _file_too_large_message(source_path, source_size):
        return (
            f"File too large: {os.path.basename(source_path)} "
            f"({format_file_size(source_size)}) exceeds YouTube's "
            f"{format_file_size(config.MAX_FILE_SIZE_BYTES)} limit"
        )

    @staticmethod
    def _ready_marker_is_current(source_path, marker_path):
        """A marker is current when it was written at or after the source."""
        return os.stat(marker_path).st_mtime_ns >= os.stat(source_path).st_mtime_ns

    def _discard_staging_snapshot(self, staging_path, context):
        try:
            os.chmod(staging_path, stat.S_IWRITE)
            os.remove(staging_path)
            os.rmdir(os.path.dirname(staging_path))
        except OSError as error:
            self._log(
                f'WARNING: Could not remove {context} staging snapshot: {error}'
            )

    def _claim_and_stage(self, job):
        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Intake and staging')
        source_path = job['source_path']
        if not os.path.isfile(source_path):
            if not os.path.isdir(os.path.dirname(source_path)):
                return self._defer_staging(
                    job, 'Watch folder is unavailable', stop_folder=True
                )
            return self._review(job, 'Source file is missing before staging')

        source_size = os.path.getsize(source_path)
        if source_size > config.MAX_FILE_SIZE_BYTES:
            return self._failed(
                job,
                self._file_too_large_message(source_path, source_size),
            )

        if job['origin'] == 'watch':
            marker_path = job['marker_path'] or source_path + config.READY_MARKER_SUFFIX
            claimed_path = (
                job.get('claimed_marker_path')
                or f"{marker_path}{config.CLAIMED_MARKER_TOKEN}{job['job_id']}"
            )
            marker_exists = os.path.isfile(marker_path)
            if os.path.exists(claimed_path):
                job = self._transition(
                    job['job_id'],
                    'staging',
                    'Ready marker already claimed',
                    claimed_marker_path=claimed_path,
                )
            elif marker_exists and self._ready_marker_is_current(
                source_path, marker_path
            ):
                os.replace(marker_path, claimed_path)
                job = self._transition(
                    job['job_id'],
                    'staging',
                    'Ready marker claimed',
                    claimed_marker_path=claimed_path,
                )
            elif self.file_handler.is_watch_file_settled(source_path):
                job = self._transition(
                    job['job_id'],
                    'staging',
                    'Stale ready marker ignored; watched source accepted after stable file-age check'
                    if marker_exists
                    else 'Watched source accepted after stable file-age check',
                )
            else:
                return self._review(
                    job,
                    STALE_MARKER_REVIEW if marker_exists else UNSETTLED_SOURCE_REVIEW,
                )
        elif job['phase'] == 'discovered':
            job = self._transition(job['job_id'], 'staging', 'Manual source accepted')

        staging_path = job.get('staging_path')
        if not staging_path:
            staging_path = os.path.join(
                os.path.dirname(source_path),
                config.STAGING_FOLDER_NAME,
                job['job_id'],
                os.path.basename(source_path),
            )
            job = self._transition(
                job['job_id'], 'staging', 'Staging destination reserved',
                staging_path=staging_path,
            )

        result = self.file_handler.create_verified_staging_copy(
            source_path, staging_path
        )
        if not result.success:
            if not result.retryable:
                return self._review(job, result.message)
            return self._defer_staging(
                job,
                result.message,
                stop_folder=(
                    result.insufficient_space
                    or not os.path.isdir(os.path.dirname(source_path))
                ),
            )

        if result.size > config.MAX_FILE_SIZE_BYTES:
            self._discard_staging_snapshot(result.staging_path, 'oversized')
            return self._failed(
                job,
                self._file_too_large_message(source_path, result.size),
            )

        job = self._transition(
            job['job_id'],
            'staged',
            'Immutable staging snapshot verified',
            staging_path=result.staging_path,
            sha256=result.sha256,
            md5=result.md5,
            source_size=result.size,
            source_mtime_ns=result.mtime_ns,
            attempt_count=0,
            next_action_at=None,
            last_error=None,
        )

        fingerprint = self.state_manager.find_upload_fingerprint(
            result.sha256, result.md5
        )
        if fingerprint and fingerprint.get('sha256') != result.sha256:
            return self._review(
                job,
                'Legacy or conflicting MD5 history match cannot prove an exact '
                'SHA-256 duplicate; operator reconciliation is required',
            )

        if fingerprint:
            self._transition(
                job['job_id'],
                'duplicate',
                'Verified file fingerprint was already completed',
            )
            self._discard_staging_snapshot(staging_path, 'duplicate')
            claimed_marker = job.get('claimed_marker_path')
            try:
                if claimed_marker and os.path.exists(claimed_marker):
                    os.remove(claimed_marker)
            except OSError as error:
                self._log(
                    f'WARNING: Could not remove duplicate ready marker: {error}'
                )
            return UploadResult(
                False,
                config.INFO_ALREADY_UPLOADED.format(filename=os.path.basename(source_path)),
                None,
                UploadOutcome.DUPLICATE,
                job_id=job['job_id'],
                phase='duplicate',
            )

        return None

    def _defer_staging(self, job, message, stop_folder=False):
        """Schedules another local preparation attempt; never needs review.

        Nothing was uploaded yet, so retrying is always safe. A full or
        missing drive is retried at a fixed interval because it is not this
        file's fault; copy failures back off so that one unreadable file is
        not copied over and over.
        """
        attempts = job.get('attempt_count') or 0
        delay = config.INITIAL_RETRY_DELAY_SECONDS
        if not stop_folder:
            delay = min(delay * (2 ** attempts), config.MAX_RETRY_DELAY_SECONDS)
            attempts += 1
        self._transition(
            job['job_id'],
            'staging',
            f'Local preparation will be retried: {message}',
            attempt_count=attempts,
            next_action_at=(datetime.now() + timedelta(seconds=delay)).isoformat(),
            last_error=message,
        )
        return UploadResult(
            False,
            f'Local preparation retry scheduled: {message}',
            None,
            UploadOutcome.RETRY_SCHEDULED,
            job_id=job['job_id'],
            phase='staging',
            stop_scope=STOP_FOLDER if stop_folder else None,
        )

    def _upload_staged(self, job, progress_callback):
        staged_before = self.file_handler.compute_file_hashes(job['staging_path'])
        if not staged_before or staged_before['sha256'] != job.get('sha256'):
            return self._review(job, 'Staging snapshot changed before upload')

        category_id = config.VIDEO_CATEGORIES.get(job.get('category'), '22')
        body = {
            'snippet': {
                'title': os.path.splitext(os.path.basename(job['source_path']))[0],
                'description': '',
                'tags': [],
                'categoryId': category_id,
            },
            'status': {'privacyStatus': job.get('privacy_status') or 'private'},
        }
        job = self._transition(job['job_id'], 'uploading', 'Uploading staged snapshot')
        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Upload')

        def persist_session_uri(uri):
            self._transition(
                job['job_id'],
                'uploading',
                'Resumable session URI persisted before media transfer',
                resumable_uri=uri,
            )

        try:
            video_id = self.session_adapter.upload(
                job['staging_path'],
                body,
                job.get('resumable_uri'),
                persist_session_uri,
                progress_callback=progress_callback,
                should_stop=self._should_stop,
            )
        except CallbackExecutionError:
            raise
        except InterruptedError:
            self._transition(
                job['job_id'],
                'retry_wait',
                'Upload paused for shutdown; persisted session will resume',
                next_action_at=datetime.now().isoformat(),
            )
            return UploadResult(
                False,
                'Upload paused safely and will resume from its persisted session.',
                None,
                UploadOutcome.RETRY_SCHEDULED,
                job_id=job['job_id'],
                phase='retry_wait',
            )
        except AmbiguousUploadError as error:
            return self._review(job, str(error))
        except HttpError as error:
            quota_type, _, _ = self.upload_manager._classify_quota_error(error)
            if quota_type:
                self.upload_manager.record_quota_exceeded(quota_type)
            return self._schedule_upload_retry(
                job,
                str(error),
                quota_type is not None,
                service_unavailable=is_service_unavailable_error(error),
            )
        except Exception as error:
            return self._schedule_upload_retry(
                job,
                str(error),
                False,
                service_unavailable=is_service_unavailable_error(error),
            )

        self._transition(
            job['job_id'],
            'remote_accepted',
            'YouTube returned a video ID',
            video_id=video_id,
            attempt_count=0,
            remote_check_failures=0,
            next_action_at=None,
            last_error=None,
        )
        staged_after = self.file_handler.compute_file_hashes(job['staging_path'])
        if not staged_after or staged_after['sha256'] != job.get('sha256'):
            accepted = self.state_manager.get_upload_job(job['job_id'])
            return self._review(
                accepted,
                'Staging snapshot changed during upload; remote bytes are not trusted',
            )
        return None

    def _schedule_upload_retry(
        self, job, message, quota_stop, service_unavailable=False
    ):
        current = self.state_manager.get_upload_job(job['job_id'])
        if quota_stop:
            # A quota stop says nothing about the upload session, so it does
            # not use up an attempt; the job waits out the local cooldown.
            attempts = current.get('attempt_count') or 0
            next_action = (
                self.upload_manager.get_cooldown_end_time()
                or datetime.now() + timedelta(hours=config.QUOTA_COOLDOWN_HOURS)
            )
        elif service_unavailable:
            # An outage or sign-in problem would fail every other file too, so
            # it does not use up an attempt and the queue pass stops. The
            # interval stays fixed so few files are staged during an outage.
            attempts = current.get('attempt_count') or 0
            next_action = datetime.now() + timedelta(
                seconds=config.INITIAL_RETRY_DELAY_SECONDS
            )
        else:
            attempts = (current.get('attempt_count') or 0) + 1
            if attempts >= config.MAX_UPLOAD_RETRY_ATTEMPTS:
                return self._review(
                    current,
                    f"Persisted upload session could not be reconciled after {attempts} attempts: {message}",
                )
            delay = min(
                config.INITIAL_RETRY_DELAY_SECONDS * (2 ** (attempts - 1)),
                config.MAX_RETRY_DELAY_SECONDS,
            )
            next_action = datetime.now() + timedelta(seconds=delay)
        self._transition(
            current['job_id'],
            'retry_wait',
            'Retrying the same persisted resumable session',
            attempt_count=attempts,
            next_action_at=next_action.isoformat(),
            last_error=message,
        )
        outcome = UploadOutcome.QUOTA_STOP if quota_stop else UploadOutcome.RETRY_SCHEDULED
        if quota_stop:
            result_message = 'Upload retry scheduled after quota/upload-limit reset.'
        elif service_unavailable:
            result_message = f'YouTube is unavailable; upload retry scheduled: {message}'
        else:
            result_message = 'Retry scheduled for the same persisted upload session.'
        return UploadResult(
            False,
            result_message,
            current.get('video_id'),
            outcome,
            job_id=current['job_id'],
            phase='retry_wait',
            stop_scope=STOP_QUEUE if service_unavailable and not quota_stop else None,
        )

    def _processing_pending_result(self, job, next_action, message):
        """Reports a pending check, overdue once it falls past the wait limit."""
        accepted_at = max(
            (
                event['created_at']
                for event in self.state_manager.get_upload_job_events(job['job_id'])
                if event['phase'] == 'remote_accepted'
            ),
            default=job['created_at'],
        )
        overdue = next_action >= datetime.fromisoformat(accepted_at) + timedelta(
            seconds=config.PROCESSING_WAIT_LIMIT_SECONDS
        )
        if overdue:
            message = (
                'YouTube is still processing this video past the wait limit; '
                'moving on and checking it again later.'
            )
        return UploadResult(
            False,
            message,
            job.get('video_id'),
            UploadOutcome.RETRY_SCHEDULED,
            job_id=job['job_id'],
            phase='processing',
            processing_overdue=overdue,
        )

    def _quota_wait(self, job, phase, message, result_message, quota_type, error):
        """Records a quota hit on an uploaded video and waits it out.

        Like an upload quota stop, it does not use up an attempt, so the clip
        never reaches review.
        """
        self.upload_manager.record_quota_exceeded(quota_type)
        next_action = (
            self.upload_manager.get_cooldown_end_time()
            or datetime.now() + timedelta(hours=config.QUOTA_COOLDOWN_HOURS)
        )
        self._transition(
            job['job_id'],
            phase,
            message,
            next_action_at=next_action.isoformat(),
            last_error=str(error),
        )
        return UploadResult(
            False,
            result_message,
            job.get('video_id'),
            UploadOutcome.QUOTA_STOP,
            job_id=job['job_id'],
            phase=phase,
        )

    @staticmethod
    def _doubled_delay(job, initial, maximum):
        """Doubles the delay the job last waited, starting from ``initial``."""
        try:
            previous = (
                datetime.fromisoformat(job['next_action_at'])
                - datetime.fromisoformat(job['updated_at'])
            ).total_seconds()
        except (KeyError, TypeError, ValueError):
            return initial
        return min(max(initial, previous * 2), maximum)

    def _quota_type(self, error):
        if not isinstance(error, HttpError):
            return None
        return self.upload_manager._classify_quota_error(error)[0]

    def _wait_for_processing(self, job, ignore_cooldown=False):
        if job['phase'] == 'remote_accepted':
            job = self._transition(
                job['job_id'], 'processing', 'Waiting for YouTube processing'
            )

        next_action = job.get('next_action_at')
        if next_action and not ignore_cooldown:
            next_action_time = datetime.fromisoformat(next_action)
            if next_action_time > datetime.now():
                return self._processing_pending_result(
                    job,
                    next_action_time,
                    'YouTube processing check remains safely scheduled.',
                )
        delay = self._doubled_delay(
            job,
            config.PROCESSING_POLL_INITIAL_SECONDS,
            config.PROCESSING_POLL_MAX_SECONDS,
        )

        try:
            state, message = self.workflow.get_processing_state(job['video_id'])
        except Exception as error:
            quota_type = self._quota_type(error)
            if quota_type:
                return self._quota_wait(
                    job,
                    'processing',
                    'Processing check waits for the quota cooldown',
                    'Processing check scheduled after quota/upload-limit reset.',
                    quota_type,
                    error,
                )
            # A lost connection says nothing about the video, so only other
            # failures count toward the unknown-status review limit.
            state = 'unavailable' if is_service_unavailable_error(error) else 'unknown'
            message = f'Processing status request failed: {error}'

        if state == 'succeeded':
            next_phase = 'playlist_pending' if job.get('playlist_id') else 'archive_pending'
            self._transition(
                job['job_id'], next_phase, message,
                remote_check_failures=0,
                next_action_at=None,
                last_error=None,
            )
            return None
        if state == 'failed':
            return self._failed(job, message)

        failures = job.get('remote_check_failures') or 0
        if state == 'unknown':
            failures += 1
            if failures >= config.MAX_REMOTE_STATUS_FAILURES:
                return self._review(job, message)

        next_action = datetime.now() + timedelta(seconds=delay)
        self._transition(
            job['job_id'],
            'processing',
            message,
            remote_check_failures=failures,
            next_action_at=next_action.isoformat(),
        )
        return self._processing_pending_result(
            job,
            next_action,
            'YouTube processing is still pending; another check is scheduled.',
        )

    def _ensure_playlist(self, job):
        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Playlist assignment')
        try:
            playlist_item_id = self.workflow.ensure_playlist_membership(
                job['video_id'], job['playlist_id']
            )
        except Exception as error:
            quota_type = self._quota_type(error)
            if quota_type:
                return self._quota_wait(
                    job,
                    'playlist_pending',
                    'Required playlist assignment waits for the quota cooldown',
                    'Playlist assignment scheduled after quota/upload-limit reset.',
                    quota_type,
                    error,
                )
            if is_service_unavailable_error(error):
                # Each attempt can cost API quota, so repeated failures back off.
                delay = self._doubled_delay(
                    job,
                    config.INITIAL_RETRY_DELAY_SECONDS,
                    config.MAX_RETRY_DELAY_SECONDS,
                )
                self._transition(
                    job['job_id'],
                    'playlist_pending',
                    'YouTube is unavailable; playlist assignment will be retried',
                    next_action_at=(
                        datetime.now() + timedelta(seconds=delay)
                    ).isoformat(),
                    last_error=str(error),
                )
                return UploadResult(
                    False,
                    f'YouTube is unavailable; playlist retry scheduled: {error}',
                    job.get('video_id'),
                    UploadOutcome.RETRY_SCHEDULED,
                    job_id=job['job_id'],
                    phase='playlist_pending',
                    stop_scope=STOP_QUEUE,
                )
            attempts = (job.get('attempt_count') or 0) + 1
            if attempts >= config.MAX_UPLOAD_RETRY_ATTEMPTS:
                return self._review(
                    job,
                    f"Required playlist assignment could not be verified: {error}",
                )
            delay = min(
                config.INITIAL_RETRY_DELAY_SECONDS * (2 ** (attempts - 1)),
                config.MAX_RETRY_DELAY_SECONDS,
            )
            self._transition(
                job['job_id'],
                'playlist_pending',
                'Required playlist assignment will be retried',
                attempt_count=attempts,
                next_action_at=(datetime.now() + timedelta(seconds=delay)).isoformat(),
                last_error=str(error),
            )
            if not self._interruptible_sleep(delay):
                return UploadResult(
                    False,
                    'Playlist assignment paused safely for shutdown.',
                    job.get('video_id'),
                    UploadOutcome.RETRY_SCHEDULED,
                    job_id=job['job_id'],
                    phase='playlist_pending',
                )
            return None

        self._transition(
            job['job_id'],
            'archive_pending',
            'Required playlist membership verified',
            playlist_item_id=playlist_item_id,
            attempt_count=0,
            next_action_at=None,
            last_error=None,
        )
        return None

    def _archive(self, job):
        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Archive preparation')
        fingerprint = self.state_manager.find_upload_fingerprint(
            job.get('sha256'), job.get('md5')
        )
        if fingerprint and fingerprint.get('job_id') != job['job_id']:
            return self._review(
                job,
                'The staged fingerprint was completed by another job before '
                'archival; source and staging copies were preserved',
            )

        archive_path = job.get('archive_path')
        source_claim_path = job.get('source_claim_path')
        if not archive_path:
            archive_path = self.file_handler.select_archive_destination(
                job['source_path'], job['sha256'], job['job_id']
            )
            source_claim_path = os.path.join(
                os.path.dirname(job['staging_path']),
                f"source__{os.path.basename(job['source_path'])}",
            )
            job = self._transition(
                job['job_id'],
                'archive_pending',
                'Archive destination reserved',
                archive_path=archive_path,
                source_claim_path=source_claim_path,
            )

        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Archive')

        result = self.file_handler.archive_verified(
            job['source_path'],
            job['staging_path'],
            archive_path,
            job['sha256'],
            job['job_id'],
            source_claim_path=job.get('source_claim_path'),
        )
        if not result.success:
            if result.verified:
                self._transition(
                    job['job_id'],
                    'archive_pending',
                    result.message,
                    last_error=result.message,
                )
                if self._interruptible_sleep(config.INITIAL_FILE_OPERATION_DELAY):
                    return None
                return UploadResult(
                    False, result.message, job.get('video_id'),
                    UploadOutcome.RETRY_SCHEDULED, job_id=job['job_id'],
                    phase='archive_pending',
                )
            return self._review(job, result.message)

        self.state_manager.mark_upload_workflow_complete(
            job['job_id'],
            os.path.basename(job['source_path']),
            lease_owner=self._active_lease.owner_id,
        )
        return None

    def _cleanup(self, job):
        if not self._renew_active_lease(job['job_id']):
            return self._lease_lost_result(job, 'Cleanup')
        try:
            if job.get('staging_path') and os.path.exists(job['staging_path']):
                os.chmod(job['staging_path'], stat.S_IWRITE)
                os.remove(job['staging_path'])
            staging_directory = (
                os.path.dirname(job['staging_path']) if job.get('staging_path') else None
            )
            if staging_directory and os.path.isdir(staging_directory):
                os.rmdir(staging_directory)
            if job.get('claimed_marker_path') and os.path.exists(job['claimed_marker_path']):
                os.remove(job['claimed_marker_path'])
        except Exception as error:
            self._transition(
                job['job_id'],
                'cleanup_pending',
                f'Post-completion cleanup will be retried: {error}',
                last_error=str(error),
            )
            if self._interruptible_sleep(config.INITIAL_FILE_OPERATION_DELAY):
                return None
            return UploadResult(
                False, 'Upload and archive are verified; local cleanup remains pending.',
                job.get('video_id'), UploadOutcome.RETRY_SCHEDULED,
                job_id=job['job_id'], phase='cleanup_pending',
            )

        self._transition(
            job['job_id'],
            'completed',
            'Upload, processing, playlist, archive, and cleanup completed',
            last_error=None,
            next_action_at=None,
        )
        self.upload_manager.session_upload_count += 1
        self.upload_manager.uploads_since_refresh += 1
        return UploadResult(
            True,
            config.SUCCESS_UPLOAD.format(
                filename=os.path.basename(job['source_path']),
                count=self.upload_manager.session_upload_count,
            ),
            job.get('video_id'),
            UploadOutcome.SUCCESS,
            job_id=job['job_id'],
            phase='completed',
        )

    def _process_job(self, job_id, progress_callback=None, ignore_cooldown=False):
        lease = self._lease_coordinator.try_acquire(job_id)
        if lease is None:
            job = self.state_manager.get_upload_job(job_id)
            return UploadResult(
                False,
                self.OTHER_PROCESS_MESSAGE,
                job.get('video_id') if job else None,
                UploadOutcome.RETRY_SCHEDULED,
                job_id=job_id,
                phase=job.get('phase') if job else None,
            )

        self._active_lease = lease
        try:
            with lease:
                # Another submission/recovery may finish while this caller
                # waits. Report a skip, without replaying completion as success.
                current = self.state_manager.get_upload_job(job_id)
                if current and current['phase'] == 'completed':
                    return UploadResult(
                        False,
                        'Upload already completed; skipping the queued source.',
                        current.get('video_id'),
                        UploadOutcome.DUPLICATE,
                        job_id=job_id,
                        phase='completed',
                    )
                if current and current['phase'] == 'playlist_pending':
                    waiting = self._scheduled_wait_result(current, ignore_cooldown)
                    if waiting:
                        return waiting
                return self._process_claimed_job(
                    job_id,
                    progress_callback,
                    ignore_cooldown=ignore_cooldown,
                )
        finally:
            self._active_lease = None

    def _retry_watch_readiness_review_if_safe(self, job):
        if job.get('origin') != 'watch':
            return None
        if job.get('last_error') not in WATCH_READINESS_REVIEW_REASONS:
            return None

        source_path = job['source_path']
        if not os.path.isfile(source_path):
            return None

        marker_path = job.get('marker_path') or source_path + config.READY_MARKER_SUFFIX
        try:
            marker_is_current = os.path.isfile(marker_path) and (
                self._ready_marker_is_current(source_path, marker_path)
            )
        except OSError:
            return None
        if marker_is_current:
            return self._transition(
                job['job_id'],
                'staging',
                'Watched source readiness revalidated after review',
            )

        if self.file_handler.is_watch_file_settled(source_path):
            return self._transition(
                job['job_id'],
                'staging',
                'Watched source stable file-age revalidated after review',
            )
        return None

    def _scheduled_wait_result(self, job, ignore_cooldown):
        """Returns a result while the job's next attempt is still in the future."""
        next_action = job.get('next_action_at')
        if (
            not next_action
            or ignore_cooldown
            or datetime.fromisoformat(next_action) <= datetime.now()
        ):
            return None
        return UploadResult(
            False,
            'Retry remains safely scheduled.',
            job.get('video_id'),
            UploadOutcome.QUOTA_STOP
            if self.upload_manager.is_in_cooldown()
            else UploadOutcome.RETRY_SCHEDULED,
            job_id=job['job_id'],
            phase=job['phase'],
        )

    def _process_claimed_job(self, job_id, progress_callback=None, ignore_cooldown=False):
        while True:
            if self._should_stop():
                job = self.state_manager.get_upload_job(job_id)
                return UploadResult(
                    False,
                    'Upload job paused safely before its next phase.',
                    job.get('video_id') if job else None,
                    UploadOutcome.RETRY_SCHEDULED,
                    job_id=job_id,
                    phase=job.get('phase') if job else None,
                )
            job = self.state_manager.get_upload_job(job_id)
            if not job:
                return UploadResult(False, 'Upload job disappeared', None, UploadOutcome.FAILED)

            phase = job['phase']
            if phase in {'discovered', 'staging'}:
                result = self._scheduled_wait_result(
                    job, ignore_cooldown
                ) or self._claim_and_stage(job)
            elif phase in {'staged', 'uploading'}:
                result = self._upload_staged(job, progress_callback)
            elif phase == 'retry_wait':
                result = self._scheduled_wait_result(
                    job, ignore_cooldown
                ) or self._upload_staged(job, progress_callback)
            elif phase in {'remote_accepted', 'processing'}:
                result = self._wait_for_processing(job, ignore_cooldown)
            elif phase == 'playlist_pending':
                result = self._ensure_playlist(job)
            elif phase == 'archive_pending':
                result = self._archive(job)
            elif phase == 'cleanup_pending':
                result = self._cleanup(job)
            elif phase == 'completed':
                return UploadResult(
                    True,
                    config.SUCCESS_UPLOAD.format(
                        filename=os.path.basename(job['source_path']),
                        count=self.upload_manager.session_upload_count,
                    ),
                    job.get('video_id'),
                    UploadOutcome.SUCCESS,
                    job_id=job_id,
                    phase=phase,
                )
            elif phase == 'duplicate':
                return UploadResult(
                    False,
                    config.INFO_ALREADY_UPLOADED.format(
                        filename=os.path.basename(job['source_path'])
                    ),
                    job.get('video_id'),
                    UploadOutcome.DUPLICATE,
                    job_id=job_id,
                    phase=phase,
                )
            elif phase == 'review_required':
                retry_job = self._retry_watch_readiness_review_if_safe(job)
                if retry_job:
                    continue
                return UploadResult(
                    False,
                    f"Upload requires review: {job.get('last_error') or 'unknown reason'}",
                    job.get('video_id'),
                    UploadOutcome.REVIEW_REQUIRED,
                    job_id=job_id,
                    phase=phase,
                )
            else:
                return UploadResult(
                    False,
                    job.get('last_error') or f'Upload ended in {phase}',
                    job.get('video_id'),
                    UploadOutcome.FAILED,
                    job_id=job_id,
                    phase=phase,
                )

            if isinstance(result, UploadResult):
                return result
