import time
from datetime import datetime, timedelta
import json
from pathlib import Path

import config
import pytest

import state_manager as state_manager_module
from state_manager import StateManager


def configure_state_files(monkeypatch, tmp_path):
    state_paths = {
        "UPLOAD_HISTORY_FILE": tmp_path / "upload_history.json",
        "UPLOAD_STATE_FILE": tmp_path / "upload_state.json",
        "QUOTA_STATE_FILE": tmp_path / "quota_state.json",
        "PLAYLIST_SORT_STATE_FILE": tmp_path / "playlist_sort_state.json",
        "USER_PREFERENCES_FILE": tmp_path / "user_preferences.json",
        "UPLOAD_JOB_DB_FILE": tmp_path / "upload_jobs.sqlite3",
        "UPLOAD_STATE_BACKUP_DIR": tmp_path / "state-backups",
    }

    for key, path in state_paths.items():
        monkeypatch.setattr(config, key, str(path))

    return state_paths


@pytest.fixture
def configured_state_files(monkeypatch, tmp_path):
    return configure_state_files(monkeypatch, tmp_path)


def test_initializes_empty_state_when_files_missing(configured_state_files):
    manager = StateManager()

    assert manager.upload_history == {}
    assert manager.upload_states == {}
    assert manager.quota_state == {}
    assert manager.playlist_sort_state == {
        'schema_version': 2,
        'playlists': {},
    }
    assert manager.get_all_preferences()["playlist_folder_pairs"] == {}
    assert manager.get_upload_queue() == {'entries': [], 'current_entry_id': None}


def test_upload_queue_preferences_round_trip(configured_state_files):
    manager = StateManager()
    queue = {
        'entries': [{
            'entry_id': 'entry-1',
            'folder_path': 'C:/Videos/Game',
            'playlist_title': 'Game',
            'playlist_id': 'playlist-1',
            'privacy_status': 'unlisted',
            'category': 'Gaming',
            'enabled': True,
            'paused_reason': None,
            'last_status': 'ready',
            'last_checked_at': '2026-06-26T10:00:00',
        }],
        'current_entry_id': 'entry-1',
    }

    manager.save_upload_queue(queue)
    reloaded = StateManager()

    assert reloaded.get_upload_queue() == queue


def test_corrupted_history_creates_backup_and_fails_closed(configured_state_files):
    history_path = Path(config.UPLOAD_HISTORY_FILE)
    history_path.write_text("{invalid json", encoding="utf-8")

    with pytest.raises(Exception, match="Corrupted safety state"):
        StateManager()
    backups = list(history_path.parent.glob("upload_history.json.corrupt.*"))

    assert backups, "Expected corrupted history backup to be created"
    assert history_path.exists()


def test_schema_invalid_history_creates_backup_and_fails_closed(configured_state_files):
    history_path = Path(config.UPLOAD_HISTORY_FILE)
    history_path.write_text(
        '{"hash": {"filename": "video.mp4"}}', encoding="utf-8"
    )

    with pytest.raises(Exception, match="Schema-invalid safety state"):
        StateManager()

    assert list(history_path.parent.glob("upload_history.json.invalid.*"))
    assert history_path.exists()


def test_get_upload_count_for_date_counts_only_matching_valid_dates(configured_state_files):
    manager = StateManager()
    today = datetime.now().date()
    yesterday = today - timedelta(days=1)

    manager.upload_history = {
        "hash-today-1": {"filename": "a.mp4", "upload_date": datetime.now().isoformat(), "video_id": "1"},
        "hash-today-2": {"filename": "b.mp4", "upload_date": datetime.now().replace(hour=0).isoformat(), "video_id": "2"},
        "hash-yesterday": {"filename": "c.mp4", "upload_date": datetime.combine(yesterday, datetime.min.time()).isoformat(), "video_id": "3"},
        "hash-invalid": {"filename": "d.mp4", "upload_date": "not-a-date", "video_id": "4"},
        "hash-missing": {"filename": "e.mp4", "video_id": "5"},
    }

    assert manager.get_upload_count_for_date(today) == 2
    assert manager.get_upload_count_for_date(yesterday) == 1


def wait_for_clock_tick():
    """Wait for a new timestamp: the Windows clock can repeat for about 15 ms."""
    started = datetime.now()
    while datetime.now() <= started:
        time.sleep(0.001)


def test_observed_upload_window_uses_limit_and_success_boundaries(
    configured_state_files,
):
    manager = StateManager()

    assert manager.get_upload_count_since_resume() is None

    manager.record_quota_hit(reason="uploadLimitExceeded")
    wait_for_clock_tick()
    manager.record_completed_upload(None, "hash-1", "one.mp4", "video-1", None)
    manager.record_completed_upload(None, "hash-2", "two.mp4", "video-2", None)

    assert manager.get_upload_count_since_resume() == 2
    first_window_start = manager.quota_state["upload_window_started_at"]
    first_limit_hit = manager.quota_state["last_upload_limit_hit"]

    manager.record_quota_hit(reason="quotaExceeded")
    manager.record_completed_upload(None, "hash-3", "three.mp4", "video-3", None)

    assert manager.quota_state["last_upload_limit_hit"] == first_limit_hit
    assert manager.quota_state["upload_window_started_at"] == first_window_start
    assert manager.get_upload_count_since_resume() == 3

    manager.record_quota_hit(reason="dailyUploadLimitExceeded")
    manager.record_quota_hit(reason="dailyUploadLimitExceeded")
    wait_for_clock_tick()

    assert manager.get_upload_count_since_resume() == 3

    manager.record_completed_upload(None, "hash-4", "four.mp4", "video-4", None)

    assert manager.quota_state["upload_window_started_at"] != first_window_start
    assert manager.get_upload_count_since_resume() == 1

    reloaded = StateManager()
    assert reloaded.get_upload_count_since_resume() == 1


def test_statistics_reports_only_active_quota_cooldown(configured_state_files):
    manager = StateManager()
    manager.quota_state = {
        "last_quota_hit": (
            datetime.now()
            - timedelta(
                hours=config.QUOTA_COOLDOWN_HOURS,
                minutes=config.QUOTA_COOLDOWN_BUFFER_MINUTES + 1,
            )
        ).isoformat()
    }

    assert manager.get_statistics()["in_quota_cooldown"] is False

    manager.quota_state = {"last_quota_hit": datetime.now().isoformat()}

    assert manager.get_statistics()["in_quota_cooldown"] is True


FULL_COOLDOWN = timedelta(
    hours=config.QUOTA_COOLDOWN_HOURS,
    minutes=config.QUOTA_COOLDOWN_BUFFER_MINUTES,
)
RECHECK = timedelta(minutes=config.QUOTA_RECHECK_INTERVAL_MINUTES)


def assert_close(actual, expected):
    assert abs(actual - expected) < timedelta(seconds=5)


def set_previous_quota_hit(manager, ago, started_ago=None):
    manager.quota_state = {
        "last_quota_hit": (datetime.now() - ago).isoformat(),
    }
    if started_ago is not None:
        manager.quota_state["quota_cooldown_started_at"] = (
            datetime.now() - started_ago
        ).isoformat()


def test_first_quota_hit_waits_full_cooldown(configured_state_files):
    manager = StateManager()

    assert manager.get_quota_cooldown_end() is None

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert_close(manager.get_quota_cooldown_end(), datetime.now() + FULL_COOLDOWN)


def test_failed_retry_after_cooldown_rechecks_soon(configured_state_files):
    manager = StateManager()
    ago = FULL_COOLDOWN + timedelta(minutes=1)
    set_previous_quota_hit(manager, ago)
    first_hit = manager.quota_state["last_quota_hit"]

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert manager.quota_state["quota_cooldown_started_at"] == first_hit
    assert_close(manager.get_quota_cooldown_end(), datetime.now() + RECHECK)

    # The next failed recheck keeps the same cooldown start.
    set_previous_quota_hit(manager, RECHECK, started_ago=ago + RECHECK)
    started = manager.quota_state["quota_cooldown_started_at"]
    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert manager.quota_state["quota_cooldown_started_at"] == started
    assert_close(manager.get_quota_cooldown_end(), datetime.now() + RECHECK)
    assert StateManager().get_quota_cooldown_end() == manager.get_quota_cooldown_end()


def test_quota_hit_during_cooldown_keeps_original_end(configured_state_files):
    manager = StateManager()
    set_previous_quota_hit(manager, timedelta(hours=2))
    expected_end = (
        datetime.fromisoformat(manager.quota_state["last_quota_hit"]) + FULL_COOLDOWN
    )

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert manager.get_quota_cooldown_end() == expected_end


def test_quota_hit_after_successful_upload_starts_full_cooldown(
    configured_state_files,
):
    manager = StateManager()
    set_previous_quota_hit(manager, FULL_COOLDOWN + timedelta(minutes=1))
    manager.record_completed_upload(None, "hash-1", "one.mp4", "video-1", None)

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert_close(manager.get_quota_cooldown_end(), datetime.now() + FULL_COOLDOWN)


def test_quota_hit_long_after_previous_starts_full_cooldown(configured_state_files):
    manager = StateManager()
    set_previous_quota_hit(manager, timedelta(days=3))

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert_close(manager.get_quota_cooldown_end(), datetime.now() + FULL_COOLDOWN)


def add_accepted_upload(manager, ago, tmp_path):
    store = manager.upload_job_store
    job, _ = store.create_or_get_job(
        str(tmp_path / f"clip-{ago.total_seconds()}.mp4"),
        origin="queue",
        privacy_status="unlisted",
    )
    with store._transaction():
        store._insert_event(
            job["job_id"],
            "remote_accepted",
            "YouTube returned a video ID",
            None,
            created_at=(datetime.now() - ago).isoformat(),
        )


def test_upload_limit_cooldown_counts_from_burst_start(configured_state_files, tmp_path):
    manager = StateManager()
    add_accepted_upload(manager, timedelta(hours=25), tmp_path)  # outside the window
    add_accepted_upload(manager, timedelta(minutes=40), tmp_path)
    add_accepted_upload(manager, timedelta(minutes=10), tmp_path)
    burst_start = datetime.now() - timedelta(minutes=40)

    manager.record_quota_hit(reason="uploadLimitExceeded")

    assert_close(manager.get_quota_cooldown_end(), burst_start + FULL_COOLDOWN)


def test_api_quota_hit_counts_from_the_hit(configured_state_files, tmp_path):
    manager = StateManager()
    add_accepted_upload(manager, timedelta(minutes=40), tmp_path)

    manager.record_quota_hit(reason="quotaExceeded")

    assert_close(manager.get_quota_cooldown_end(), datetime.now() + FULL_COOLDOWN)


def test_failed_early_retry_rechecks_near_old_timing(configured_state_files):
    manager = StateManager()
    # Burst started just over 24 h ago; the hit came 30 minutes into it.
    started_ago = FULL_COOLDOWN + timedelta(minutes=1)
    set_previous_quota_hit(
        manager,
        started_ago - timedelta(minutes=30),
        started_ago=started_ago,
    )
    first_hit = datetime.fromisoformat(manager.quota_state["last_quota_hit"])

    manager.record_quota_hit(reason="uploadLimitExceeded")

    end = manager.get_quota_cooldown_end()
    assert_close(end, datetime.now() + RECHECK)
    assert end - (first_hit + FULL_COOLDOWN) <= RECHECK


def test_legacy_history_and_ambiguous_state_are_backed_up_and_migrated(
    configured_state_files, tmp_path
):
    source = tmp_path / "legacy.mp4"
    source.write_bytes(b"legacy")
    Path(config.UPLOAD_HISTORY_FILE).write_text(
        json.dumps({
            "legacy-md5": {
                "filename": "legacy.mp4",
                "upload_date": "2026-01-01T00:00:00",
                "video_id": "legacy-video",
            }
        }),
        encoding="utf-8",
    )
    Path(config.UPLOAD_STATE_FILE).write_text(
        json.dumps({
            str(source): {
                "state": "uploading",
                "timestamp": "2026-01-01T00:00:00",
            }
        }),
        encoding="utf-8",
    )

    manager = StateManager()

    assert manager.is_upload_fingerprint_known(md5="legacy-md5")
    recovery = manager.get_upload_recovery_jobs()
    assert len(recovery) == 1
    assert recovery[0]["phase"] == "review_required"
    events = manager.get_upload_job_events(recovery[0]["job_id"])
    assert "automatic retry is disabled" in events[-1]["message"]
    backup_root = Path(config.UPLOAD_STATE_BACKUP_DIR)
    backups = list(backup_root.glob("*/upload_history.json"))
    assert len(backups) == 1
    assert list(backup_root.glob("*/upload_state.json"))


def test_playlist_sort_markers_are_per_playlist_and_diagnostic_only(
    configured_state_files,
):
    manager = StateManager()

    manager.save_playlist_sort_marker(
        playlist_id='playlist-a',
        playlist_title='Playlist A',
        status='interrupted',
        reason='rate_limit',
        started_at='2026-07-10T10:00:00',
        planned_updates=10,
        accepted_updates=4,
        last_error='rate limited',
    )
    manager.save_playlist_sort_marker(
        playlist_id='playlist-b',
        playlist_title='Playlist B',
        status='in_progress',
        reason='sorting',
        started_at='2026-07-10T11:00:00',
        planned_updates=3,
        accepted_updates=1,
    )

    reloaded = StateManager()
    markers = reloaded.get_playlist_sort_markers()
    assert set(markers) == {'playlist-a', 'playlist-b'}
    assert markers['playlist-a']['accepted_updates'] == 4
    assert 'sorted_items' not in markers['playlist-a']

    reloaded.clear_playlist_sort_marker('playlist-a')

    assert set(reloaded.get_playlist_sort_markers()) == {'playlist-b'}


def test_legacy_playlist_sort_plan_is_migrated_without_executable_positions(
    configured_state_files,
):
    Path(config.PLAYLIST_SORT_STATE_FILE).write_text(
        json.dumps({
            'playlist_id': 'legacy-playlist',
            'sorted_items': [
                {'id': 'item-a'},
                {'id': 'item-b'},
                {'id': 'item-c'},
            ],
            'last_position': 1,
        }),
        encoding='utf-8',
    )

    manager = StateManager()
    marker = manager.get_playlist_sort_markers()['legacy-playlist']

    assert marker['status'] == 'interrupted'
    assert marker['reason'] == 'legacy_resume_discarded'
    assert marker['planned_updates'] == 3
    assert marker['accepted_updates'] == 2
    assert 'sorted_items' not in marker
    persisted = json.loads(Path(config.PLAYLIST_SORT_STATE_FILE).read_text())
    assert persisted['schema_version'] == 2


class FakeUploadJobStore:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


@pytest.mark.parametrize("failure_stage", ["load", "migration"])
def test_initialization_failure_closes_created_upload_job_store(
    monkeypatch,
    failure_stage,
):
    job_store = FakeUploadJobStore()
    monkeypatch.setattr(
        state_manager_module,
        "UploadJobStore",
        lambda *_args, **_kwargs: job_store,
    )
    if failure_stage == "load":
        monkeypatch.setattr(
            StateManager,
            "_load_all_state",
            lambda _self: (_ for _ in ()).throw(RuntimeError("load failed")),
        )
    else:
        monkeypatch.setattr(StateManager, "_load_all_state", lambda _self: None)
        monkeypatch.setattr(
            StateManager,
            "_migrate_legacy_upload_data",
            lambda _self: (_ for _ in ()).throw(RuntimeError("migration failed")),
        )

    with pytest.raises(RuntimeError, match="failed"):
        StateManager()

    assert job_store.close_calls == 1


def test_close_is_idempotent():
    manager = StateManager.__new__(StateManager)
    manager.upload_job_store = FakeUploadJobStore()
    manager._closed = False

    manager.close()
    manager.close()

    assert manager.upload_job_store.close_calls == 1


def test_keyboard_interrupt_during_initialization_closes_created_job_store(
    monkeypatch,
):
    job_store = FakeUploadJobStore()
    monkeypatch.setattr(
        state_manager_module,
        "UploadJobStore",
        lambda *_args, **_kwargs: job_store,
    )
    monkeypatch.setattr(
        StateManager,
        "_load_all_state",
        lambda _self: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with pytest.raises(KeyboardInterrupt):
        StateManager()

    assert job_store.close_calls == 1
