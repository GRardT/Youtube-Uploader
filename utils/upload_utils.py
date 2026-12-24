# =============================================================================
# upload_utils.py - Upload-related helper functions
# =============================================================================
# Purpose: Shared upload outcomes and fallback message classifiers.
# =============================================================================

from dataclasses import dataclass
from typing import Literal


UploadOutcomeValue = Literal[
    "success",
    "duplicate",
    "retry_scheduled",
    "quota_stop",
    "review_required",
    "failed",
]


class UploadOutcome:
    """
    Stable internal outcome values for upload orchestration.
    """

    SUCCESS: UploadOutcomeValue = "success"
    DUPLICATE: UploadOutcomeValue = "duplicate"
    RETRY_SCHEDULED: UploadOutcomeValue = "retry_scheduled"
    QUOTA_STOP: UploadOutcomeValue = "quota_stop"
    REVIEW_REQUIRED: UploadOutcomeValue = "review_required"
    FAILED: UploadOutcomeValue = "failed"


class CallbackExecutionError(RuntimeError):
    """Identifies callback defects that must not become upload failures."""

    def __init__(self, callback_name, error):
        self.callback_name = callback_name
        self.original_error = error
        super().__init__(f"{callback_name} callback failed: {error}")


# `UploadResult.stop_scope` values: a failure that would hit the next file too.
STOP_FOLDER = "folder"  # The watch folder or its drive is unusable for now.
STOP_QUEUE = "queue"    # YouTube cannot be reached or rejects the sign-in.


@dataclass(frozen=True)
class UploadResult:
    """
    Tuple-compatible upload result with typed outcome metadata.

    ``stop_scope`` tells the batch to stop instead of trying more files.
    ``processing_overdue`` means YouTube is still processing the video after
    the wait limit, so callers should move on and check it again later.
    """

    success: bool
    message: str
    video_id: str = None
    outcome: UploadOutcomeValue = UploadOutcome.FAILED
    job_id: str = None
    phase: str = None
    stop_scope: str = None
    processing_overdue: bool = False

    def __iter__(self):
        yield self.success
        yield self.message
        yield self.video_id


def is_skip_outcome(outcome):
    """
    Returns True when a typed outcome should count as a skipped upload.
    """
    return outcome in {UploadOutcome.DUPLICATE, UploadOutcome.RETRY_SCHEDULED}


def normalize_upload_result(result):
    """
    Converts modern or legacy upload return values into UploadResult.
    """
    if isinstance(result, UploadResult):
        return result

    success, message, video_id = result
    if success:
        outcome = UploadOutcome.SUCCESS
    elif is_skip_message(message):
        outcome = UploadOutcome.RETRY_SCHEDULED
    else:
        outcome = UploadOutcome.FAILED

    return UploadResult(success, message, video_id, outcome)


def is_skip_message(message):
    """
    Returns True if a message indicates a skipped upload (not a failure).

    This is a lightweight classification used for batch stats/logging.

    Args:
        message (str): Message emitted by upload/batch flows.

    Returns:
        bool: True when the message is classified as a skip.
    """
    if not message:
        return False

    message_lower = message.lower()
    return "already uploaded" in message_lower or "retry scheduled" in message_lower


def is_retry_scheduled_message(message):
    """
    Returns True if a message indicates a scheduled retry.

    Args:
        message (str): Message emitted by upload/batch flows.

    Returns:
        bool: True when the message indicates deferred retry scheduling.
    """
    if not message:
        return False

    return "retry scheduled" in message.lower()
