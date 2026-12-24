# =============================================================================
# batch_uploader.py - Batch upload orchestration service
# =============================================================================
# Purpose: Sequences folder uploads and aggregates per-file outcomes.
# =============================================================================

import os
from typing import Callable, Optional, TypedDict

from utils.logging import LoggerMixin
from utils.upload_utils import (
    CallbackExecutionError,
    UploadOutcome,
    UploadOutcomeValue,
    is_skip_outcome,
    normalize_upload_result,
)


class BatchCallbacks(TypedDict, total=False):
    refresh_client: Callable[[], None]
    on_no_files: Callable[[], None]
    on_no_ready_files: Callable[[], None]
    on_batch_found: Callable[[int], None]
    on_batch_cancelled: Callable[[], None]
    on_batch_stopped: Callable[[int, int], None]
    on_file_start: Callable[[str, int, int], None]
    on_progress: Callable[[int, int, int], None]
    on_upload_phase: Callable[[str, int, int, str, Optional[str], Optional[dict]], None]
    on_file_result: Callable[
        [bool, str, str, Optional[str], UploadOutcomeValue],
        None,
    ]
    on_file_error: Callable[[str, Exception], None]


SUPPORTED_BATCH_CALLBACKS = frozenset(BatchCallbacks.__annotations__)


class BatchUploader(LoggerMixin):
    """
    Handles folder-based batch uploads with callbacks.
    """

    def __init__(self, upload_manager, file_handler, logger=None):
        """
        Initializes the batch uploader.

        Args:
            upload_manager: Upload manager used for single-file uploads.
            file_handler: File handler used for folder scans and file checks.
            logger (callable, optional): Function that accepts log messages.
        """
        self.upload_manager = upload_manager
        self.file_handler = file_handler
        self.logger = logger

    def _emit_file_result(self, callback, success, message, filepath, video_id, outcome):
        """Emits the canonical typed file-result callback exactly once."""
        if not callback:
            return

        callback(success, message, filepath, video_id, outcome)

    @staticmethod
    def _emit_nested_callback(callback_name, callback, *args):
        if not callback:
            return
        try:
            callback(*args)
        except CallbackExecutionError:
            raise
        except Exception as error:
            raise CallbackExecutionError(callback_name, error) from error

    @staticmethod
    def _validate_callbacks(callbacks):
        if callbacks is None:
            return {}
        if not isinstance(callbacks, dict):
            raise TypeError("BatchUploader callbacks must be provided as a dictionary")

        unknown = sorted(set(callbacks) - SUPPORTED_BATCH_CALLBACKS)
        if unknown:
            raise ValueError(
                "Unsupported BatchUploader callback(s): " + ", ".join(unknown)
            )

        non_callable = sorted(
            name for name, callback in callbacks.items() if not callable(callback)
        )
        if non_callable:
            raise TypeError(
                "BatchUploader callback(s) must be callable: "
                + ", ".join(non_callable)
            )
        return callbacks

    def upload_folder(
        self,
        folder_path,
        callbacks: Optional[BatchCallbacks] = None,
        should_stop=None,
        upload_settings=None,
    ):
        """
        Uploads video files from a folder sequentially.

        Args:
            folder_path (str): Path to folder containing video files
            callbacks (dict, optional): Callback functions for batch events.
                Supported keys:
                - refresh_client
                - on_no_files
                - on_no_ready_files
                - on_batch_found
                - on_batch_cancelled
                - on_batch_stopped
                - on_file_start
                - on_progress
                - on_upload_phase
                - on_file_result
                - on_file_error
                Supplied keys must be supported and callable. The dictionary
                may be partial or omitted.
            should_stop (callable, optional): Function() -> bool to stop uploads

        Returns:
            dict: Statistics about the upload batch
                  {success_count, fail_count, skip_count, total_files, quota_exceeded},
                  plus {stop_scope, stop_message} when an outage or an
                  unavailable folder ended the batch early

        Retry scheduling, deferral, and review are owned by the durable
        upload journal through `UploadExecutor`; every ready file is submitted.
        """
        from upload_manager import QuotaExceededError

        callbacks = self._validate_callbacks(callbacks)
        results = {
            'success_count': 0,
            'fail_count': 0,
            'skip_count': 0,
            'total_files': 0,
            'quota_exceeded': False
        }

        refresh_client = callbacks.get('refresh_client')
        if refresh_client and self.upload_manager.needs_client_refresh():
            refresh_client()

        video_files = self.file_handler.get_ready_video_files(folder_path)
        results['total_files'] = len(video_files)

        if not video_files:
            if self.file_handler.get_video_files(folder_path):
                on_no_ready_files = callbacks.get('on_no_ready_files')
                if on_no_ready_files:
                    on_no_ready_files()
                return results
            on_no_files = callbacks.get('on_no_files')
            if on_no_files:
                on_no_files()
            return results

        on_batch_cancelled = callbacks.get('on_batch_cancelled')
        on_batch_found = callbacks.get('on_batch_found')
        if on_batch_cancelled and should_stop and should_stop():
            on_batch_cancelled()
            return results

        files_to_upload = [
            os.path.join(folder_path, filename) for filename in video_files
        ]
        total_files = len(files_to_upload)

        if on_batch_found:
            on_batch_found(total_files)

        for index, filepath in enumerate(files_to_upload):
            if should_stop and should_stop():
                on_batch_stopped = callbacks.get('on_batch_stopped')
                if on_batch_stopped:
                    on_batch_stopped(results['success_count'], total_files)
                break

            on_file_start = callbacks.get('on_file_start')
            if on_file_start:
                on_file_start(filepath, index, total_files)

            on_progress = callbacks.get('on_progress')
            on_upload_phase = callbacks.get('on_upload_phase')

            def upload_progress_callback(percent):
                self._emit_nested_callback(
                    "on_progress",
                    on_progress,
                    index,
                    total_files,
                    percent,
                )

            def upload_phase_callback(phase, message=None, job=None):
                self._emit_nested_callback(
                    "on_upload_phase",
                    on_upload_phase,
                    filepath,
                    index,
                    total_files,
                    phase,
                    message,
                    job,
                )

            try:
                upload_result = normalize_upload_result(self.upload_manager.upload_video(
                    filepath,
                    progress_callback=upload_progress_callback,
                    origin='watch',
                    upload_settings=upload_settings,
                    phase_callback=upload_phase_callback,
                ))
            except CallbackExecutionError:
                raise

            except QuotaExceededError:
                results['quota_exceeded'] = True
                break

            except Exception as e:
                results['fail_count'] += 1
                on_file_error = callbacks.get('on_file_error')
                if on_file_error:
                    on_file_error(filepath, e)
                continue

            success = upload_result.success
            message = upload_result.message
            video_id = upload_result.video_id
            outcome = upload_result.outcome

            if success:
                results['success_count'] += 1
            elif outcome == UploadOutcome.QUOTA_STOP:
                results['quota_exceeded'] = True
                break
            elif is_skip_outcome(outcome):
                results['skip_count'] += 1
            else:
                results['fail_count'] += 1

            self._emit_file_result(
                callbacks.get('on_file_result'),
                success,
                message,
                filepath,
                video_id,
                outcome,
            )

            if upload_result.stop_scope:
                # The next file would fail the same way; try again next pass.
                results['stop_scope'] = upload_result.stop_scope
                results['stop_message'] = message
                break

        return results
