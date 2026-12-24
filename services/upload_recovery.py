"""Background scheduling for restart-safe upload recovery."""

import threading
import time
from datetime import datetime

import config
from utils.upload_utils import UploadOutcome


class UploadRecoveryRunner:
    """Owns the recovery thread, cooldown waits, and retry backoff loop."""

    def __init__(
        self,
        get_recoverable_jobs,
        process_job,
        is_in_cooldown,
        get_cooldown_end_time,
        stop_event,
        execution_lock,
        get_job=None,
        logger=None,
    ):
        self._get_recoverable_jobs = get_recoverable_jobs
        self._get_job = get_job
        self._process_job = process_job
        self._is_in_cooldown = is_in_cooldown
        self._get_cooldown_end_time = get_cooldown_end_time
        self._stop_event = stop_event
        self._execution_lock = execution_lock
        self._logger = logger
        self._thread = None

    def _log(self, message):
        if self._logger:
            self._logger(message)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="upload-recovery",
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    def reset_stop(self):
        self._stop_event.clear()

    def join(self, timeout=None):
        """Waits within one budget for recovery and manual execution to idle."""
        deadline = None if timeout is None else time.monotonic() + timeout
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)
        recovery_stopped = not thread or not thread.is_alive()

        remaining = None
        if deadline is not None:
            remaining = max(0, deadline - time.monotonic())
        if remaining is None:
            acquired = self._execution_lock.acquire()
        else:
            acquired = self._execution_lock.acquire(timeout=remaining)
        if acquired:
            self._execution_lock.release()
        return recovery_stopped and acquired

    def _interruptible_wait(self, seconds):
        return not self._stop_event.wait(max(0, seconds))

    def _scheduled_delay(self, job_id):
        """Return the remaining durable delay after a scheduled job attempt."""
        if not self._get_job:
            return None
        job = self._get_job(job_id)
        if not job or not job.get('next_action_at'):
            return None
        try:
            seconds = (
                datetime.fromisoformat(job['next_action_at']) - datetime.now()
            ).total_seconds()
        except (TypeError, ValueError):
            return None
        return max(0, seconds)

    def _run(self):
        delay = max(1, config.INITIAL_FILE_OPERATION_DELAY)
        while not self._stop_event.is_set():
            jobs = self._get_recoverable_jobs()
            if not jobs:
                return

            if self._is_in_cooldown():
                cooldown_end = self._get_cooldown_end_time()
                if cooldown_end:
                    seconds = max(
                        0,
                        (cooldown_end - datetime.now()).total_seconds(),
                    )
                    self._log(
                        "Recovery waiting for quota/upload cooldown before resuming "
                        f"{len(jobs)} durable job(s)"
                    )
                    if not self._interruptible_wait(seconds):
                        return
                    continue

                self._log(
                    "Recovery paused because quota/upload cooldown is active and "
                    "no reset time is available"
                )
                if not self._interruptible_wait(delay):
                    return
                delay = min(delay * 2, config.MAX_RETRY_DELAY_SECONDS)
                continue

            waits = []
            for job in jobs:
                if self._stop_event.is_set():
                    return
                try:
                    with self._execution_lock:
                        result = self._process_job(job["job_id"])
                    if result and result.outcome in {
                        UploadOutcome.RETRY_SCHEDULED,
                        UploadOutcome.QUOTA_STOP,
                    }:
                        waits.append(self._scheduled_delay(job['job_id']) or delay)
                        # A video stuck in processing, or a source that cannot
                        # be copied yet, must not hold up the other jobs.
                        if not (
                            result.processing_overdue or result.phase == 'staging'
                        ):
                            break
                except Exception as error:
                    self._log(f"Recovery error for job {job['job_id']}: {error}")
                    waits.append(delay)
                    break

            if not waits:
                continue
            if not self._interruptible_wait(min(waits)):
                return
            delay = min(delay * 2, config.MAX_RETRY_DELAY_SECONDS)
