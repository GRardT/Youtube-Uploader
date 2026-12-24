import os
import queue
import threading

import gui as gui_module
from gui import YouTubeUploaderGUI


class StrictRoot:
    def __init__(self):
        self.after_calls = []
        self.ui_thread_id = threading.get_ident()
        self.report_callback_exception = None

    def after(self, delay, callback):
        assert threading.get_ident() == self.ui_thread_id
        self.after_calls.append((delay, callback))


class FakeDialogManager:
    def __init__(self, filepath, root):
        self.filepath = filepath
        self.root = root
        self.error_calls = []

    def ask_video_file(self, title=None):
        return self.filepath

    def show_error(self, title, message):
        assert threading.get_ident() == self.root.ui_thread_id
        self.error_calls.append((title, message))


class FakeButton:
    def __init__(self):
        self.states = []

    def config(self, state=None):
        self.states.append(state)


class FakeVar:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeUploadManager:
    def upload_video(self, filepath, progress_callback=None):
        raise RuntimeError("upload exploded")


class FakeNotificationManager:
    def __init__(self):
        self.notifications = []

    def show_notification(self, *args, **kwargs):
        self.notifications.append((args, kwargs))


def test_single_upload_error_dialog_is_scheduled_on_ui_thread(monkeypatch, tmp_path):
    real_thread_class = threading.Thread
    started_threads = []

    class TrackingThread:
        def __init__(self, target=None, daemon=None):
            self._thread = real_thread_class(target=target, daemon=daemon)

        def start(self):
            started_threads.append(self._thread)
            self._thread.start()

    monkeypatch.setattr(gui_module.threading, "Thread", TrackingThread)
    filepath = tmp_path / "video.mp4"
    filepath.write_bytes(b"video")
    root = StrictRoot()
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.root = root
    gui._ui_thread_id = threading.get_ident()
    gui._ui_event_queue = queue.Queue()
    gui._ui_event_pump_running = True
    gui.dialog_manager = FakeDialogManager(str(filepath), root)
    gui.upload_file_button = FakeButton()
    gui.folder_path_var = FakeVar(str(tmp_path))
    gui.status_var = FakeVar()
    gui.progress_var = FakeVar()
    gui._notify_quota_exceeded_enabled = False
    gui._notify_upload_failed_enabled = False
    gui.upload_manager = FakeUploadManager()
    gui.notification_manager = FakeNotificationManager()
    gui.logs = []
    gui.log = gui.logs.append
    gui._refresh_upload_summary = lambda watch_folder=None: None

    gui._on_upload_single_file()
    started_threads[0].join(timeout=2)

    # The worker only enqueues Python callbacks; Tk is untouched until the
    # main thread explicitly drains the UI queue.
    assert not root.after_calls
    assert gui.dialog_manager.error_calls == []
    gui._drain_ui_calls()

    assert gui.dialog_manager.error_calls == [
        ("Upload Error", "An error occurred during upload:\n\nupload exploded")
    ]
    assert root.after_calls
    assert os.path.basename(str(filepath)) in gui.logs[0]
