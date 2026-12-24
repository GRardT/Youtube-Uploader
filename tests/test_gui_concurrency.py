import queue
import threading

import pytest

import gui as gui_module
from gui import YouTubeUploaderGUI
from services.upload_queue import QueueEntry


class FakeRoot:
    def __init__(self):
        self.ui_thread_id = threading.get_ident()
        self.after_calls = []
        self.reported = []
        self.quit_calls = 0
        self.destroy_calls = 0
        self.report_callback_exception = self._report

    def _report(self, exc_type, exc_value, exc_traceback):
        self.reported.append((exc_type, exc_value, exc_traceback))

    def after(self, delay, callback):
        assert threading.get_ident() == self.ui_thread_id
        self.after_calls.append((delay, callback))

    def quit(self):
        assert threading.get_ident() == self.ui_thread_id
        self.quit_calls += 1

    def destroy(self):
        assert threading.get_ident() == self.ui_thread_id
        self.destroy_calls += 1


class FakeButton:
    def __init__(self):
        self.state = None

    def config(self, state=None, **kwargs):
        if state is not None:
            self.state = state


class FakeVar:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeNotificationManager:
    def __init__(self):
        self.notifications = []

    def is_available(self):
        return True

    def show_notification(self, *args, **kwargs):
        self.notifications.append((args, kwargs))


class FakeQueueRuntime:
    def __init__(
        self,
        running=False,
        start_error=None,
        running_on_start_error=False,
    ):
        self.running = running
        self.start_error = start_error
        self.running_on_start_error = running_on_start_error
        self.start_calls = 0
        self.stop_calls = 0
        self.join_calls = []

    def is_running(self):
        return self.running

    def start(self):
        self.start_calls += 1
        if self.start_error:
            self.running = self.running_on_start_error
            raise self.start_error
        self.running = True
        return True

    def request_stop(self):
        self.stop_calls += 1

    def join(self, timeout=None):
        self.join_calls.append(timeout)
        return True


def build_ui_queue_stub():
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.root = FakeRoot()
    gui._ui_thread_id = threading.get_ident()
    gui._ui_event_queue = queue.Queue()
    gui._ui_event_pump_running = True
    return gui


def test_worker_ui_calls_are_fifo_and_never_schedule_tk_from_worker():
    gui = build_ui_queue_stub()
    visible = []
    persisted = []
    ui_thread_id = threading.get_ident()
    gui._append_to_runtime_log = persisted.append
    gui._append_to_log = lambda text: visible.append(
        ("log", text, threading.get_ident())
    )

    def fail_on_ui_thread():
        visible.append(("failure", None, threading.get_ident()))
        raise RuntimeError("queued callback failed")

    def worker_work():
        gui._ui_call(lambda: visible.append(("first", None, threading.get_ident())))
        gui._ui_call(fail_on_ui_thread)
        gui.log("worker log")
        gui._ui_call(lambda: visible.append(("last", None, threading.get_ident())))

    worker = threading.Thread(target=worker_work)
    worker.start()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert visible == []
    assert gui.root.after_calls == []
    assert len(persisted) == 1

    gui._drain_ui_calls()

    assert [item[0] for item in visible] == ["first", "failure", "log", "last"]
    assert all(item[2] == ui_thread_id for item in visible)
    assert "worker log" in visible[2][1]
    assert isinstance(gui.root.reported[0][1], RuntimeError)
    assert gui.root.after_calls and gui.root.after_calls[-1][0] == 50


def test_tray_show_and_exit_reach_tk_only_through_main_thread(monkeypatch):
    gui = build_ui_queue_stub()
    restored = []

    class WindowManager:
        def restore_from_tray(self):
            restored.append(threading.get_ident())

    class UploadManager:
        def stop_upload_executor(self):
            pass

        def join_upload_executor(self, timeout=None):
            return True

    class StateManager:
        def __init__(self):
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    class TrayManager:
        def __init__(self):
            self.stop_calls = 0

        def stop(self):
            assert threading.get_ident() == gui.root.ui_thread_id
            self.stop_calls += 1

    gui.window_manager = WindowManager()
    gui.upload_manager = UploadManager()
    gui.state_manager = StateManager()
    gui.system_tray_manager = TrayManager()
    gui.queue_runtime = FakeQueueRuntime()
    gui.playlist_sort_thread = None
    gui._request_playlist_sort_stop = lambda: None
    gui._request_queue_stop = lambda: None

    show_worker = threading.Thread(target=gui._on_show_window)
    show_worker.start()
    show_worker.join(timeout=2)
    assert restored == []
    assert gui.root.after_calls == []

    gui._drain_ui_calls()
    assert restored == [gui.root.ui_thread_id]
    gui.root.after_calls.clear()

    exit_worker = threading.Thread(target=gui._on_quit_app)
    exit_worker.start()
    exit_worker.join(timeout=2)
    assert gui.root.quit_calls == 0
    assert gui.root.after_calls == []

    monkeypatch.setattr(
        gui_module.sys,
        "exit",
        lambda code: (_ for _ in ()).throw(SystemExit(code)),
    )
    with pytest.raises(SystemExit) as exit_info:
        gui._drain_ui_calls()

    assert exit_info.value.code == 0
    assert gui.root.quit_calls == 1
    assert gui.root.destroy_calls == 1
    assert gui.system_tray_manager.stop_calls == 1
    assert gui.state_manager.close_calls == 1


def build_lifecycle_stub(
    running=False,
    start_error=None,
    running_on_start_error=False,
):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.queue_runtime = FakeQueueRuntime(
        running=running,
        start_error=start_error,
        running_on_start_error=running_on_start_error,
    )
    gui.start_button = FakeButton()
    gui.stop_button = FakeButton()
    gui.force_check_button = FakeButton()
    gui.status_var = FakeVar()
    gui.next_check_var = FakeVar()
    gui.progress_var = FakeVar(0)
    gui.logs = []
    gui.log = gui.logs.append
    gui.edit_states = []
    gui._set_queue_edit_controls_enabled = gui.edit_states.append
    gui._request_queue_stop = lambda: gui.logs.append("stop requested")

    def immediate_ui_call(func, *args, **kwargs):
        func(*args, **kwargs)
        return True

    gui._ui_call = immediate_ui_call
    return gui


def test_stop_waits_for_matching_worker_completion_before_restart():
    gui = build_lifecycle_stub(running=True)

    gui._on_stop_watching()

    assert gui.queue_runtime.is_running() is True
    assert gui.start_button.state == "disabled"
    assert gui.stop_button.state == "disabled"
    assert gui.force_check_button.state == "disabled"
    assert gui.edit_states[-1] is False
    assert gui.status_var.get() == "Stopping upload queue safely..."

    gui._on_start_watching()
    assert "Started watching upload queue" not in gui.logs
    assert gui.logs[-1] == (
        "Start ignored; upload queue worker is still active or stopping"
    )

    gui.queue_runtime.running = False
    gui._on_queue_runtime_stopped()

    assert gui.queue_runtime.is_running() is False
    assert gui.start_button.state == "normal"
    assert gui.stop_button.state == "disabled"
    assert gui.force_check_button.state == "disabled"
    assert gui.edit_states[-1] is True
    assert gui.status_var.get() == "Stopped"


def test_runtime_start_failure_restores_stopped_presentation():
    gui = build_lifecycle_stub(
        running=False,
        start_error=RuntimeError("thread start failed"),
    )

    with pytest.raises(RuntimeError, match="thread start failed"):
        gui._start_queue_worker()

    assert gui.queue_runtime.is_running() is False
    assert gui.start_button.state == "normal"
    assert gui.edit_states[-1] is True


def test_partial_runtime_start_failure_keeps_controls_stopping_until_completion():
    gui = build_lifecycle_stub(
        running=False,
        start_error=RuntimeError("thread start reported failure"),
        running_on_start_error=True,
    )

    with pytest.raises(RuntimeError, match="thread start reported failure"):
        gui._start_queue_worker()

    assert gui.queue_runtime.is_running() is True
    assert gui.start_button.state == "disabled"
    assert gui.stop_button.state == "disabled"
    assert gui.force_check_button.state == "disabled"
    assert gui.edit_states[-1] is False
    assert gui.status_var.get() == "Could not start upload queue"

    gui.queue_runtime.running = False
    gui._on_queue_runtime_stopped()

    assert gui.start_button.state == "normal"
    assert gui.edit_states[-1] is True


@pytest.mark.parametrize(
    ("handler_name", "variable_name", "mirror_name", "preference_key"),
    [
        (
            "_on_notify_when_empty_changed",
            "notify_when_empty_var",
            "_notify_when_empty_enabled",
            "notify_when_empty",
        ),
        (
            "_on_notify_upload_success_changed",
            "notify_upload_success_var",
            "_notify_upload_success_enabled",
            "notify_upload_success",
        ),
        (
            "_on_notify_upload_failed_changed",
            "notify_upload_failed_var",
            "_notify_upload_failed_enabled",
            "notify_upload_failed",
        ),
        (
            "_on_notify_quota_exceeded_changed",
            "notify_quota_exceeded_var",
            "_notify_quota_exceeded_enabled",
            "notify_quota_exceeded",
        ),
        (
            "_on_notify_batch_complete_changed",
            "notify_batch_complete_var",
            "_notify_batch_complete_enabled",
            "notify_batch_complete",
        ),
    ],
)
def test_notification_handlers_update_worker_mirrors_immediately(
    handler_name, variable_name, mirror_name, preference_key
):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    setattr(gui, variable_name, FakeVar(True))
    setattr(gui, mirror_name, False)
    saved = []
    gui._save_preference = lambda key, value: saved.append((key, value))
    gui.log = lambda message: None
    gui.notification_manager = FakeNotificationManager()

    getattr(gui, handler_name)()

    assert getattr(gui, mirror_name) is True
    assert saved == [(preference_key, True)]


def test_queue_notification_callback_never_reads_tk_variable():
    class ForbiddenTkVar:
        def get(self):
            raise AssertionError("worker read a Tk variable")

    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.notify_when_empty_var = ForbiddenTkVar()
    gui._notify_when_empty_enabled = True
    gui.notification_manager = FakeNotificationManager()
    gui._set_queue_entry_status = lambda *args, **kwargs: None
    gui._refresh_upload_summary = lambda *args, **kwargs: None
    gui._with_discord_notification_counts = lambda message, folder=None: message
    gui.log = lambda message: None
    entry = QueueEntry(
        "entry-id",
        "C:\\Videos",
        "No Playlist",
        None,
        "private",
        "Gaming",
    )
    callback = gui._build_queue_callbacks()["on_entry_empty"]
    errors = []

    def invoke():
        try:
            callback(entry)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=invoke)
    worker.start()
    worker.join(timeout=2)

    assert errors == []
    assert len(gui.notification_manager.notifications) == 1


def test_constructor_initializes_and_wires_ui_event_pump_after_widgets(monkeypatch):
    appended_logs = []

    class ConstructorRoot(FakeRoot):
        def __init__(self):
            super().__init__()
            self.widgets_ready = False
            self.scheduled_after_widgets = []

        def title(self, value):
            pass

        def geometry(self, value):
            pass

        def protocol(self, name, callback):
            pass

        def after(self, delay, callback):
            super().after(delay, callback)
            self.scheduled_after_widgets.append(self.widgets_ready)

    root = ConstructorRoot()

    class FileManager:
        def set_logger(self, logger):
            self.logger = logger

    class UploadManager(FileManager):
        def start_upload_recovery(self):
            self.recovery_started = True

    class NotificationManager:
        def __init__(self, log_callback=None):
            self.log_callback = log_callback

    class DialogManager:
        pass

    class WindowsIntegration:
        def __init__(self, log_callback=None):
            pass

        def configure_shutdown_ordering(self):
            pass

    class TrayManager:
        def __init__(self, **kwargs):
            self.callbacks = kwargs

        def setup(self):
            pass

    class WindowManager:
        def __init__(self, **kwargs):
            pass

        def minimize_to_tray(self):
            pass

    def setup_widgets(gui):
        gui.root.widgets_ready = True

    monkeypatch.setattr(gui_module.tk, "Tk", lambda: root)
    monkeypatch.setattr(gui_module, "NotificationManager", NotificationManager)
    monkeypatch.setattr(gui_module, "DialogManager", DialogManager)
    monkeypatch.setattr(gui_module, "WindowsIntegration", WindowsIntegration)
    monkeypatch.setattr(gui_module, "SystemTrayManager", TrayManager)
    monkeypatch.setattr(gui_module, "WindowManager", WindowManager)
    monkeypatch.setattr(
        YouTubeUploaderGUI,
        "_set_window_icon",
        lambda self: self.log("startup log before widgets"),
    )
    monkeypatch.setattr(YouTubeUploaderGUI, "_setup_gui_components", setup_widgets)
    monkeypatch.setattr(YouTubeUploaderGUI, "_check_incomplete_uploads", lambda self: None)
    monkeypatch.setattr(YouTubeUploaderGUI, "_populate_playlist_dropdown", lambda self: None)
    monkeypatch.setattr(YouTubeUploaderGUI, "_load_preferences", lambda self: None)
    monkeypatch.setattr(
        YouTubeUploaderGUI, "_show_interrupted_playlist_sort_warning", lambda self: None
    )
    monkeypatch.setattr(
        YouTubeUploaderGUI, "_apply_automation_preferences", lambda self: None
    )
    monkeypatch.setattr(
        YouTubeUploaderGUI, "_append_to_runtime_log", lambda self, line: None
    )
    monkeypatch.setattr(
        YouTubeUploaderGUI, "_append_to_log", lambda self, line: appended_logs.append(line)
    )

    upload_manager = UploadManager()
    gui = YouTubeUploaderGUI(object(), FileManager(), object(), upload_manager)

    assert isinstance(gui._ui_event_queue, queue.Queue)
    assert gui._ui_event_pump_running is True
    assert root.scheduled_after_widgets == [True]
    assert gui._ui_event_queue.qsize() == 1

    gui._drain_ui_calls()

    assert "startup log before widgets" in appended_logs[0]
    assert upload_manager.recovery_started is True
