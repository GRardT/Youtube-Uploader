import queue
import threading
from datetime import datetime, timedelta

import pytest

from gui import YouTubeUploaderGUI
from services.playlist_sort_planner import (
    PlaylistItemSnapshot,
    PlaylistMove,
    PlaylistSortAnalysis,
    PlaylistSortResult,
    PlaylistSortStatus,
)
from services.upload_queue import QueueEntry
from utils.upload_utils import UploadOutcome


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeAuthManager:
    def __init__(self, playlists=None):
        self.playlists = dict(playlists or {"No Playlist": None})

    def get_playlist_id(self, title):
        return self.playlists.get(title)

    def get_playlist_titles(self):
        return list(self.playlists.keys())

    def get_playlist_name_for_label(self, label):
        return label

    def get_playlist_label_for_id(self, playlist_id):
        if not playlist_id:
            return "No Playlist"
        for label, candidate_id in self.playlists.items():
            if candidate_id == playlist_id:
                return label
        return None


class FakeStateManager:
    def __init__(self):
        self.preferences = {}
        self.set_calls = []
        self.jobs = {}

    def get_active_upload_job(self, filepath):
        return self.jobs.get(filepath)

    def get_recoverable_upload_jobs(self):
        return []

    def get_upload_recovery_jobs(self):
        return list(self.jobs.values())

    def get_preference(self, key, default=None):
        return self.preferences.get(key, default)

    def set_preference(self, key, value):
        self.preferences[key] = value
        self.set_calls.append((key, value))


class FakeUploadManager:
    def __init__(self):
        self.privacy = None
        self.playlist_id = None
        self.category = None
        self.executor_idle = True

    def set_privacy(self, privacy):
        self.privacy = privacy

    def set_playlist(self, playlist_id):
        self.playlist_id = playlist_id

    def set_category(self, category):
        self.category = category

    def join_upload_executor(self, timeout=None):
        return self.executor_idle


class FakeDialogManager:
    def __init__(self):
        self.error_calls = []
        self.directory = None
        self.directory_calls = 0
        self.yes_no_response = True
        self.warning_calls = []
        self.info_calls = []

    def show_error(self, title, message):
        self.error_calls.append((title, message))

    def show_warning(self, title, message):
        self.warning_calls.append((title, message))

    def show_info(self, title, message):
        self.info_calls.append((title, message))

    def ask_directory(self, title=None):
        self.directory_calls += 1
        return self.directory

    def ask_yes_no(self, title, message):
        return self.yes_no_response


class FakeTree:
    def __init__(self, selection=()):
        self._selection = tuple(selection)

    def selection(self):
        return self._selection


class FakeButton:
    def __init__(self):
        self.state = "normal"
        self.text = None

    def config(self, **kwargs):
        if "state" in kwargs:
            self.state = kwargs["state"]
        if "text" in kwargs:
            self.text = kwargs["text"]


class FakeCombo(FakeButton):
    def __init__(self, values=None):
        super().__init__()
        self.values = tuple(values or ())
        self.current_calls = []

    def cget(self, key):
        if key == "values":
            return self.values
        raise KeyError(key)

    def current(self, index):
        self.current_calls.append(index)


class FakeProgressBar:
    def __init__(self):
        self.mode = "determinate"
        self.started = False
        self.interval = None
        self.config_calls = []

    def config(self, **kwargs):
        self.config_calls.append(kwargs)
        if "mode" in kwargs:
            self.mode = kwargs["mode"]

    def start(self, interval=None):
        self.started = True
        self.interval = interval

    def stop(self):
        self.started = False


class FakeRoot:
    def __init__(self):
        self.after_calls = []

    def after(self, delay, callback):
        self.after_calls.append((delay, callback))
        return len(self.after_calls)


class FakeQueueRuntime:
    def __init__(self):
        self.running = False
        self.force_check_result = True
        self.force_check_calls = 0

    def is_running(self):
        return self.running

    def request_force_check(self):
        self.force_check_calls += 1
        return self.force_check_result


def build_queue_gui_stub():
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.folder_path_var = FakeVar("C:\\Videos\\First")
    gui.playlist_var = FakeVar("First")
    gui.privacy_var = FakeVar("unlisted")
    gui.category_var = FakeVar("Gaming")
    gui.auth_manager = FakeAuthManager({"No Playlist": None, "First": "pl-1", "Second": "pl-2"})
    gui.upload_manager = FakeUploadManager()
    gui.state_manager = FakeStateManager()
    gui.dialog_manager = FakeDialogManager()
    gui.queue_lock = threading.RLock()
    gui.queue_entries = []
    gui.current_queue_entry_id = None
    gui.queue_tree = FakeTree()
    gui.queue_runtime = FakeQueueRuntime()
    gui.status_var = FakeVar()
    gui.next_check_var = FakeVar()
    gui.progress_var = FakeVar(0)
    gui.progress_bar = FakeProgressBar()
    gui.root = FakeRoot()
    gui._applying_queue_entry = False
    gui.queue_add_button = FakeButton()
    gui.queue_save_button = FakeButton()
    gui.queue_toggle_button = FakeButton()
    gui.queue_up_button = FakeButton()
    gui.queue_down_button = FakeButton()
    gui.queue_delete_button = FakeButton()
    gui.queue_clear_button = FakeButton()
    gui.folder_entry = FakeButton()
    gui.browse_button = FakeButton()
    gui.privacy_combo = FakeCombo()
    gui.playlist_combo = FakeCombo(["No Playlist", "First", "Second"])
    gui.refresh_playlists_button = FakeButton()
    gui.match_folder_button = FakeButton()
    gui.create_playlist_button = FakeButton()
    gui.sort_playlist_button = FakeButton()
    gui.start_button = FakeButton()
    gui.upload_file_button = FakeButton()
    gui.category_combo = FakeCombo()
    gui.force_check_button = FakeButton()
    gui.saved_preferences = []
    gui.persist_calls = 0
    gui.refresh_calls = 0
    gui.summary_calls = []
    gui.logs = []
    gui.log = gui.logs.append
    gui.queue_activity_message = ""
    gui._notify_when_empty_enabled = False
    gui._notify_upload_success_enabled = False
    gui._notify_upload_failed_enabled = False
    gui._review_notifications = {}
    gui._announced_upload_waits = set()
    gui._notify_quota_exceeded_enabled = False
    gui._notify_batch_complete_enabled = False
    gui.playlist_sort_active = False
    gui.playlist_sort_thread = None
    gui.playlist_sort_stop_event = threading.Event()
    def save_preference(key, value):
        gui.saved_preferences.append((key, value))
        gui.state_manager.set_preference(key, value)

    gui._save_preference = save_preference
    gui._persist_queue_entries = lambda: setattr(gui, "persist_calls", gui.persist_calls + 1)
    gui._refresh_queue_table = lambda: setattr(gui, "refresh_calls", gui.refresh_calls + 1)
    gui._refresh_upload_summary = lambda folder=None: gui.summary_calls.append(folder)
    def immediate_ui_call(func, *args, **kwargs):
        func(*args, **kwargs)
        return True

    gui._ui_call = immediate_ui_call
    return gui


def test_queue_activity_updates_visible_queue_state():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]

    gui._set_queue_activity(
        "uploading",
        status="Uploading 1 of 2: clip.mp4",
        next_check="Queue active: uploading 1/2",
        progress=40,
        entry_id=first.entry_id,
        row_status="Uploading 1/2",
        force_check_enabled=False,
    )

    assert gui.status_var.get() == "Uploading 1 of 2: clip.mp4"
    assert gui.next_check_var.get() == "Queue active: uploading 1/2"
    assert gui.progress_var.get() == 40
    assert gui.progress_bar.mode == "determinate"
    assert gui.progress_bar.started is False
    assert gui.queue_entries[0].last_status == "Uploading 1/2"
    assert gui.force_check_button.state == "disabled"


def test_queue_activity_active_mode_shows_moving_bar_and_elapsed_status():
    gui = build_queue_gui_stub()

    gui._set_queue_activity(
        "uploading",
        status="Uploading media 1 of 1: clip.mp4",
        progress_mode="active",
    )

    assert gui.progress_bar.mode == "indeterminate"
    assert gui.progress_bar.started is True
    assert gui.progress_bar.interval == 80
    assert gui.queue_activity_elapsed_enabled is True
    assert gui.root.after_calls

    gui.queue_activity_started_at = datetime.now() - timedelta(seconds=65)
    _, tick = gui.root.after_calls[-1]
    tick()

    assert gui.status_var.get() == (
        "Uploading media 1 of 1: clip.mp4 (waiting 01:05)"
    )


def test_repeated_queue_activity_for_same_file_preserves_elapsed_timer():
    gui = build_queue_gui_stub()

    gui._set_queue_activity(
        "processing",
        status="Processing on YouTube 1 of 1: clip.mp4",
        progress_mode="active",
        entry_id="first-id",
        activity_file="C:\\Videos\\First\\clip.mp4",
    )
    original_started_at = gui.queue_activity_started_at
    original_token = gui.queue_activity_token
    original_after_count = len(gui.root.after_calls)

    gui._set_queue_activity(
        "processing",
        status="Processing on YouTube 1 of 1: clip.mp4",
        progress_mode="active",
        entry_id="first-id",
        activity_file="C:\\Videos\\First\\clip.mp4",
    )

    assert gui.queue_activity_started_at == original_started_at
    assert gui.queue_activity_token == original_token
    assert len(gui.root.after_calls) == original_after_count


def test_queue_activity_resets_when_activity_or_file_changes():
    gui = build_queue_gui_stub()
    first_file = "C:\\Videos\\First\\clip.mp4"

    gui._set_queue_activity(
        "uploading media",
        progress_mode="active",
        entry_id="first-id",
        activity_file=first_file,
    )
    first_token = gui.queue_activity_token

    gui._set_queue_activity(
        "processing",
        progress_mode="active",
        entry_id="first-id",
        activity_file=first_file,
    )

    assert gui.queue_activity_token == first_token + 1
    processing_token = gui.queue_activity_token

    gui._set_queue_activity(
        "processing",
        progress_mode="active",
        entry_id="first-id",
        activity_file="C:\\Videos\\First\\next.mp4",
    )

    assert gui.queue_activity_token == processing_token + 1


def test_queue_activity_restarts_same_key_after_timer_was_stopped():
    gui = build_queue_gui_stub()
    activity_file = "C:\\Videos\\First\\clip.mp4"

    gui._set_queue_activity(
        "uploading media",
        progress_mode="active",
        entry_id="first-id",
        activity_file=activity_file,
    )
    gui._set_queue_activity("uploading media", progress=50, progress_mode="percent")
    stopped_token = gui.queue_activity_token

    gui._set_queue_activity(
        "uploading media",
        progress_mode="active",
        entry_id="first-id",
        activity_file=activity_file,
    )

    assert gui.queue_activity_elapsed_enabled is True
    assert gui.queue_activity_token == stopped_token + 1


def test_queue_activity_percent_and_idle_modes_stop_moving_bar():
    gui = build_queue_gui_stub()
    gui._set_queue_activity(
        "uploading",
        status="Uploading media 1 of 1: clip.mp4",
        progress_mode="active",
    )

    gui._set_queue_activity("uploading", progress=42, progress_mode="percent")

    assert gui.progress_bar.started is False
    assert gui.progress_bar.mode == "determinate"
    assert gui.progress_var.get() == 42
    assert gui.status_var.get() == "Uploading media 1 of 1: clip.mp4"
    assert gui.queue_activity_elapsed_enabled is False

    gui._set_queue_activity("completed", progress_mode="idle")

    assert gui.progress_bar.started is False
    assert gui.progress_bar.mode == "determinate"
    assert gui.progress_var.get() == 0


def test_queue_upload_phase_callback_uses_active_mode_until_real_progress():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    callbacks = gui._build_queue_callbacks()

    callbacks["on_upload_phase"](
        first,
        "C:\\Videos\\First\\clip.mp4",
        0,
        1,
        "uploading",
        "Uploading staged snapshot",
        {"job_id": "job-1"},
    )

    assert gui.status_var.get() == "Uploading media 1 of 1: clip.mp4"
    assert gui.next_check_var.get() == "Queue active: uploading media 1/1"
    assert gui.progress_bar.mode == "indeterminate"
    assert gui.progress_bar.started is True
    assert gui.queue_entries[0].last_status == "Uploading media 1/1"

    callbacks["on_progress"](first, 0, 1, 55)

    assert gui.progress_bar.mode == "determinate"
    assert gui.progress_bar.started is False
    assert gui.progress_var.get() == 55


def test_queue_processing_phase_updates_share_timer_with_remote_acceptance():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    callbacks = gui._build_queue_callbacks()
    filepath = "C:\\Videos\\First\\clip.mp4"

    callbacks["on_upload_phase"](
        first, filepath, 0, 1, "remote_accepted", None, {"job_id": "job-1"}
    )
    original_started_at = gui.queue_activity_started_at
    original_token = gui.queue_activity_token
    original_after_count = len(gui.root.after_calls)

    callbacks["on_upload_phase"](
        first, filepath, 0, 1, "processing", None, {"job_id": "job-1"}
    )

    assert gui.queue_activity_started_at == original_started_at
    assert gui.queue_activity_token == original_token
    assert len(gui.root.after_calls) == original_after_count


@pytest.mark.parametrize('outcome', [UploadOutcome.RETRY_SCHEDULED, UploadOutcome.DUPLICATE])
def test_queue_file_result_uses_required_typed_outcome_for_skip(outcome):
    gui = build_queue_gui_stub()
    entry = QueueEntry(
        "first-id",
        "C:\\Videos\\First",
        "First",
        "pl-1",
        "unlisted",
        "Gaming",
    )
    gui.queue_entries = [entry]
    callback = gui._build_queue_callbacks()["on_file_result"]

    callback(
        entry,
        False,
        "Waiting until later.",
        "C:\\Videos\\First\\clip.mp4",
        None,
        outcome,
    )

    assert gui.logs == ["Skipped: Waiting until later."]
    assert gui.queue_entries[0].last_status == "Skipped"


def test_queue_review_notifies_once_and_keeps_review_status():
    from types import SimpleNamespace

    gui = build_queue_gui_stub()
    entry = QueueEntry('first-id', 'C:\\Videos\\First', 'First', 'pl-1')
    gui.queue_entries = [entry]
    notifications = []
    gui._notify_upload_failed_enabled = True
    gui.notification_manager = SimpleNamespace(
        show_notification=lambda *args, **kwargs: notifications.append(args)
    )
    filepath = 'C:\\Videos\\First\\clip.mp4'
    job = {'job_id': 'job-1', 'phase': 'review_required', 'updated_at': 'revision-1'}
    gui.state_manager.jobs[filepath] = job
    callback = gui._build_queue_callbacks()['on_file_result']

    for _ in range(2):
        callback(entry, False, 'Local copy failed', filepath, None, UploadOutcome.REVIEW_REQUIRED)
    assert len(notifications) == 1
    assert notifications[0][0] == 'Upload Needs Review'
    assert gui.queue_entries[0].last_status == 'Recovery review'
    assert not any(log.startswith('Failed:') for log in gui.logs)

    job['updated_at'] = 'revision-2'
    callback(entry, False, 'Local copy failed', filepath, None, UploadOutcome.REVIEW_REQUIRED)
    assert len(notifications) == 2


def test_startup_reviews_do_not_reannounce_on_queue_scan():
    from types import SimpleNamespace

    gui = build_queue_gui_stub()
    filepath = 'C:\\Videos\\First\\clip.mp4'
    gui.state_manager.jobs[filepath] = {
        'job_id': 'job-1', 'phase': 'review_required', 'updated_at': 'old-revision'
    }
    notifications = []
    gui._notify_upload_failed_enabled = True
    gui.notification_manager = SimpleNamespace(
        show_notification=lambda *args, **kwargs: notifications.append(args)
    )
    gui._check_incomplete_uploads()
    gui._notify_upload_review_once(filepath, 'Old failure')
    assert notifications == []
    assert any('requiring explicit recovery review' in log for log in gui.logs)


def test_force_check_reports_already_active_queue_pass_without_setting_event():
    gui = build_queue_gui_stub()
    gui.queue_runtime.running = True
    gui.queue_runtime.force_check_result = False
    gui.queue_activity_message = "Processing on YouTube 1 of 13: clip.mp4"

    gui._on_force_check()

    assert gui.status_var.get() == "Processing on YouTube 1 of 13: clip.mp4"
    assert gui.queue_runtime.force_check_calls == 1
    assert gui.logs[-1] == (
        "Force check ignored; Processing on YouTube 1 of 13: clip.mp4"
    )


def test_force_check_sets_event_when_worker_is_sleeping_between_passes():
    gui = build_queue_gui_stub()
    gui.queue_runtime.running = True
    gui._log_queue_snapshot = lambda context: gui.logs.append(f"snapshot:{context}")

    gui._on_force_check()

    assert gui.queue_runtime.force_check_calls == 1
    assert gui.logs[0] == "Force check triggered by user"
    assert gui.logs[1] == "snapshot:force check"


def test_add_entry_selects_folder_and_appends_new_selected_entry():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.dialog_manager.directory = "C:\\Videos\\Second"
    gui.state_manager.preferences["playlist_folder_pairs"] = {
        "c:\\videos\\second": "Second"
    }

    gui._on_add_queue_entry()

    assert [entry.folder_path for entry in gui.queue_entries] == [
        "C:\\Videos\\First",
        "C:\\Videos\\Second",
    ]
    assert gui.queue_entries[0].entry_id == first.entry_id
    assert gui.queue_entries[1].playlist_id == "pl-2"
    assert gui.queue_entries[1].playlist_title == "Second"
    assert gui.queue_entries[1].privacy_status == "unlisted"
    assert gui.queue_entries[1].category == "Gaming"
    assert gui.current_queue_entry_id == gui.queue_entries[1].entry_id
    assert gui.folder_path_var.get() == "C:\\Videos\\Second"
    assert gui.playlist_var.get() == "Second"
    assert gui.dialog_manager.error_calls == []
    assert gui.state_manager.preferences["playlist_folder_pairs"][
        "c:\\videos\\second"
    ] == "Second"


def test_add_entry_rejects_duplicate_folder_without_mutating_selected_entry_or_controls():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.dialog_manager.directory = "C:\\Videos\\First"
    gui.playlist_var.set("Second")

    gui._on_add_queue_entry()

    assert gui.queue_entries == [first]
    assert gui.current_queue_entry_id == first.entry_id
    assert gui.folder_path_var.get() == "C:\\Videos\\First"
    assert gui.playlist_var.get() == "Second"
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert gui.dialog_manager.error_calls
    assert "Duplicate enabled queue folder" in gui.dialog_manager.error_calls[-1][1]


def test_save_selected_updates_selected_entry_without_appending():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.folder_path_var.set("C:\\Videos\\Renamed")
    gui.playlist_var.set("Second")
    gui.privacy_var.set("private")
    gui.category_var.set("Education")

    gui._on_save_selected_queue_entry()

    assert len(gui.queue_entries) == 1
    assert gui.queue_entries[0].entry_id == first.entry_id
    assert gui.queue_entries[0].folder_path == "C:\\Videos\\Renamed"
    assert gui.queue_entries[0].playlist_id == "pl-2"
    assert gui.queue_entries[0].privacy_status == "private"
    assert gui.queue_entries[0].category == "Education"


def test_selected_queue_entry_auto_updates_when_playlist_changes():
    gui = build_queue_gui_stub()
    first = QueueEntry(
        "first-id",
        "C:\\Videos\\First",
        "First",
        "pl-1",
        "unlisted",
        "Gaming",
        paused_reason="Needs attention",
        last_status="Paused",
        last_checked_at="2026-06-26T20:00:00",
    )
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.playlist_var.set("Second")

    gui._on_playlist_changed()

    updated = gui.queue_entries[0]
    assert updated.entry_id == first.entry_id
    assert updated.playlist_title == "Second"
    assert updated.playlist_id == "pl-2"
    assert updated.folder_path == first.folder_path
    assert updated.privacy_status == first.privacy_status
    assert updated.category == first.category
    assert updated.paused_reason is None
    assert updated.last_status == "Paused"
    assert updated.last_checked_at == "2026-06-26T20:00:00"
    assert gui.status_var.get() == "Queue entry updated"
    assert any("Updated queue entry" in message and "playlist: First -> Second" in message for message in gui.logs)
    assert gui.persist_calls == 1
    assert gui.refresh_calls == 1
    assert gui.state_manager.preferences["playlist_folder_pairs"]["c:\\videos\\first"] == "Second"


def test_selected_queue_entry_auto_updates_when_privacy_and_category_change():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))

    gui.privacy_var.set("private")
    gui._on_privacy_changed()
    gui.category_var.set("Education")
    gui._on_category_changed()

    assert gui.queue_entries[0].privacy_status == "private"
    assert gui.queue_entries[0].category == "Education"
    assert any("privacy: unlisted -> private" in message for message in gui.logs)
    assert any("category: Gaming -> Education" in message for message in gui.logs)
    assert gui.persist_calls == 2
    assert gui.refresh_calls == 2


def test_selected_queue_entry_auto_updates_when_folder_is_browsed():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.dialog_manager.directory = "C:\\Videos\\Renamed"

    gui._on_browse_folder()

    assert gui.queue_entries[0].folder_path == "C:\\Videos\\Renamed"
    assert any("folder: C:\\Videos\\First -> C:\\Videos\\Renamed" in message for message in gui.logs)
    assert gui.summary_calls[-1] is None


def test_auto_sync_ignores_noop_control_change():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))

    changed = gui._sync_selected_queue_entry_from_controls()

    assert changed is False
    assert gui.queue_entries == [first]
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert not any("Updated queue entry" in message for message in gui.logs)


def test_auto_sync_ignores_values_applied_from_selected_row():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.playlist_var.set("Second")
    gui._applying_queue_entry = True

    changed = gui._sync_selected_queue_entry_from_controls()

    assert changed is False
    assert gui.queue_entries == [first]
    assert gui.persist_calls == 0
    assert not any("Updated queue entry" in message for message in gui.logs)


def test_auto_sync_rejects_duplicate_enabled_folder_without_corrupting_queue():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    second = QueueEntry("second-id", "C:\\Videos\\Second", "Second", "pl-2", "unlisted", "Gaming")
    gui.queue_entries = [first, second]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.folder_path_var.set("C:\\Videos\\Second")

    changed = gui._sync_selected_queue_entry_from_controls()

    assert changed is False
    assert gui.queue_entries == [first, second]
    assert gui.dialog_manager.error_calls
    assert "Duplicate enabled queue folder" in gui.dialog_manager.error_calls[-1][1]
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0


def test_auto_sync_is_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True
    gui.playlist_var.set("Second")

    changed = gui._sync_selected_queue_entry_from_controls()

    assert changed is False
    assert gui.queue_entries == [first]
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert gui.status_var.get() == ""
    assert not any("Stop watching before editing" in message for message in gui.logs)


def test_shared_setting_handlers_are_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True
    gui.playlist_var.set("Second")
    gui.privacy_var.set("private")
    gui.category_var.set("Education")

    gui._on_playlist_changed()
    gui._on_privacy_changed()
    gui._on_category_changed()

    assert gui.queue_entries == [first]
    assert gui.upload_manager.playlist_id is None
    assert gui.upload_manager.privacy is None
    assert gui.upload_manager.category is None
    assert gui.saved_preferences == []
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert gui.logs.count("Stop watching before editing the upload queue.") == 3


def test_browse_folder_is_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True
    gui.dialog_manager.directory = "C:\\Videos\\Second"

    gui._on_browse_folder()

    assert gui.dialog_manager.directory_calls == 0
    assert gui.folder_path_var.get() == "C:\\Videos\\First"
    assert gui.queue_entries == [first]
    assert gui.saved_preferences == []
    assert gui.summary_calls == []
    assert gui.persist_calls == 0
    assert gui.status_var.get() == "Stop watching before editing the upload queue."


def test_playlist_actions_are_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    gui.queue_runtime.running = True

    gui._on_match_folder_playlist()
    gui._on_create_playlist_from_folder()
    gui._on_refresh_playlists()
    gui._on_sort_playlist()

    assert gui.logs.count("Stop watching before editing the upload queue.") == 4
    assert gui.refresh_playlists_button.state == "normal"
    assert gui.create_playlist_button.state == "normal"
    assert gui.sort_playlist_button.state == "normal"


def test_active_playlist_sort_button_requests_safe_stop():
    gui = build_queue_gui_stub()
    gui.playlist_sort_active = True

    gui._on_sort_playlist()

    assert gui.playlist_sort_stop_event.is_set()
    assert gui.sort_playlist_button.state == "disabled"
    assert gui.sort_playlist_button.text == "Stopping..."
    assert gui.status_var.get() == "Stopping playlist sort safely..."


def test_playlist_sort_is_blocked_while_upload_executor_is_active():
    gui = build_queue_gui_stub()
    gui.upload_manager.executor_idle = False

    gui._on_sort_playlist()

    assert gui.playlist_sort_active is False
    assert gui.dialog_manager.warning_calls[-1][0] == 'Upload Work Active'


def test_playlist_sort_runs_analysis_confirmation_and_typed_completion():
    class SortManager(FakeUploadManager):
        def __init__(self):
            super().__init__()
            self.calls = []
            self.finished = threading.Event()

        def sort_playlist_with_verification(self, playlist_id, **kwargs):
            self.calls.append((playlist_id, kwargs))
            item = PlaylistItemSnapshot('item-b', 'video-b', 'B', 0)
            move = PlaylistMove('item-b', 'video-b', 'B', 0, 1)
            analysis = PlaylistSortAnalysis(
                playlist_id, (item,), ('item-b',), (move,), 1
            )
            assert kwargs['confirm_callback'](analysis)
            self.finished.set()
            return PlaylistSortResult(
                PlaylistSortStatus.COMPLETED,
                'Playlist sorted and verified.',
                1,
                1,
                1,
                True,
            )

    gui = build_queue_gui_stub()
    gui.upload_manager = SortManager()
    gui._ui_thread_id = threading.get_ident()
    gui._ui_event_queue = queue.Queue()
    gui._ui_event_pump_running = True
    gui._ui_call = YouTubeUploaderGUI._ui_call.__get__(gui)

    gui._on_sort_playlist()
    for _ in range(200):
        gui._drain_ui_calls()
        if gui.upload_manager.finished.is_set() and not gui.playlist_sort_active:
            break
        threading.Event().wait(0.01)

    assert gui.upload_manager.calls[0][0] == 'pl-1'
    assert gui.playlist_sort_active is False
    assert gui.sort_playlist_button.text == 'Sort Playlist'
    assert gui.dialog_manager.info_calls
    assert 'Accepted updates: 1' in gui.dialog_manager.info_calls[-1][1]


def test_interrupted_playlist_sort_marker_shows_one_startup_warning():
    gui = build_queue_gui_stub()
    gui.state_manager.get_playlist_sort_markers = lambda: {
        'playlist-id': {
            'playlist_title': 'Archive',
            'accepted_updates': 3,
            'planned_updates': 8,
            'reason': 'rate_limit',
        }
    }

    gui._show_interrupted_playlist_sort_warning()

    assert len(gui.dialog_manager.warning_calls) == 1
    title, message = gui.dialog_manager.warning_calls[0]
    assert title == 'Interrupted Playlist Sort'
    assert 'Archive: 3/8 accepted' in message
    assert 'rescan YouTube' in message


def test_add_entry_is_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    gui.queue_runtime.running = True

    gui._on_add_queue_entry()

    assert gui.queue_entries == []
    assert gui.persist_calls == 0
    assert gui.status_var.get() == "Stop watching before editing the upload queue."
    assert gui.logs[-1] == "Stop watching before editing the upload queue."


def test_save_selected_is_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True
    gui.playlist_var.set("Second")

    gui._on_save_selected_queue_entry()

    assert gui.queue_entries == [first]
    assert gui.persist_calls == 0
    assert gui.status_var.get() == "Stop watching before editing the upload queue."


def test_toggle_move_delete_and_clear_are_blocked_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    second = QueueEntry("second-id", "C:\\Videos\\Second", "Second", "pl-2", "unlisted", "Gaming")
    gui.queue_entries = [first, second]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True

    gui._on_toggle_queue_entry()
    gui._move_selected_queue_entry(1)
    gui._on_delete_queue_entry()
    gui._on_clear_queue()

    assert gui.queue_entries == [first, second]
    assert gui.persist_calls == 0
    assert gui.refresh_calls == 0
    assert not gui.dialog_manager.error_calls
    assert gui.logs.count("Stop watching before editing the upload queue.") == 4


def test_queue_selection_still_applies_controls_while_queue_worker_is_running():
    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.queue_runtime.running = True

    gui._on_queue_selection_changed()

    assert gui.folder_path_var.get() == "C:\\Videos\\First"
    assert gui.playlist_var.get() == "First"
    assert gui.upload_manager.playlist_id == "pl-1"
    assert gui.persist_calls == 1
    assert not any("Stop watching before editing" in message for message in gui.logs)


def test_queue_edit_buttons_disable_and_reenable_together():
    gui = build_queue_gui_stub()
    buttons = [
        gui.queue_add_button,
        gui.queue_save_button,
        gui.queue_toggle_button,
        gui.queue_up_button,
        gui.queue_down_button,
        gui.queue_delete_button,
        gui.queue_clear_button,
        gui.browse_button,
        gui.refresh_playlists_button,
        gui.match_folder_button,
        gui.create_playlist_button,
        gui.sort_playlist_button,
    ]
    readonly_controls = [
        gui.privacy_combo,
        gui.playlist_combo,
        gui.category_combo,
    ]

    gui._set_queue_edit_controls_enabled(False)
    assert all(button.state == "disabled" for button in buttons)
    assert all(control.state == "disabled" for control in readonly_controls)
    assert gui.folder_entry.state == "readonly"

    gui._set_queue_edit_controls_enabled(True)
    assert all(button.state == "normal" for button in buttons)
    assert all(control.state == "readonly" for control in readonly_controls)
    assert gui.folder_entry.state == "normal"


class RunNowThread:
    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


def test_playlist_refresh_does_not_overwrite_entry_selected_during_refresh(monkeypatch):
    import ui.upload_settings_panel as settings_panel

    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    second = QueueEntry("second-id", "C:\\Videos\\Second", "Second", "pl-2", "unlisted", "Gaming")
    gui.queue_entries = [first, second]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))

    def fetch_while_user_selects_second():
        # The user selects the second entry before the fetch returns.
        gui.queue_tree = FakeTree((second.entry_id,))
        gui.current_queue_entry_id = second.entry_id
        gui.folder_path_var.set(second.folder_path)
        gui.playlist_var.set("Second")
        return True

    gui.auth_manager.fetch_playlists = fetch_while_user_selects_second
    gui.playlist_combo.configure = lambda values: None
    monkeypatch.setattr(settings_panel.threading, "Thread", RunNowThread)

    gui._on_refresh_playlists()

    assert gui.queue_entries[1].playlist_id == "pl-2"
    assert gui.queue_entries[1].playlist_title == "Second"
    assert gui.playlist_var.get() == "Second"
    assert gui.status_var.get() == "Playlists refreshed"


def test_playlist_refresh_restores_playlist_when_selection_is_unchanged(monkeypatch):
    import ui.upload_settings_panel as settings_panel

    gui = build_queue_gui_stub()
    first = QueueEntry("first-id", "C:\\Videos\\First", "First", "pl-1", "unlisted", "Gaming")
    gui.queue_entries = [first]
    gui.current_queue_entry_id = first.entry_id
    gui.queue_tree = FakeTree((first.entry_id,))
    gui.auth_manager.fetch_playlists = lambda: True
    gui.playlist_combo.configure = lambda values: None
    monkeypatch.setattr(settings_panel.threading, "Thread", RunNowThread)

    gui._on_refresh_playlists()

    assert gui.playlist_var.get() == "First"
    assert gui.upload_manager.playlist_id == "pl-1"
    assert gui.queue_entries[0].playlist_id == "pl-1"


def test_waiting_uploads_notify_once_per_problem_until_an_upload_succeeds():
    from types import SimpleNamespace

    gui = build_queue_gui_stub()
    entry = QueueEntry('first-id', 'C:\\Videos\\First', 'First', 'pl-1')
    gui.queue_entries = [entry]
    notifications = []
    gui._notify_upload_failed_enabled = True
    gui.notification_manager = SimpleNamespace(
        show_notification=lambda *args, **kwargs: notifications.append(args)
    )
    callbacks = gui._build_queue_callbacks()

    for _ in range(3):
        callbacks['on_uploads_waiting'](entry, 'queue')
    assert len(notifications) == 1
    assert gui.queue_entries[0].last_status == 'Waiting for YouTube'

    for _ in range(3):
        callbacks['on_uploads_waiting'](entry, 'folder')
    assert len(notifications) == 2
    assert 'drive is full' in notifications[1][1]
    assert gui.queue_entries[0].last_status == 'Waiting for folder'

    callbacks['on_file_result'](
        entry, True, 'Uploaded', 'C:\\Videos\\First\\clip.mp4', 'video', UploadOutcome.SUCCESS
    )
    callbacks['on_uploads_waiting'](entry, 'queue')
    assert len(notifications) == 3
