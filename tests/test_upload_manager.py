import json

import pytest

from upload_manager import UploadManager
from utils.upload_utils import UploadOutcome


class FakeHttpError(Exception):
    def __init__(self, content):
        super().__init__("http error")
        self.content = content


def test_playlist_sort_manager_preserves_legacy_positional_contract():
    callback = lambda current, total, message: None

    class LegacySortService:
        def __init__(self):
            self.call = None

        def sort_playlist_alphabetically(
            self,
            playlist_id,
            progress_callback=None,
        ):
            self.call = (playlist_id, progress_callback)
            return True, "sorted", 7

    service = LegacySortService()
    manager = UploadManager.__new__(UploadManager)
    manager.playlist_service = service

    result = manager.sort_playlist_alphabetically("playlist", callback)

    assert result == (True, "sorted", 7)
    assert service.call == ("playlist", callback)


def test_public_upload_path_delegates_all_arguments_to_durable_executor():
    expected_result = object()
    progress_callback = object()
    phase_callback = object()

    class FakeExecutor:
        def __init__(self):
            self.call = None

        def submit_and_wait(self, filepath, **kwargs):
            self.call = (filepath, kwargs)
            return expected_result

    executor = FakeExecutor()
    manager = UploadManager.__new__(UploadManager)
    manager.upload_executor = executor

    result = manager.upload_video(
        "video.mp4",
        progress_callback=progress_callback,
        origin="watch",
        upload_settings={"ignore_cooldown": True},
        phase_callback=phase_callback,
    )

    assert result is expected_result
    assert executor.call == (
        "video.mp4",
        {
            "progress_callback": progress_callback,
            "origin": "watch",
            "upload_settings": {"ignore_cooldown": True},
            "phase_callback": phase_callback,
        },
    )


def test_public_upload_path_fails_closed_without_durable_executor():
    manager = UploadManager.__new__(UploadManager)
    manager.upload_executor = None

    result = manager.upload_video("video.mp4")

    assert result.success is False
    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert result.phase == "review_required"


@pytest.mark.parametrize(
    ("reason", "expected_type"),
    [
        ("uploadLimitExceeded", "uploadLimitExceeded"),
        ("quotaExceeded", "quotaExceeded"),
    ],
)
def test_quota_classifier_recognizes_explicit_youtube_reasons(reason, expected_type):
    payload = {
        "error": {
            "code": 400,
            "message": "Upload stopped",
            "errors": [
                {
                    "message": "Upload stopped",
                    "domain": "youtube.video",
                    "reason": reason,
                }
            ],
        }
    }
    manager = UploadManager.__new__(UploadManager)

    quota_type, _, details = manager._classify_quota_error(
        FakeHttpError(json.dumps(payload).encode("utf-8"))
    )

    assert quota_type == expected_type
    assert details == {
        "reason": reason,
        "domain": "youtube.video",
        "code": 400,
        "message": "Upload stopped",
    }


def test_quota_classifier_recognizes_daily_video_upload_rate_limit():
    message = (
        "Quota exceeded for quota metric 'Video Uploads' and limit "
        "'Video Uploads per day' of service 'youtube.googleapis.com'."
    )
    payload = {
        "error": {
            "code": 429,
            "message": message,
            "errors": [
                {
                    "message": message,
                    "domain": "global",
                    "reason": "rateLimitExceeded",
                }
            ],
        }
    }
    manager = UploadManager.__new__(UploadManager)

    quota_type, _, details = manager._classify_quota_error(
        FakeHttpError(json.dumps(payload))
    )

    assert quota_type == "dailyUploadLimitExceeded"
    assert details["reason"] == "rateLimitExceeded"
    assert details["domain"] == "global"
    assert details["code"] == 429


def test_quota_classifier_does_not_stop_for_unrelated_rate_limit():
    payload = {
        "error": {
            "code": 429,
            "message": "Too many requests to a metadata endpoint.",
            "errors": [
                {
                    "message": "Too many requests to a metadata endpoint.",
                    "domain": "global",
                    "reason": "rateLimitExceeded",
                }
            ],
        }
    }
    manager = UploadManager.__new__(UploadManager)

    quota_type, _, details = manager._classify_quota_error(
        FakeHttpError(json.dumps(payload))
    )

    assert quota_type is None
    assert details["reason"] == "rateLimitExceeded"
