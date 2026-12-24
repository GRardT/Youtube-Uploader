import pytest
import threading
import tkinter as tk

import config
import gui as gui_module
from gui import YouTubeUploaderGUI


class FakeDialogManager:
    def __init__(self, answer=True):
        self.answer = answer
        self.confirm_calls = []

    def ask_yes_no(self, title, message):
        self.confirm_calls.append((title, message))
        return self.answer


class FakeRoot:
    def __init__(self):
        self.quit_calls = 0
        self.destroy_calls = 0

    def after(self, delay, callback):
        callback()

    def quit(self):
        self.quit_calls += 1

    def destroy(self):
        self.destroy_calls += 1


class FakeTrayManager:
    def __init__(self):
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1


class FakeWorkerThread:
    def __init__(self, alive=True):
        self.alive = alive
        self.join_calls = []

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.join_calls.append(timeout)
        self.alive = False


class FakeQueueRuntime:
    def __init__(self, running=False, join_result=True, start_result=True):
        self.running = running
        self.join_result = join_result
        self.start_result = start_result
        self.stop_calls = 0
        self.start_calls = 0
        self.join_calls = []

    def is_running(self):
        return self.running

    def request_stop(self):
        self.stop_calls += 1

    def start(self):
        self.start_calls += 1
        if self.start_result:
            self.running = True
        return self.start_result

    def join(self, timeout=None):
        self.join_calls.append(timeout)
        return self.join_result


class FakeEvent:
    def __init__(self):
        self.set_calls = 0
        self.clear_calls = 0
        self.is_set_value = False

    def set(self):
        self.set_calls += 1
        self.is_set_value = True

    def clear(self):
        self.clear_calls += 1
        self.is_set_value = False

    def is_set(self):
        return self.is_set_value


class FakeUploadManager:
    def __init__(self, join_result=True):
        self.stop_calls = 0
        self.reset_calls = 0
        self.join_result = join_result
        self.join_calls = []

    def stop_upload_executor(self):
        self.stop_calls += 1

    def reset_upload_executor_stop(self):
        self.reset_calls += 1

    def join_upload_executor(self, timeout=None):
        self.join_calls.append(timeout)
        return self.join_result


class FakeStateManager:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class FakeButton:
    def __init__(self):
        self.states = []

    def config(self, state=None):
        self.states.append(state)


class FakeVar:
    def __init__(self):
        self.value = None

    def set(self, value):
        self.value = value


def build_gui_stub(
    dialog_answer=True,
    queue_running=False,
    queue_idle=True,
    executor_idle=True,
):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.dialog_manager = FakeDialogManager(answer=dialog_answer)
    gui.root = FakeRoot()
    gui.system_tray_manager = FakeTrayManager()
    gui.queue_runtime = FakeQueueRuntime(
        running=queue_running,
        join_result=queue_idle,
    )
    gui.upload_manager = FakeUploadManager(join_result=executor_idle)
    gui.state_manager = FakeStateManager()
    gui.playlist_sort_active = False
    gui.playlist_sort_thread = None
    gui.logs = []
    gui.log = gui.logs.append
    return gui


def test_exit_button_does_not_prompt_when_watcher_is_idle():
    gui = build_gui_stub()
    quit_calls = []
    gui._quit_application = lambda: quit_calls.append(True)

    gui._on_exit_button()

    assert gui.dialog_manager.confirm_calls == []
    assert quit_calls == [True]
    assert gui.logs == ["Exiting application..."]


def test_exit_button_prompts_when_queue_worker_is_busy():
    gui = build_gui_stub(
        dialog_answer=True,
        queue_running=True,
    )
    quit_calls = []
    gui._quit_application = lambda: quit_calls.append(True)

    gui._on_exit_button()

    assert len(gui.dialog_manager.confirm_calls) == 1
    title, message = gui.dialog_manager.confirm_calls[0]
    assert title == "Confirm Exit"
    assert "folder check or upload" in message
    assert quit_calls == [True]


def test_exit_button_cancel_does_not_quit_when_busy():
    gui = build_gui_stub(
        dialog_answer=False,
        queue_running=True,
    )
    quit_calls = []
    gui._quit_application = lambda: quit_calls.append(True)

    gui._on_exit_button()

    assert len(gui.dialog_manager.confirm_calls) == 1
    assert quit_calls == []
    assert gui.logs == []


def test_exit_button_prompts_when_playlist_sort_is_active():
    gui = build_gui_stub(dialog_answer=True)
    gui.playlist_sort_active = True
    quit_calls = []
    gui._quit_application = lambda: quit_calls.append(True)

    gui._on_exit_button()

    assert len(gui.dialog_manager.confirm_calls) == 1
    assert quit_calls == [True]


def test_quit_application_stops_queue_and_executor_and_closes_state(monkeypatch):
    gui = build_gui_stub(queue_running=True)

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(gui_module.sys, "exit", fake_exit)

    with pytest.raises(SystemExit) as exit_info:
        gui._quit_application()

    assert exit_info.value.code == 0
    assert gui.queue_runtime.stop_calls == 1
    assert gui.queue_runtime.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]
    assert gui.upload_manager.stop_calls == 1
    assert gui.upload_manager.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]
    assert gui.state_manager.close_calls == 1
    assert gui.system_tray_manager.stop_calls == 1
    assert gui.root.quit_calls == 1
    assert gui.root.destroy_calls == 1


def test_quit_application_leaves_state_open_when_executor_is_not_idle(monkeypatch):
    gui = build_gui_stub(executor_idle=False)

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(gui_module.sys, "exit", fake_exit)

    with pytest.raises(SystemExit) as exit_info:
        gui._quit_application()

    assert exit_info.value.code == 0
    assert gui.upload_manager.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]
    assert gui.state_manager.close_calls == 0


def test_quit_application_leaves_state_open_when_queue_does_not_stop(monkeypatch):
    gui = build_gui_stub(queue_running=True, queue_idle=False)

    monkeypatch.setattr(
        gui_module.sys,
        "exit",
        lambda code: (_ for _ in ()).throw(SystemExit(code)),
    )

    with pytest.raises(SystemExit) as exit_info:
        gui._quit_application()

    assert exit_info.value.code == 0
    assert gui.queue_runtime.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]
    assert gui.upload_manager.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]
    assert gui.state_manager.close_calls == 0


def test_quit_application_safely_stops_and_joins_playlist_sort(monkeypatch):
    sort_thread = FakeWorkerThread(alive=True)
    gui = build_gui_stub()
    gui.playlist_sort_active = True
    gui.playlist_sort_thread = sort_thread
    gui.playlist_sort_stop_event = FakeEvent()
    gui.sort_playlist_button = type(
        'SortButton', (), {'config': lambda self, **kwargs: None}
    )()
    gui.status_var = FakeVar()

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(gui_module.sys, "exit", fake_exit)

    with pytest.raises(SystemExit):
        gui._quit_application()

    assert gui.playlist_sort_stop_event.set_calls == 1
    assert sort_thread.join_calls == [config.CLEANUP_TIMEOUT_SECONDS]


def test_clear_queue_while_running_is_blocked():
    class FakeVar:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

        def get(self):
            return self.value

    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.dialog_manager = FakeDialogManager(answer=True)
    gui.start_button = FakeButton()
    gui.stop_button = FakeButton()
    gui.force_check_button = FakeButton()
    gui.queue_lock = threading.RLock()
    queue_entry = object()
    gui.queue_entries = [queue_entry]
    gui.current_queue_entry_id = "entry-1"
    gui.stop_requested = False
    gui.persist_calls = 0
    gui.refresh_calls = 0
    gui.status_var = FakeVar()
    gui.logs = []
    gui.log = gui.logs.append
    gui._queue_is_running = lambda: True
    gui._request_queue_stop = lambda: setattr(gui, "stop_requested", True)
    gui._persist_queue_entries = lambda: setattr(gui, "persist_calls", gui.persist_calls + 1)
    gui._refresh_queue_table = lambda: setattr(gui, "refresh_calls", gui.refresh_calls + 1)

    gui._on_clear_queue()

    assert gui.stop_requested is False
    assert gui.start_button.states == []
    assert gui.stop_button.states == []
    assert gui.force_check_button.states == []
    assert gui.queue_entries == [queue_entry]
    assert gui.current_queue_entry_id == "entry-1"
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert gui.dialog_manager.confirm_calls == []
    assert gui.status_var.get() == "Stop watching before editing the upload queue."


def test_queue_stop_delegates_to_runtime():
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.queue_runtime = FakeQueueRuntime()

    gui._request_queue_stop()

    assert gui.queue_runtime.stop_calls == 1


def test_start_queue_worker_delegates_to_runtime_and_locks_editing():
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.queue_runtime = FakeQueueRuntime()
    edit_states = []
    gui._set_queue_edit_controls_enabled = edit_states.append

    assert gui._start_queue_worker() is True

    assert gui.queue_runtime.start_calls == 1
    assert edit_states == [False]
