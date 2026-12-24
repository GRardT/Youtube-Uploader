import json
import os
import sys
from types import SimpleNamespace

import config
import pytest

from services.batch_uploader import BatchUploader, SUPPORTED_BATCH_CALLBACKS
from utils.upload_utils import CallbackExecutionError, UploadOutcome, UploadResult


class FakeFileHandler:
    def __init__(self, files):
        self.files = list(files)

    def get_video_files(self, folder_path):
        return list(self.files)

    def get_ready_video_files(self, folder_path):
        return list(self.files)


class FakeReadyFileHandler(FakeFileHandler):
    def __init__(self, files, ready_files):
        super().__init__(files)
        self.ready_files = list(ready_files)

    def get_ready_video_files(self, folder_path):
        return list(self.ready_files)


class FakeUploadManager:
    def __init__(self, outcomes, state_manager=None, refresh_needed=False):
        self._outcomes = list(outcomes)
        self.state_manager = state_manager
        self._refresh_needed = refresh_needed
        self.upload_calls = []
        self.upload_origins = []

    def needs_client_refresh(self):
        return self._refresh_needed

    def upload_video(
        self,
        filepath,
        progress_callback=None,
        origin='manual',
        upload_settings=None,
        phase_callback=None,
    ):
        self.upload_calls.append(filepath)
        self.upload_origins.append(origin)
        if not self._outcomes:
            raise AssertionError("No outcome configured for upload call")

        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class PhaseAwareFakeUploadManager(FakeUploadManager):
    def upload_video(
        self,
        filepath,
        progress_callback=None,
        origin='manual',
        upload_settings=None,
        phase_callback=None,
    ):
        if phase_callback:
            phase_callback("processing", "Waiting for YouTube processing", {"job_id": "job-1"})
        return super().upload_video(
            filepath,
            progress_callback=progress_callback,
            origin=origin,
            upload_settings=upload_settings,
        )


class ProgressAwareFakeUploadManager(FakeUploadManager):
    def upload_video(
        self,
        filepath,
        progress_callback=None,
        origin='manual',
        upload_settings=None,
        phase_callback=None,
    ):
        if progress_callback:
            progress_callback(50)
        return super().upload_video(
            filepath,
            progress_callback=progress_callback,
            origin=origin,
            upload_settings=upload_settings,
            phase_callback=phase_callback,
        )


def install_fake_quota_error(monkeypatch):
    class FakeQuotaExceededError(Exception):
        pass

    monkeypatch.setitem(
        sys.modules,
        "upload_manager",
        SimpleNamespace(QuotaExceededError=FakeQuotaExceededError),
    )
    return FakeQuotaExceededError


def test_upload_folder_calls_on_no_files_when_directory_is_empty(monkeypatch):
    install_fake_quota_error(monkeypatch)
    no_files_called = {"value": False}
    uploader = BatchUploader(FakeUploadManager(outcomes=[]), FakeFileHandler(files=[]))

    results = uploader.upload_folder(
        "/watch",
        callbacks={"on_no_files": lambda: no_files_called.update(value=True)},
    )

    assert no_files_called["value"] is True
    assert results["total_files"] == 0
    assert results["success_count"] == 0


def test_upload_folder_forwards_upload_phase_callbacks(monkeypatch):
    install_fake_quota_error(monkeypatch)
    phases = []
    uploader = BatchUploader(
        PhaseAwareFakeUploadManager(
            outcomes=[UploadResult(True, "uploaded", "video-1", UploadOutcome.SUCCESS)]
        ),
        FakeFileHandler(files=["clip.mp4"]),
    )

    result = uploader.upload_folder(
        "/watch",
        callbacks={
            "on_upload_phase": (
                lambda filepath, index, total, phase, message, job:
                phases.append((filepath, index, total, phase, message, job["job_id"]))
            )
        },
    )

    assert result["success_count"] == 1
    assert phases == [
        ("/watch\\clip.mp4" if sys.platform == "win32" else "/watch/clip.mp4", 0, 1, "processing", "Waiting for YouTube processing", "job-1")
    ]


def test_upload_folder_does_not_report_empty_when_only_unready_files_exist(monkeypatch):
    install_fake_quota_error(monkeypatch)
    callbacks = {"empty": 0, "unready": 0}
    uploader = BatchUploader(
        FakeUploadManager(outcomes=[]),
        FakeReadyFileHandler(files=["video.mp4"], ready_files=[]),
    )

    uploader.upload_folder(
        "/watch",
        callbacks={
            "on_no_files": lambda: callbacks.update(empty=callbacks["empty"] + 1),
            "on_no_ready_files": lambda: callbacks.update(
                unready=callbacks["unready"] + 1
            ),
        },
    )

    assert callbacks == {"empty": 0, "unready": 1}


def test_legacy_failed_records_do_not_filter_batch_files(monkeypatch, tmp_path):
    """Frozen `upload_state.json` retry data must not defer or fail files.

    The durable journal owns retries; legacy records are only migration input.
    """
    install_fake_quota_error(monkeypatch)
    for key, name in {
        "UPLOAD_HISTORY_FILE": "upload_history.json",
        "UPLOAD_STATE_FILE": "upload_state.json",
        "QUOTA_STATE_FILE": "quota_state.json",
        "PLAYLIST_SORT_STATE_FILE": "playlist_sort_state.json",
        "USER_PREFERENCES_FILE": "user_preferences.json",
        "UPLOAD_JOB_DB_FILE": "upload_jobs.sqlite3",
        "UPLOAD_STATE_BACKUP_DIR": "state-backups",
    }.items():
        monkeypatch.setattr(config, key, str(tmp_path / name))

    folder = tmp_path / "watch"
    folder.mkdir()
    exhausted = folder / "exhausted.mp4"
    deferred = folder / "deferred.mp4"
    (tmp_path / "upload_state.json").write_text(
        json.dumps({
            str(exhausted): {
                "state": "failed",
                "timestamp": "2026-01-01T00:00:00",
                "retry_count": config.MAX_UPLOAD_RETRY_ATTEMPTS,
            },
            str(deferred): {
                "state": "failed",
                "timestamp": "2026-01-01T00:00:00",
                "retry_count": 1,
                "next_retry_time": "2099-01-01T12:00:00",
            },
        }),
        encoding="utf-8",
    )

    from state_manager import StateManager

    state_manager = StateManager()
    try:
        upload_manager = FakeUploadManager(
            outcomes=[(True, "Uploaded", "vid-1"), (True, "Uploaded", "vid-2")],
            state_manager=state_manager,
        )
        uploader = BatchUploader(
            upload_manager,
            FakeFileHandler(files=["exhausted.mp4", "deferred.mp4"]),
        )

        results = uploader.upload_folder(str(folder))
    finally:
        state_manager.close()

    assert upload_manager.upload_calls == [str(exhausted), str(deferred)]
    assert results["success_count"] == 2
    assert results["skip_count"] == 0
    assert results["fail_count"] == 0


def test_upload_folder_stops_batch_on_quota_exceeded(monkeypatch):
    quota_error = install_fake_quota_error(monkeypatch)
    folder = "/watch"

    upload_manager = FakeUploadManager(
        outcomes=[quota_error("quota"), (True, "Uploaded", "vid-2")],
        state_manager=None,
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["a.mp4", "b.mp4"]))

    results = uploader.upload_folder(folder)

    assert results["quota_exceeded"] is True
    assert len(upload_manager.upload_calls) == 1


def test_upload_folder_cancels_before_processing_when_should_stop_is_true(monkeypatch):
    install_fake_quota_error(monkeypatch)
    cancelled = {"value": False}
    upload_manager = FakeUploadManager(outcomes=[(True, "Uploaded", "vid-1")], state_manager=None)
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["a.mp4"]))

    results = uploader.upload_folder(
        "/watch",
        callbacks={"on_batch_cancelled": lambda: cancelled.update(value=True)},
        should_stop=lambda: True,
    )

    assert cancelled["value"] is True
    assert results["total_files"] == 1
    assert upload_manager.upload_calls == []


def test_upload_folder_classifies_typed_retry_outcome_as_skip(monkeypatch):
    install_fake_quota_error(monkeypatch)
    upload_manager = FakeUploadManager(
        outcomes=[UploadResult(False, "Waiting until later.", None, UploadOutcome.RETRY_SCHEDULED)],
        state_manager=None,
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["a.mp4"]))

    results = uploader.upload_folder("/watch")

    assert results["skip_count"] == 1
    assert results["fail_count"] == 0


def test_upload_folder_stops_on_quota_stop_outcome(monkeypatch):
    install_fake_quota_error(monkeypatch)
    upload_manager = FakeUploadManager(
        outcomes=[
            UploadResult(False, "Quota reset later.", None, UploadOutcome.QUOTA_STOP),
            UploadResult(True, "Should not upload", "vid-2", UploadOutcome.SUCCESS),
        ],
        state_manager=None,
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["a.mp4", "b.mp4"]))
    results = uploader.upload_folder("/watch")

    assert results["quota_exceeded"] is True
    assert upload_manager.upload_calls == [os.path.join("/watch", "a.mp4")]


def test_upload_folder_passes_typed_outcome_to_new_callbacks(monkeypatch):
    install_fake_quota_error(monkeypatch)
    upload_manager = FakeUploadManager(
        outcomes=[UploadResult(False, "Waiting until later.", None, UploadOutcome.RETRY_SCHEDULED)],
        state_manager=None,
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["a.mp4"]))
    file_results = []

    uploader.upload_folder(
        "/watch",
        callbacks={
            "on_file_result": (
                lambda success, message, filepath, video_id, outcome:
                file_results.append((success, message, filepath, video_id, outcome))
            )
        },
    )

    assert file_results == [
        (False, "Waiting until later.", os.path.join("/watch", "a.mp4"), None, UploadOutcome.RETRY_SCHEDULED)
    ]


@pytest.mark.parametrize(
    ("callbacks", "error_type", "message"),
    [
        ({"unknown_event": lambda: None}, ValueError, "unknown_event"),
        ({"on_no_files": False}, TypeError, "on_no_files"),
    ],
)
def test_upload_folder_rejects_invalid_callbacks_before_file_scan(
    monkeypatch, callbacks, error_type, message
):
    install_fake_quota_error(monkeypatch)

    class ForbiddenFileHandler:
        def get_video_files(self, folder_path):
            raise AssertionError("Callback validation must run before file scanning")

    uploader = BatchUploader(FakeUploadManager(outcomes=[]), ForbiddenFileHandler())

    with pytest.raises(error_type, match=message):
        uploader.upload_folder("/watch", callbacks=callbacks)


def test_file_result_type_error_is_not_retried_or_reclassified(monkeypatch):
    install_fake_quota_error(monkeypatch)
    upload_manager = FakeUploadManager(
        outcomes=[UploadResult(True, "Uploaded", "video-1", UploadOutcome.SUCCESS)]
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["clip.mp4"]))
    result_calls = []
    error_calls = []

    def broken_result_callback(*args):
        result_calls.append(args)
        raise TypeError("callback defect")

    with pytest.raises(TypeError, match="callback defect"):
        uploader.upload_folder(
            "/watch",
            callbacks={
                "on_file_result": broken_result_callback,
                "on_file_error": lambda *args: error_calls.append(args),
            },
        )

    assert len(result_calls) == 1
    assert len(result_calls[0]) == 5
    assert result_calls[0][-1] == UploadOutcome.SUCCESS
    assert error_calls == []
    assert len(upload_manager.upload_calls) == 1


def test_nested_progress_callback_defect_crosses_batch_boundary(monkeypatch):
    install_fake_quota_error(monkeypatch)
    upload_manager = ProgressAwareFakeUploadManager(
        outcomes=[UploadResult(True, "Uploaded", "video-1", UploadOutcome.SUCCESS)]
    )
    uploader = BatchUploader(upload_manager, FakeFileHandler(files=["clip.mp4"]))
    progress_calls = []
    error_calls = []

    def broken_progress_callback(*args):
        progress_calls.append(args)
        raise TypeError("progress callback defect")

    with pytest.raises(CallbackExecutionError, match="on_progress") as raised:
        uploader.upload_folder(
            "/watch",
            callbacks={
                "on_progress": broken_progress_callback,
                "on_file_error": lambda *args: error_calls.append(args),
            },
        )

    assert isinstance(raised.value.__cause__, TypeError)
    assert len(progress_calls) == 1
    assert error_calls == []
    assert upload_manager.upload_calls == []


def test_supported_batch_callback_keys_match_active_contract():
    assert SUPPORTED_BATCH_CALLBACKS == {
        "refresh_client",
        "on_no_files",
        "on_no_ready_files",
        "on_batch_found",
        "on_batch_cancelled",
        "on_batch_stopped",
        "on_file_start",
        "on_progress",
        "on_upload_phase",
        "on_file_result",
        "on_file_error",
    }
