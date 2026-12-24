import os
from datetime import datetime, timedelta

import pytest

from services.batch_uploader import SUPPORTED_BATCH_CALLBACKS
from services.upload_queue import (
    QueueEntry,
    UploadQueueConfig,
    UploadQueueDispatcher,
)
from utils.upload_utils import UploadOutcome


def test_queue_config_rejects_duplicate_enabled_folders(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()

    with pytest.raises(ValueError, match="Duplicate enabled queue folder"):
        UploadQueueConfig.normalize_entries([
            QueueEntry("one", str(folder), enabled=True),
            QueueEntry("two", str(folder), enabled=True),
        ])


def test_queue_config_allows_disabled_duplicate_folder(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()

    entries = UploadQueueConfig.normalize_entries([
        QueueEntry("one", str(folder), enabled=True),
        QueueEntry("two", str(folder), enabled=False),
    ])

    assert [entry.entry_id for entry in entries] == ["one", "two"]


class FakeBatchUploader:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def upload_folder(self, folder_path, callbacks=None, should_stop=None, upload_settings=None):
        self.calls.append((folder_path, upload_settings))
        callbacks = callbacks or {}
        result = self.results.pop(0)
        callbacks.get("on_batch_found", lambda *_: None)(result.get("total_files", 1))
        for event in result.get("events", []):
            callbacks["on_file_result"](*event)
        return result


class FakeUploadManager:
    def __init__(self, results):
        self.batch_uploader = FakeBatchUploader(results)
        self.cooldown = False
        self.cooldown_end = None

    def is_in_cooldown(self):
        return self.cooldown

    def get_cooldown_end_time(self):
        return self.cooldown_end


class FakeAuthManager:
    def __init__(self, playlists):
        self.playlists = playlists

    def get_playlist_id(self, title):
        return self.playlists.get(title)

    def get_playlist_label_for_id(self, playlist_id):
        for label, candidate_id in self.playlists.items():
            if candidate_id == playlist_id:
                return label
        return None


def test_queue_dispatcher_processes_entries_sequentially_with_entry_settings(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)
    entries = [
        QueueEntry("a", str(first), "First", "pl-1", "unlisted", "Gaming"),
        QueueEntry("b", str(second), "Second", "pl-2", "private", "Education"),
    ]

    result = dispatcher.run_once(entries)

    assert result["uploaded"] == 2
    assert manager.batch_uploader.calls == [
        (str(first), {"privacy_status": "unlisted", "playlist_id": "pl-1", "category": "Gaming"}),
        (str(second), {"privacy_status": "private", "playlist_id": "pl-2", "category": "Education"}),
    ]


def test_queue_dispatcher_stops_on_quota_result(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    manager = FakeUploadManager([
        {"success_count": 0, "quota_exceeded": True, "total_files": 1},
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)

    result = dispatcher.run_once([
        QueueEntry("a", str(first), "First", "pl-1"),
        QueueEntry("b", str(second), "Second", "pl-2"),
    ])

    assert result["quota_exceeded"] is True
    assert len(manager.batch_uploader.calls) == 1


def test_queue_dispatcher_notifies_quota_once(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 0, "quota_exceeded": True, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)
    notifications = []

    dispatcher.run_once(
        [QueueEntry("a", str(folder), "Clips", "pl-1")],
        callbacks={
            "on_quota_exceeded": lambda entry: notifications.append(entry.entry_id)
        },
    )

    assert notifications == ["a"]


def test_queue_dispatcher_does_not_upload_during_existing_cooldown(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    manager.cooldown = True
    manager.cooldown_end = datetime.now() + timedelta(hours=1)
    logs = []
    dispatcher = UploadQueueDispatcher(manager, None, logger=logs.append)

    result = dispatcher.run_once([
        QueueEntry("a", str(folder), "Clips", "pl-1"),
    ])

    assert result == {"quota_exceeded": True, "uploaded": 0, "entries_checked": 0}
    assert manager.batch_uploader.calls == []
    assert logs == ["Queue dispatch skipped: upload manager is already in cooldown"]


def test_queue_dispatcher_force_check_bypasses_existing_cooldown(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    manager.cooldown = True
    manager.cooldown_end = datetime.now() + timedelta(hours=1)
    logs = []
    dispatcher = UploadQueueDispatcher(manager, None, logger=logs.append)

    result = dispatcher.run_once(
        [QueueEntry("a", str(folder), "Clips", "pl-1", category="Gaming")],
        force_cooldown_check=True,
    )

    assert result == {"quota_exceeded": False, "uploaded": 1, "entries_checked": 1}
    assert manager.batch_uploader.calls == [
        (
            str(folder),
            {
                "privacy_status": "private",
                "playlist_id": "pl-1",
                "category": "Gaming",
                "ignore_cooldown": True,
            },
        )
    ]
    assert logs[0] == "Queue force check bypassing local cooldown"


def test_queue_dispatcher_logs_pass_and_entry_results(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "fail_count": 0, "skip_count": 0, "quota_exceeded": False, "total_files": 1},
    ])
    logs = []
    dispatcher = UploadQueueDispatcher(manager, None, logger=logs.append)

    dispatcher.run_once([
        QueueEntry("a", str(folder), "Clips", "pl-1"),
    ])

    assert any("Queue dispatch pass starting: 1 enabled of 1 configured entry" in log for log in logs)
    assert any("Queue entry dispatching: id=a" in log for log in logs)
    assert any("Queue entry completed: id=a, success=1" in log for log in logs)
    assert logs[-1] == "Queue dispatch pass finished: checked=1, uploaded=1, quota_exceeded=False"


def test_queue_dispatcher_skips_missing_playlist_entry(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)
    paused = []

    dispatcher.run_once(
        [
            QueueEntry("a", str(first), "Missing", None),
            QueueEntry("b", str(second), "Second", "pl-2"),
        ],
        callbacks={"on_entry_paused": lambda entry, reason: paused.append((entry.entry_id, reason))},
    )

    assert paused and paused[0][0] == "a"
    assert manager.batch_uploader.calls[0][0] == str(second)


def test_queue_dispatcher_resolves_unsaved_playlist_id_by_title(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 0, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(
        manager,
        None,
        auth_manager=FakeAuthManager({"Clips": "current-id"}),
    )

    dispatcher.run_once([
        QueueEntry("a", str(folder), "Clips", None),
    ])

    assert manager.batch_uploader.calls[0][0] == str(folder)
    assert manager.batch_uploader.calls[0][1]["playlist_id"] == "current-id"


def test_queue_dispatcher_does_not_retarget_a_missing_playlist_id(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])

    class PlaylistIdentityAuth(FakeAuthManager):
        def get_playlist_label_for_id(self, playlist_id):
            return None

    dispatcher = UploadQueueDispatcher(
        manager,
        None,
        auth_manager=PlaylistIdentityAuth({"Clips": "replacement-id"}),
    )
    paused = []

    dispatcher.run_once(
        [QueueEntry("a", str(folder), "Clips", "deleted-id")],
        callbacks={"on_entry_paused": lambda entry, reason: paused.append(reason)},
    )

    assert paused == ["Selected playlist is unavailable; entry needs attention."]
    assert manager.batch_uploader.calls == []


def test_queue_dispatcher_reports_review_required_without_stopping(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    review_event = (
        False,
        "Upload requires review",
        os.path.join(str(first), "a.mp4"),
        None,
        UploadOutcome.REVIEW_REQUIRED,
    )
    manager = FakeUploadManager([
        {"success_count": 0, "quota_exceeded": False, "total_files": 1, "events": [review_event]},
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)
    reviews = []

    dispatcher.run_once(
        [
            QueueEntry("a", str(first), "First", "pl-1"),
            QueueEntry("b", str(second), "Second", "pl-2"),
        ],
        callbacks={"on_entry_review": lambda entry, filepath, message: reviews.append((entry.entry_id, filepath))},
    )

    assert reviews == [("a", os.path.join(str(first), "a.mp4"))]
    assert [call[0] for call in manager.batch_uploader.calls] == [str(first), str(second)]


@pytest.mark.parametrize(
    ("callbacks", "error_type", "message"),
    [
        ({"unknown_event": lambda: None}, ValueError, "unknown_event"),
        ({"on_entry_start": "not callable"}, TypeError, "on_entry_start"),
    ],
)
def test_queue_dispatcher_rejects_invalid_callbacks_before_dispatch(
    tmp_path, callbacks, error_type, message
):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    dispatcher = UploadQueueDispatcher(manager, None)

    with pytest.raises(error_type, match=message):
        dispatcher.run_once(
            [QueueEntry("a", str(folder), "Clips", "pl-1")],
            callbacks=callbacks,
        )

    assert manager.batch_uploader.calls == []


def test_queue_sleep_rejects_unknown_callback_before_state_check():
    manager = FakeUploadManager([])
    dispatcher = UploadQueueDispatcher(manager, None)

    with pytest.raises(ValueError, match="unknown_event"):
        dispatcher.sleep_after_run({"unknown_event": lambda: None})


def test_queue_adapter_forwards_only_supported_batch_callbacks():
    manager = FakeUploadManager([])
    dispatcher = UploadQueueDispatcher(manager, None)
    entry = QueueEntry("a", "/watch", "Clips", "pl-1")
    refresh_client = lambda: None

    wrapped = dispatcher._wrap_callbacks(
        {
            "refresh_client": refresh_client,
            "on_entry_start": lambda queue_entry: None,
        },
        entry,
    )

    assert set(wrapped) == SUPPORTED_BATCH_CALLBACKS
    assert wrapped["refresh_client"] is refresh_client


def test_queue_callback_defect_clears_current_entry_before_propagating(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    event = (
        True,
        "Uploaded",
        os.path.join(str(folder), "clip.mp4"),
        "video-1",
        UploadOutcome.SUCCESS,
    )
    manager = FakeUploadManager([
        {
            "success_count": 1,
            "quota_exceeded": False,
            "total_files": 1,
            "events": [event],
        },
    ])
    dispatcher = UploadQueueDispatcher(manager, None)

    def broken_result_callback(*args):
        raise TypeError("result callback defect")

    with pytest.raises(TypeError, match="result callback defect"):
        dispatcher.run_once(
            [QueueEntry("a", str(folder), "Clips", "pl-1")],
            callbacks={"on_file_result": broken_result_callback},
        )

    assert dispatcher.current_entry_id is None


class ReloadingAuthManager(FakeAuthManager):
    """Starts with an empty cache, as after a failed startup fetch."""

    def __init__(self, fetch_results, playlists_after_fetch):
        super().__init__({"No Playlist": None})
        self.fetch_results = list(fetch_results)
        self.playlists_after_fetch = playlists_after_fetch
        self.fetch_calls = 0

    def fetch_playlists(self):
        self.fetch_calls += 1
        if self.fetch_results.pop(0):
            self.playlists = dict(self.playlists_after_fetch)
            return True
        return False


def test_queue_dispatcher_retries_after_failed_playlist_fetch_and_clears_pause(tmp_path):
    folder = tmp_path / "clips"
    folder.mkdir()
    manager = FakeUploadManager([
        {"success_count": 1, "quota_exceeded": False, "total_files": 1},
    ])
    auth = ReloadingAuthManager([False, True], {"No Playlist": None, "Clips": "pl-1"})
    dispatcher = UploadQueueDispatcher(manager, None, auth_manager=auth)
    paused = []
    started = []
    callbacks = {
        "on_entry_paused": lambda entry, reason: paused.append(reason),
        "on_entry_start": lambda entry: started.append(entry.entry_id),
    }
    # The startup load saved a pause because the fetch had failed.
    entry = QueueEntry(
        "a", str(folder), "Clips", "pl-1",
        paused_reason="Selected playlist is unavailable; entry needs attention.",
    )

    first = dispatcher.run_once([entry], callbacks=callbacks)
    second = dispatcher.run_once([entry], callbacks=callbacks)

    assert paused == [
        "Could not load playlists from YouTube; will retry on the next check."
    ]
    assert first["entries_checked"] == 0
    assert second["uploaded"] == 1
    assert started == ["a"]
    assert manager.batch_uploader.calls[0][1]["playlist_id"] == "pl-1"
    assert auth.fetch_calls == 2


def test_queue_dispatcher_reloads_playlists_at_most_once_per_pass(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    manager = FakeUploadManager([])
    auth = ReloadingAuthManager([True], {"No Playlist": None})
    dispatcher = UploadQueueDispatcher(manager, None, auth_manager=auth)
    paused = []

    dispatcher.run_once(
        [
            QueueEntry("a", str(first), "Deleted", "gone-1"),
            QueueEntry("b", str(second), "Deleted too", "gone-2"),
        ],
        callbacks={"on_entry_paused": lambda entry, reason: paused.append(reason)},
    )

    assert auth.fetch_calls == 1
    assert paused == ["Selected playlist is unavailable; entry needs attention."] * 2
    assert manager.batch_uploader.calls == []


@pytest.mark.parametrize("stop_scope, folders_tried", [("queue", 1), ("folder", 2)])
def test_queue_dispatcher_tries_other_folders_only_when_one_folder_failed(
    tmp_path, stop_scope, folders_tried
):
    entries = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        entries.append(QueueEntry(name, str(tmp_path / name), name, f"pl-{name}"))
    stopped = {"success_count": 0, "quota_exceeded": False, "total_files": 1,
               "stop_scope": stop_scope, "stop_message": "unavailable"}
    healthy = {"success_count": 1, "quota_exceeded": False, "total_files": 1}
    manager = FakeUploadManager([stopped, healthy])
    waiting = []

    UploadQueueDispatcher(manager, None).run_once(
        entries,
        callbacks={
            "on_uploads_waiting": lambda entry, scope: waiting.append(
                (entry.entry_id, scope)
            )
        },
    )

    assert len(manager.batch_uploader.calls) == folders_tried
    assert waiting == [("a", stop_scope)]
