import threading

import pytest

import services.upload_queue_runtime as runtime_module
from services.upload_queue_runtime import UploadQueueRuntime


class FakeDispatcher:
    def __init__(self):
        self.should_stop = True
        self.reset_calls = 0
        self.stop_calls = 0
        self.run_calls = []
        self.run_hook = None
        self.sleep_seconds = None
        self.sleep_error = None

    def reset_stop(self):
        self.reset_calls += 1
        self.should_stop = False

    def request_stop(self):
        self.stop_calls += 1
        self.should_stop = True

    def run_once(self, entries, callbacks=None, force_cooldown_check=False):
        self.run_calls.append((entries, callbacks, force_cooldown_check))
        if self.run_hook:
            return self.run_hook(callbacks)
        return {}

    def sleep_after_run(self, callbacks=None):
        if self.sleep_error:
            raise self.sleep_error
        if callbacks:
            callbacks["set_next_check"]("Next check: 12:34:56")
        return self.sleep_seconds


class FakeUploadManager:
    def __init__(self):
        self.reset_calls = 0
        self.stop_calls = 0

    def reset_upload_executor_stop(self):
        self.reset_calls += 1

    def stop_upload_executor(self):
        self.stop_calls += 1


class RecordingThread:
    def __init__(self, target=None, name=None, daemon=None, alive=True):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.alive = alive
        self.start_calls = 0
        self.join_calls = []
        self.on_start = None

    def start(self):
        self.start_calls += 1
        if self.on_start:
            self.on_start()

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.join_calls.append(timeout)


def build_runtime(dispatcher=None, upload_manager=None):
    dispatcher = dispatcher or FakeDispatcher()
    upload_manager = upload_manager or FakeUploadManager()
    activities = []
    ui_calls = []
    stopped = []
    logs = []
    runtime = UploadQueueRuntime(
        dispatcher=dispatcher,
        upload_manager=upload_manager,
        entries_provider=lambda: ["entry"],
        callbacks_provider=lambda: {"callback": object()},
        activity_callback=lambda activity, **kwargs: activities.append(
            (activity, kwargs)
        ),
        ui_call=lambda func, *args, **kwargs: ui_calls.append(
            (func, args, kwargs)
        ) or True,
        stopped_callback=lambda: stopped.append(True),
        logger=logs.append,
        sleep_increment_seconds=0.01,
    )
    return runtime, dispatcher, upload_manager, activities, ui_calls, stopped, logs


def test_start_publishes_one_named_daemon_and_resets_stop_state(monkeypatch):
    runtime, dispatcher, manager, *_ = build_runtime()
    workers = []

    def make_thread(target=None, name=None, daemon=None):
        worker = RecordingThread(target, name, daemon)
        worker.on_start = lambda: assert_running(runtime)
        workers.append(worker)
        return worker

    monkeypatch.setattr(runtime_module.threading, "Thread", make_thread)

    assert runtime.start() is True
    assert runtime.start() is False
    assert runtime.is_running() is True
    assert dispatcher.reset_calls == 1
    assert manager.reset_calls == 1
    assert len(workers) == 1
    assert workers[0].name == "upload-queue"
    assert workers[0].daemon is True


def assert_running(runtime):
    assert runtime.is_running() is True


@pytest.mark.parametrize("fail_during", ["construction", "start"])
def test_start_failure_restores_stop_state_and_remains_restartable(
    monkeypatch,
    fail_during,
):
    runtime, dispatcher, manager, *_ = build_runtime()
    successful_worker = RecordingThread()
    calls = []

    def make_thread(target=None, name=None, daemon=None):
        calls.append(True)
        if len(calls) == 1 and fail_during == "construction":
            raise RuntimeError("thread construction failed")
        if len(calls) == 1:
            worker = RecordingThread(target, name, daemon, alive=False)
            worker.on_start = lambda: (_ for _ in ()).throw(
                RuntimeError("thread start failed")
            )
            return worker
        successful_worker.target = target
        successful_worker.name = name
        successful_worker.daemon = daemon
        return successful_worker

    monkeypatch.setattr(runtime_module.threading, "Thread", make_thread)

    with pytest.raises(RuntimeError, match="thread (construction|start) failed"):
        runtime.start()

    assert runtime.is_running() is False
    assert dispatcher.should_stop is True
    assert dispatcher.stop_calls == 1
    assert manager.stop_calls == 1
    assert runtime.start() is True
    assert runtime.is_running() is True


def test_start_failure_preserves_primary_error_when_cleanup_fails(monkeypatch):
    runtime, dispatcher, manager, *_ = build_runtime()

    def fail_stop():
        dispatcher.stop_calls += 1
        raise RuntimeError("dispatcher cleanup failed")

    dispatcher.request_stop = fail_stop
    manager.stop_upload_executor = lambda: (_ for _ in ()).throw(
        RuntimeError("executor cleanup failed")
    )
    monkeypatch.setattr(
        runtime_module.threading,
        "Thread",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("primary failure")),
    )

    with pytest.raises(RuntimeError, match="primary failure"):
        runtime.start()


def test_partial_start_failure_retains_live_worker_until_matching_completion(
    monkeypatch,
):
    runtime, dispatcher, manager, _, ui_calls, stopped, _ = build_runtime()
    real_thread = threading.Thread
    target_entered = threading.Event()
    release_target = threading.Event()

    class PartialStartThread(real_thread):
        def __init__(self, target=None, name=None, daemon=None):
            def blocked_target():
                target_entered.set()
                release_target.wait(1)
                target()

            super().__init__(target=blocked_target, name=name, daemon=daemon)

        def start(self):
            super().start()
            assert target_entered.wait(1)
            raise RuntimeError("thread start reported failure")

    monkeypatch.setattr(runtime_module.threading, "Thread", PartialStartThread)

    with pytest.raises(RuntimeError, match="thread start reported failure"):
        runtime.start()

    assert runtime.is_running() is True
    assert dispatcher.should_stop is True
    assert manager.stop_calls == 1
    assert runtime.start() is False

    release_target.set()
    assert runtime.join(timeout=1) is True
    assert dispatcher.run_calls == []
    assert len(ui_calls) == 1
    callback, args, kwargs = ui_calls.pop()
    callback(*args, **kwargs)
    assert runtime.is_running() is False
    assert stopped == [True]


def test_stop_requests_dispatcher_wake_executor_and_logs(monkeypatch):
    runtime, dispatcher, manager, _, _, _, logs = build_runtime()
    wait_started = threading.Event()
    wait_finished = threading.Event()

    def wait_for_wake():
        wait_started.set()
        runtime._wake_event.wait(1)
        wait_finished.set()

    waiter = threading.Thread(target=wait_for_wake)
    waiter.start()
    assert wait_started.wait(1)

    runtime.request_stop()
    waiter.join(timeout=1)

    assert dispatcher.stop_calls == 1
    assert manager.stop_calls == 1
    assert wait_finished.is_set()
    assert "Queue stop requested" in logs[-1]


def test_force_check_is_consumed_by_exactly_one_pass(monkeypatch):
    runtime, dispatcher, _, _, _, _, _ = build_runtime()
    worker = RecordingThread(alive=True)
    monkeypatch.setattr(runtime_module.threading, "Thread", lambda **kwargs: worker)
    assert runtime.start() is True

    assert runtime.request_force_check() is True
    runtime._run_pass()
    runtime._run_pass()

    assert [call[2] for call in dispatcher.run_calls] == [True, False]
    assert runtime._wake_event.is_set() is False


def test_force_check_is_rejected_while_pass_is_active(monkeypatch):
    runtime, dispatcher, _, _, _, _, _ = build_runtime()
    worker = RecordingThread(alive=True)
    real_thread = threading.Thread
    monkeypatch.setattr(runtime_module.threading, "Thread", lambda **kwargs: worker)
    runtime.start()
    monkeypatch.setattr(runtime_module.threading, "Thread", real_thread)
    pass_started = threading.Event()
    release_pass = threading.Event()

    def block_pass(callbacks):
        pass_started.set()
        release_pass.wait(1)
        return {}

    dispatcher.run_hook = block_pass
    pass_thread = threading.Thread(target=runtime._run_pass)
    pass_thread.start()
    assert pass_started.wait(1)

    assert runtime.is_pass_active() is True
    assert runtime.request_force_check() is False
    release_pass.set()
    pass_thread.join(timeout=1)
    assert runtime.is_pass_active() is False


def test_force_check_rejects_idle_stopping_and_dead_workers(monkeypatch):
    runtime, dispatcher, _, *_ = build_runtime()
    assert runtime.request_force_check() is False

    worker = RecordingThread(alive=True)
    monkeypatch.setattr(runtime_module.threading, "Thread", lambda **kwargs: worker)
    runtime.start()
    dispatcher.should_stop = True
    assert runtime.request_force_check() is False

    dispatcher.should_stop = False
    worker.alive = False
    assert runtime.request_force_check() is False


def test_pass_error_boundary_logs_once_and_clears_active_state():
    dispatcher = FakeDispatcher()
    callback_calls = []

    def broken_callback():
        callback_calls.append(True)
        raise TypeError("callback defect")

    dispatcher.run_hook = lambda callbacks: broken_callback()
    runtime, _, _, activities, _, _, logs = build_runtime(dispatcher=dispatcher)

    assert runtime._run_pass() is None
    assert callback_calls == [True]
    assert logs == ["Error in queue check: callback defect"]
    assert activities[-1] == ("error", {"status": "Queue error"})
    assert runtime.is_pass_active() is False


def test_checking_activity_failure_clears_active_state():
    dispatcher = FakeDispatcher()
    activities = []
    logs = []

    def set_activity(activity, **kwargs):
        activities.append((activity, kwargs))
        if activity == "checking":
            raise RuntimeError("checking presentation failed")

    runtime = UploadQueueRuntime(
        dispatcher=dispatcher,
        upload_manager=FakeUploadManager(),
        entries_provider=lambda: ["entry"],
        callbacks_provider=lambda: {},
        activity_callback=set_activity,
        ui_call=lambda *args, **kwargs: True,
        stopped_callback=lambda: None,
        logger=logs.append,
    )

    assert runtime._run_pass() is None
    assert dispatcher.run_calls == []
    assert logs == ["Error in queue check: checking presentation failed"]
    assert activities[-1] == ("error", {"status": "Queue error"})
    assert runtime.is_pass_active() is False


def test_sleep_routes_next_check_through_activity_callback():
    runtime, dispatcher, _, activities, *_ = build_runtime()
    dispatcher.sleep_seconds = None

    runtime._sleep_until_next_check()

    assert activities[0][0] == "sleeping"
    assert activities[1] == (
        "sleeping",
        {"next_check": "Next check: 12:34:56"},
    )


def test_unexpected_loop_failure_logs_and_queues_matching_completion():
    runtime, dispatcher, _, _, ui_calls, _, logs = build_runtime()
    dispatcher.should_stop = False
    dispatcher.sleep_error = RuntimeError("sleep failed")
    dispatcher.sleep_seconds = 10

    runtime._worker_loop()

    assert logs == ["Upload queue worker stopped unexpectedly: sleep failed"]
    assert len(ui_calls) == 1
    assert ui_calls[0][0] == runtime._finish_worker
    assert ui_calls[0][1] == (threading.current_thread(),)


def test_completion_waits_for_matching_thread_and_ignores_stale(monkeypatch):
    runtime, _, _, _, ui_calls, stopped, _ = build_runtime()
    worker = RecordingThread(alive=True)
    stale = RecordingThread(alive=False)
    monkeypatch.setattr(runtime_module.threading, "Thread", lambda **kwargs: worker)
    runtime.start()

    runtime._finish_worker(stale)
    assert ui_calls == []
    assert runtime.is_running() is True

    runtime._finish_worker(worker)
    assert len(ui_calls) == 1
    assert stopped == []
    assert runtime.is_running() is True

    worker.alive = False
    callback, args, kwargs = ui_calls.pop()
    callback(*args, **kwargs)
    assert runtime.is_running() is False
    assert stopped == [True]

    callback(*args, **kwargs)
    assert stopped == [True]


def test_real_worker_completion_stays_published_until_ui_reconciliation():
    dispatcher = FakeDispatcher()
    dispatcher.run_hook = lambda callbacks: setattr(
        dispatcher,
        "should_stop",
        True,
    ) or {}
    queued = []
    completion_queued = threading.Event()
    release_worker = threading.Event()
    stopped = []

    def ui_call(func, *args, **kwargs):
        queued.append((func, args, kwargs))
        if threading.current_thread() is not threading.main_thread():
            completion_queued.set()
            release_worker.wait(1)
        return True

    runtime = UploadQueueRuntime(
        dispatcher=dispatcher,
        upload_manager=FakeUploadManager(),
        entries_provider=lambda: ["entry"],
        callbacks_provider=lambda: {},
        activity_callback=lambda *args, **kwargs: None,
        ui_call=ui_call,
        stopped_callback=lambda: stopped.append(True),
        sleep_increment_seconds=0.01,
    )

    assert runtime.start() is True
    assert completion_queued.wait(1)
    callback, args, kwargs = queued.pop(0)
    callback(*args, **kwargs)

    assert runtime.is_running() is True
    assert stopped == []
    assert len(queued) == 1

    release_worker.set()
    assert runtime.join(timeout=1) is True
    callback, args, kwargs = queued.pop(0)
    callback(*args, **kwargs)

    assert runtime.is_running() is False
    assert stopped == [True]


def test_join_uses_published_worker_without_unpublishing(monkeypatch):
    runtime, _, _, *_ = build_runtime()
    worker = RecordingThread(alive=True)
    monkeypatch.setattr(runtime_module.threading, "Thread", lambda **kwargs: worker)
    runtime.start()

    assert runtime.join(timeout=0.25) is False
    assert worker.join_calls == [0.25]
    assert runtime.is_running() is True

    worker.alive = False
    assert runtime.join(timeout=0.5) is True
    assert runtime.is_running() is True


def test_join_never_waits_on_current_thread():
    runtime, _, _, *_ = build_runtime()
    runtime._worker = threading.current_thread()

    assert runtime.join(timeout=0.25) is False
    assert runtime.is_running() is True
