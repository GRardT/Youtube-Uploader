import threading
from datetime import datetime, timedelta

import pytest

import services.upload_recovery as upload_recovery_module
from services.upload_recovery import UploadRecoveryRunner
from utils.upload_utils import UploadOutcome, UploadResult


def make_runner(
    jobs=lambda: [],
    get_job=None,
    process=lambda _job_id: None,
    cooldown=lambda: False,
    cooldown_end=lambda: None,
    stop_event=None,
    execution_lock=None,
    logger=None,
):
    return UploadRecoveryRunner(
        get_recoverable_jobs=jobs,
        get_job=get_job,
        process_job=process,
        is_in_cooldown=cooldown,
        get_cooldown_end_time=cooldown_end,
        stop_event=stop_event or threading.Event(),
        execution_lock=execution_lock or threading.Lock(),
        logger=logger,
    )


class ControlledThread:
    instances = []

    def __init__(self, target=None, name=None, daemon=None):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.alive = False
        self.join_calls = []
        self.__class__.instances.append(self)

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.join_calls.append(timeout)


def test_start_publishes_one_named_daemon_and_live_start_is_noop(monkeypatch):
    ControlledThread.instances = []
    monkeypatch.setattr(upload_recovery_module.threading, "Thread", ControlledThread)
    stop_event = threading.Event()
    runner = make_runner(stop_event=stop_event)

    runner.start()
    first = ControlledThread.instances[0]
    assert (first.name, first.daemon) == ("upload-recovery", True)

    stop_event.set()
    runner.start()
    assert len(ControlledThread.instances) == 1
    assert stop_event.is_set()

    first.alive = False
    runner.start()
    assert len(ControlledThread.instances) == 2
    assert not stop_event.is_set()


def test_start_failure_is_visible_and_later_start_can_replace_thread(monkeypatch):
    class FailingThread(ControlledThread):
        def start(self):
            raise RuntimeError("recovery thread could not start")

    monkeypatch.setattr(upload_recovery_module.threading, "Thread", FailingThread)
    stop_event = threading.Event()
    stop_event.set()
    runner = make_runner(stop_event=stop_event)

    with pytest.raises(RuntimeError, match="recovery thread could not start"):
        runner.start()

    assert not stop_event.is_set()
    assert runner.join(0) is True

    monkeypatch.setattr(upload_recovery_module.threading, "Thread", ControlledThread)
    runner.start()
    assert runner._thread.is_alive()


def test_stop_and_reset_mutate_the_shared_event():
    stop_event = threading.Event()
    runner = make_runner(stop_event=stop_event)

    runner.stop()
    assert stop_event.is_set()
    runner.reset_stop()
    assert not stop_event.is_set()


def test_join_requires_both_recovery_and_execution_to_be_idle():
    runner = make_runner()
    recovery = ControlledThread(name="upload-recovery", daemon=True)
    recovery.alive = True
    runner._thread = recovery

    assert runner.join(0) is False

    recovery.alive = False
    runner._execution_lock.acquire()
    try:
        assert runner.join(0) is False
    finally:
        runner._execution_lock.release()
    assert runner.join(0) is True


def test_finite_join_shares_one_timeout_budget(monkeypatch):
    class BudgetThread(ControlledThread):
        def join(self, timeout=None):
            self.join_calls.append(timeout)
            self.alive = False

    class BudgetLock:
        def __init__(self):
            self.timeouts = []

        def acquire(self, timeout=None):
            self.timeouts.append(timeout)
            return True

        def release(self):
            pass

    clock = iter([100.0, 100.4])
    monkeypatch.setattr(upload_recovery_module.time, "monotonic", lambda: next(clock))
    lock = BudgetLock()
    runner = make_runner(execution_lock=lock)
    recovery = BudgetThread(name="upload-recovery", daemon=True)
    recovery.alive = True
    runner._thread = recovery

    assert runner.join(1.0) is True
    assert recovery.join_calls == [1.0]
    assert lock.timeouts[0] == pytest.approx(0.6)


@pytest.mark.parametrize(
    "outcome",
    [UploadOutcome.RETRY_SCHEDULED, UploadOutcome.QUOTA_STOP],
)
def test_retry_outcome_stops_current_pass_and_backs_off(outcome):
    processed = []
    waits = []
    runner = make_runner(
        jobs=lambda: [{"job_id": "first"}, {"job_id": "second"}],
        process=lambda job_id: processed.append(job_id) or UploadResult(
            False,
            "retry",
            None,
            outcome,
            job_id=job_id,
        ),
    )
    runner._interruptible_wait = lambda seconds: waits.append(seconds) or False

    runner._run()

    assert processed == ["first"]
    assert waits


def test_retry_outcome_waits_until_persisted_action_time():
    next_action_at = (datetime.now() + timedelta(minutes=3)).isoformat()
    waits = []
    runner = make_runner(
        jobs=lambda: [{"job_id": "job-id"}],
        get_job=lambda _job_id: {"next_action_at": next_action_at},
        process=lambda job_id: UploadResult(
            False,
            "processing pending",
            "video-id",
            UploadOutcome.RETRY_SCHEDULED,
            job_id=job_id,
            phase="processing",
        ),
    )

    def check_lock_is_released(seconds):
        acquired = runner._execution_lock.acquire(blocking=False)
        assert acquired
        runner._execution_lock.release()
        waits.append(seconds)
        return False

    runner._interruptible_wait = check_lock_is_released
    runner._run()

    assert waits[0] == pytest.approx(180, abs=1)


def test_processing_exception_logs_and_backs_off():
    messages = []
    waits = []
    runner = make_runner(
        jobs=lambda: [{"job_id": "job-id"}],
        process=lambda _job_id: (_ for _ in ()).throw(RuntimeError("failed")),
        logger=messages.append,
    )
    runner._interruptible_wait = lambda seconds: waits.append(seconds) or False

    runner._run()

    assert waits
    assert any("Recovery error for job job-id: failed" in message for message in messages)


def test_cooldown_end_waits_without_processing_and_stop_interrupts():
    processed = []
    waits = []
    stop_event = threading.Event()
    runner = make_runner(
        jobs=lambda: [{"job_id": "job-id"}],
        process=processed.append,
        cooldown=lambda: True,
        cooldown_end=lambda: datetime.now() + timedelta(minutes=5),
        stop_event=stop_event,
    )

    def stop_after_wait(seconds):
        waits.append(seconds)
        stop_event.set()
        return False

    runner._interruptible_wait = stop_after_wait
    runner._run()

    assert processed == []
    assert waits and waits[0] > 0


def test_cooldown_without_end_doubles_and_caps_backoff(monkeypatch):
    monkeypatch.setattr(upload_recovery_module.config, "INITIAL_FILE_OPERATION_DELAY", 2)
    monkeypatch.setattr(upload_recovery_module.config, "MAX_RETRY_DELAY_SECONDS", 5)
    processed = []
    waits = []
    runner = make_runner(
        jobs=lambda: [{"job_id": "job-id"}],
        process=processed.append,
        cooldown=lambda: True,
        cooldown_end=lambda: None,
    )

    def wait_until_fourth_delay(seconds):
        waits.append(seconds)
        return len(waits) < 4

    runner._interruptible_wait = wait_until_fourth_delay
    runner._run()

    assert waits == [2, 4, 5, 5]
    assert processed == []


def test_shared_execution_lock_prevents_manual_and_recovery_overlap():
    execution_lock = threading.Lock()
    processed = threading.Event()
    listings = iter([[{"job_id": "job-id"}], []])
    runner = make_runner(
        jobs=lambda: next(listings),
        process=lambda _job_id: processed.set(),
        execution_lock=execution_lock,
    )
    execution_lock.acquire()
    thread = threading.Thread(target=runner._run)
    thread.start()

    assert not processed.wait(timeout=0.05)
    execution_lock.release()
    thread.join(timeout=1)
    assert processed.is_set()


def test_stop_between_jobs_prevents_the_next_process_call():
    stop_event = threading.Event()
    processed = []

    def process(job_id):
        processed.append(job_id)
        stop_event.set()

    runner = make_runner(
        jobs=lambda: [{"job_id": "first"}, {"job_id": "second"}],
        process=process,
        stop_event=stop_event,
    )

    runner._run()

    assert processed == ["first"]


def test_base_exception_from_processing_propagates():
    runner = make_runner(
        jobs=lambda: [{"job_id": "job-id"}],
        process=lambda _job_id: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with pytest.raises(KeyboardInterrupt):
        runner._run()


@pytest.mark.parametrize(
    "blocked", [{"phase": "processing", "processing_overdue": True}, {"phase": "staging"}]
)
def test_job_that_can_only_wait_does_not_hold_up_other_jobs(blocked):
    processed = []
    waits = []

    def process(job_id):
        processed.append(job_id)
        if job_id == "blocked":
            return UploadResult(
                False, "later", None, UploadOutcome.RETRY_SCHEDULED,
                job_id=job_id, **blocked,
            )
        return UploadResult(True, "done", "video-id", UploadOutcome.SUCCESS)

    runner = make_runner(
        jobs=lambda: [{"job_id": "blocked"}, {"job_id": "other"}], process=process
    )
    runner._interruptible_wait = lambda seconds: waits.append(seconds) or False

    runner._run()

    assert processed == ["blocked", "other"]
    assert len(waits) == 1
