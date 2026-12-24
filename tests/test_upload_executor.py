import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import config
import pytest
import services.upload_executor as upload_executor_module
import services.upload_lease as upload_lease_module
from file_handler import FileHandler, StagingResult
from services.resumable_upload import AmbiguousUploadError
from services.batch_uploader import BatchUploader
from services.upload_executor import UploadExecutor
from state_manager import StateManager
from utils.upload_utils import (
    CallbackExecutionError,
    UploadOutcome,
    UploadResult,
)


def build_state_manager(monkeypatch, tmp_path):
    paths = {
        'UPLOAD_HISTORY_FILE': tmp_path / 'upload_history.json',
        'UPLOAD_STATE_FILE': tmp_path / 'upload_state.json',
        'QUOTA_STATE_FILE': tmp_path / 'quota_state.json',
        'PLAYLIST_SORT_STATE_FILE': tmp_path / 'playlist_sort_state.json',
        'USER_PREFERENCES_FILE': tmp_path / 'preferences.json',
        'UPLOAD_JOB_DB_FILE': tmp_path / 'jobs.sqlite3',
        'UPLOAD_STATE_BACKUP_DIR': tmp_path / 'state-backups',
    }
    for name, path in paths.items():
        monkeypatch.setattr(config, name, str(path))
    return StateManager()


class DummyManager:
    def __init__(self):
        self.youtube = object()
        self.playlist_service = object()
        self.privacy_status = 'unlisted'
        self.selected_playlist_id = None
        self.selected_category = 'Gaming'
        self.session_upload_count = 0
        self.uploads_since_refresh = 0
        self.quota_hits = 0
        self.quota_reasons = []

    def _classify_quota_error(self, error):
        return None, str(error), {}

    def record_quota_exceeded(self, reason=None):
        self.quota_hits += 1
        self.quota_reasons.append(reason)

    def is_in_cooldown(self):
        return False

    def get_cooldown_end_time(self):
        return None


class SuccessfulSession:
    def __init__(self, video_id='video-id'):
        self.video_id = video_id
        self.logger = None
        self.youtube = None
        self.uploaded_paths = []
        self.persisted_before_upload = False

    def upload(
        self,
        filepath,
        body,
        existing_session_uri,
        persist_session_uri,
        progress_callback=None,
        should_stop=None,
    ):
        self.uploaded_paths.append(filepath)
        assert os.path.isfile(filepath)
        if not existing_session_uri:
            persist_session_uri('session-uri')
        self.persisted_before_upload = True
        if progress_callback:
            progress_callback(100)
        return self.video_id


class AmbiguousSession(SuccessfulSession):
    def upload(self, *args, **kwargs):
        args[3]('session-uri')
        raise AmbiguousUploadError('final response could not be recovered')


class FakeHttpError(Exception):
    pass


class HttpErrorSession(SuccessfulSession):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def upload(self, *args, **kwargs):
        raise self.error


class BlockingSession(SuccessfulSession):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.active = 0
        self.max_active = 0

    def upload(self, *args, **kwargs):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        assert self.release.wait(timeout=5)
        try:
            return super().upload(*args, **kwargs)
        finally:
            self.active -= 1


class MutatingSession(SuccessfulSession):
    def __init__(self, source_path):
        super().__init__()
        self.source_path = source_path

    def upload(self, *args, **kwargs):
        video_id = super().upload(*args, **kwargs)
        Path(self.source_path).write_bytes(b'changed-after-staging')
        return video_id


class ForbiddenSession(SuccessfulSession):
    def upload(self, *args, **kwargs):
        raise AssertionError('A remotely accepted job must not upload again')


class ExistingSession(SuccessfulSession):
    def upload(
        self,
        filepath,
        body,
        existing_session_uri,
        persist_session_uri,
        progress_callback=None,
        should_stop=None,
    ):
        assert existing_session_uri == 'persisted-session'
        return self.video_id


class Workflow:
    def __init__(self, processing=('succeeded', 'processed'), playlist_item='item-id'):
        self.processing = processing
        self.playlist_item = playlist_item
        self.processing_calls = 0
        self.playlist_calls = []
        self.logger = None
        self.youtube = None

    def get_processing_state(self, video_id):
        self.processing_calls += 1
        return self.processing

    def ensure_playlist_membership(self, video_id, playlist_id):
        self.playlist_calls.append((video_id, playlist_id))
        return self.playlist_item


class SequenceWorkflow(Workflow):
    def __init__(self, processing_states):
        super().__init__()
        self.processing_states = list(processing_states)

    def get_processing_state(self, video_id):
        self.processing_calls += 1
        return self.processing_states.pop(0)


class FailingPlaylistWorkflow(Workflow):
    def ensure_playlist_membership(self, video_id, playlist_id):
        self.playlist_calls.append((video_id, playlist_id))
        raise RuntimeError('playlist unavailable')


def make_executor(monkeypatch, tmp_path, session=None, workflow=None):
    state = build_state_manager(monkeypatch, tmp_path)
    manager = DummyManager()
    session = session or SuccessfulSession()
    workflow = workflow or Workflow()
    executor = UploadExecutor(
        manager,
        FileHandler(),
        state,
        session_adapter=session,
        workflow_service=workflow,
        sleep=lambda seconds: None,
    )
    return executor, manager, state, session, workflow


def prepare_staged_job(state, source, phase='staged', **updates):
    job, _ = state.create_or_get_upload_job(
        str(source), origin='manual', privacy_status='unlisted', category='Gaming'
    )
    staging = source.parent / config.STAGING_FOLDER_NAME / job['job_id'] / source.name
    staged = FileHandler().create_verified_staging_copy(str(source), str(staging))
    values = {
        'staging_path': str(staging),
        'sha256': staged.sha256,
        'md5': staged.md5,
        'source_size': staged.size,
        'source_mtime_ns': staged.mtime_ns,
    }
    values.update(updates)
    state.transition_upload_job(job['job_id'], phase, **values)
    return state.get_upload_job(job['job_id'])


def test_manual_upload_completes_only_after_processing_and_verified_archive(monkeypatch, tmp_path):
    executor, manager, state, session, workflow = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.success
    assert result.outcome == UploadOutcome.SUCCESS
    assert result.phase == 'completed'
    assert not source.exists()
    assert (source.parent / 'Uploaded' / source.name).read_bytes() == b'video-data'
    assert session.uploaded_paths[0] != str(source)
    job = state.get_upload_job(result.job_id)
    assert job['resumable_uri'] == 'session-uri'
    assert job['video_id'] == 'video-id'
    assert job['phase'] == 'completed'
    assert job['source_claim_path']
    assert not Path(job['source_claim_path']).exists()
    assert workflow.processing_calls == 1


def test_oversized_file_fails_before_staging_or_remote_upload(monkeypatch, tmp_path):
    executor, _, state, session, workflow = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'too-large')
    monkeypatch.setattr(config, 'MAX_FILE_SIZE_BYTES', 1)

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.success is False
    assert result.outcome == UploadOutcome.FAILED
    assert result.phase == 'failed'
    assert 'File too large' in result.message
    assert source.read_bytes() == b'too-large'
    assert session.uploaded_paths == []
    assert workflow.processing_calls == 0
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'failed'
    assert job['staging_path'] is None
    assert not (source.parent / config.STAGING_FOLDER_NAME).exists()


def test_oversized_watched_file_leaves_ready_marker_unclaimed(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'too-large')
    marker = Path(str(source) + config.READY_MARKER_SUFFIX)
    marker.write_text('ready', encoding='utf-8')
    monkeypatch.setattr(config, 'MAX_FILE_SIZE_BYTES', 1)

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.outcome == UploadOutcome.FAILED
    assert marker.exists()
    assert session.uploaded_paths == []
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'failed'
    assert job['claimed_marker_path'] is None
    assert job['staging_path'] is None


def test_verified_snapshot_size_is_rechecked_before_remote_upload(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'ok')
    monkeypatch.setattr(config, 'MAX_FILE_SIZE_BYTES', 4)
    create_snapshot = executor.file_handler.create_verified_staging_copy

    def grow_then_stage(source_path, staging_path):
        Path(source_path).write_bytes(b'now-too-large')
        return create_snapshot(source_path, staging_path)

    monkeypatch.setattr(
        executor.file_handler,
        'create_verified_staging_copy',
        grow_then_stage,
    )

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.FAILED
    assert source.read_bytes() == b'now-too-large'
    assert session.uploaded_paths == []
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'failed'
    assert not Path(job['staging_path']).exists()


def test_quota_http_error_records_reason_and_schedules_durable_quota_stop(
    monkeypatch, tmp_path
):
    monkeypatch.setattr('services.upload_executor.HttpError', FakeHttpError)
    session = HttpErrorSession(FakeHttpError('upload limit exceeded'))
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=session
    )
    manager._classify_quota_error = lambda error: (
        'uploadLimitExceeded',
        str(error),
        {},
    )
    cooldown_end = datetime.now() + timedelta(minutes=65)
    manager.get_cooldown_end_time = lambda: cooldown_end
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.QUOTA_STOP
    assert result.phase == 'retry_wait'
    assert manager.quota_reasons == ['uploadLimitExceeded']
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'retry_wait'
    # Quota stops follow the cooldown and do not use up retry attempts.
    assert job['attempt_count'] == 0
    assert job['next_action_at'] == cooldown_end.isoformat()
    assert job['last_error'] == 'upload limit exceeded'


def test_repeated_quota_stops_never_send_job_to_review(monkeypatch, tmp_path):
    monkeypatch.setattr('services.upload_executor.HttpError', FakeHttpError)
    session = HttpErrorSession(FakeHttpError('upload limit exceeded'))
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=session
    )
    manager._classify_quota_error = lambda error: (
        'uploadLimitExceeded',
        str(error),
        {},
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')
    for _ in range(config.MAX_UPLOAD_RETRY_ATTEMPTS + 2):
        result = executor._process_job(result.job_id, ignore_cooldown=True)

    assert result.outcome == UploadOutcome.QUOTA_STOP
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'retry_wait'
    assert job['attempt_count'] == 0


def test_non_quota_http_error_schedules_normal_durable_retry(monkeypatch, tmp_path):
    monkeypatch.setattr('services.upload_executor.HttpError', FakeHttpError)
    session = HttpErrorSession(FakeHttpError('metadata rate limited'))
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=session
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert result.phase == 'retry_wait'
    assert manager.quota_hits == 0
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'retry_wait'
    assert job['attempt_count'] == 1
    assert job['next_action_at'] is not None
    assert job['last_error'] == 'metadata rate limited'


def test_progress_callback_defect_does_not_schedule_durable_retry(
    monkeypatch, tmp_path
):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    def broken_progress_callback(percent):
        raise CallbackExecutionError(
            'on_progress',
            TypeError('progress callback defect'),
        )

    with pytest.raises(CallbackExecutionError, match='on_progress'):
        executor.submit_and_wait(
            str(source),
            origin='manual',
            progress_callback=broken_progress_callback,
        )

    job = state.get_active_upload_job(str(source))
    assert job is not None
    assert job['phase'] == 'uploading'
    assert job['attempt_count'] == 0
    assert job['next_action_at'] is None
    assert job['last_error'] is None
    assert len(session.uploaded_paths) == 1


def test_phase_callback_defect_propagates_without_starting_upload(
    monkeypatch, tmp_path
):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    def broken_phase_callback(phase, message, job):
        raise CallbackExecutionError(
            'on_upload_phase',
            TypeError('phase callback defect'),
        )

    with pytest.raises(CallbackExecutionError, match='on_upload_phase'):
        executor.submit_and_wait(
            str(source),
            origin='manual',
            phase_callback=broken_phase_callback,
        )

    job = state.get_active_upload_job(str(source))
    assert job is not None
    assert job['phase'] == 'staging'
    assert job['attempt_count'] == 0
    assert job['next_action_at'] is None
    assert session.uploaded_paths == []


def test_submit_and_wait_reports_durable_phase_transitions(monkeypatch, tmp_path):
    executor, _, _, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    phases = []

    result = executor.submit_and_wait(
        str(source),
        origin='manual',
        phase_callback=lambda phase, message, job: phases.append(
            (phase, message, job['phase'])
        ),
    )

    assert result.success
    assert ('uploading', 'Uploading staged snapshot', 'uploading') in phases
    assert (
        'processing',
        'Waiting for YouTube processing',
        'processing',
    ) in phases
    assert (
        'completed',
        'Upload, processing, playlist, archive, and cleanup completed',
        'completed',
    ) in phases


def test_forced_processing_ignores_scheduled_retry_wait(monkeypatch, tmp_path):
    executor, manager, state, session, _ = make_executor(monkeypatch, tmp_path)
    manager.is_in_cooldown = lambda: True
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state,
        source,
        phase='retry_wait',
        next_action_at=(datetime.now() + timedelta(hours=1)).isoformat(),
    )

    result = executor._process_job(job['job_id'], ignore_cooldown=True)

    assert result.success
    assert result.phase == 'completed'
    assert session.uploaded_paths


def test_watched_upload_without_marker_waits_until_file_is_settled(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert source.exists()
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'review_required'
    assert job['last_error'] == upload_executor_module.UNSETTLED_SOURCE_REVIEW


def test_watched_upload_with_stale_marker_waits_until_file_is_settled(
    monkeypatch, tmp_path
):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    marker = Path(str(source) + config.READY_MARKER_SUFFIX)
    marker.write_bytes(b'')
    source_ns = source.stat().st_mtime_ns
    os.utime(marker, ns=(source_ns - 1, source_ns - 1))

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    job = state.get_upload_job(result.job_id)
    assert job['last_error'] == upload_executor_module.STALE_MARKER_REVIEW
    assert job['claimed_marker_path'] is None
    assert marker.exists()


def test_saved_legacy_missing_marker_review_recovers_after_source_settles(
    monkeypatch, tmp_path
):
    """Journal rows written by earlier versions keep their review text."""
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(
        str(source),
        origin='watch',
        marker_path=str(source) + config.READY_MARKER_SUFFIX,
        privacy_status='unlisted',
        category='Gaming',
    )
    state.transition_upload_job(
        job['job_id'], 'review_required', last_error='Ready marker is missing'
    )
    now_ns = source.stat().st_mtime_ns
    settled_ns = now_ns - ((config.WATCH_FILE_SETTLE_SECONDS + 1) * 1_000_000_000)
    os.utime(source, ns=(settled_ns, settled_ns))
    monkeypatch.setattr('file_handler.time.time_ns', lambda: now_ns)

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.success
    assert result.job_id == job['job_id']


def test_watched_upload_accepts_settled_file_without_marker(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    now_ns = source.stat().st_mtime_ns
    settled_ns = now_ns - ((config.WATCH_FILE_SETTLE_SECONDS + 1) * 1_000_000_000)
    os.utime(source, ns=(settled_ns, settled_ns))
    monkeypatch.setattr('file_handler.time.time_ns', lambda: now_ns)

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.success
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'completed'
    assert job['claimed_marker_path'] is None


def test_watched_upload_accepts_settled_file_with_stale_marker(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    marker = Path(str(source) + config.READY_MARKER_SUFFIX)
    marker.write_bytes(b'')
    source.write_bytes(b'video-data-final')
    now_ns = source.stat().st_mtime_ns
    settled_ns = now_ns - ((config.WATCH_FILE_SETTLE_SECONDS + 1) * 1_000_000_000)
    os.utime(source, ns=(settled_ns, settled_ns))
    os.utime(marker, ns=(settled_ns - 1, settled_ns - 1))
    monkeypatch.setattr('file_handler.time.time_ns', lambda: now_ns)

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.success
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'completed'
    assert job['claimed_marker_path'] is None
    assert marker.exists()


def test_watched_missing_marker_review_recovers_after_source_settles(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    first = executor.submit_and_wait(str(source), origin='watch')
    assert first.outcome == UploadOutcome.REVIEW_REQUIRED

    now_ns = source.stat().st_mtime_ns
    settled_ns = now_ns - ((config.WATCH_FILE_SETTLE_SECONDS + 1) * 1_000_000_000)
    os.utime(source, ns=(settled_ns, settled_ns))
    monkeypatch.setattr('file_handler.time.time_ns', lambda: now_ns)

    retry = executor.submit_and_wait(str(source), origin='watch')

    assert retry.success
    assert retry.job_id == first.job_id
    assert state.get_upload_job(first.job_id)['phase'] == 'completed'


def test_watched_upload_consumes_claimed_marker_only_after_completion(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    marker = Path(str(source) + config.READY_MARKER_SUFFIX)
    marker.write_bytes(b'')

    result = executor.submit_and_wait(str(source), origin='watch')

    assert result.success
    job = state.get_upload_job(result.job_id)
    assert not marker.exists()
    assert not Path(job['claimed_marker_path']).exists()


def test_ambiguous_remote_outcome_never_archives_or_retries_new_session(monkeypatch, tmp_path):
    session = AmbiguousSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert source.exists()
    uploaded = source.parent / 'Uploaded'
    assert not uploaded.exists() or not any(uploaded.iterdir())
    job = state.get_upload_job(result.job_id)
    assert job['resumable_uri'] == 'session-uri'
    assert job['phase'] == 'review_required'


def test_exact_sha256_duplicate_is_skipped_without_remote_call(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    hashes = FileHandler().compute_file_hashes(str(source))
    state.upload_job_store.record_fingerprint(
        hashes['sha256'], hashes['md5'], source.name, 'existing-video'
    )

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.DUPLICATE
    assert source.exists()
    assert session.uploaded_paths == []
    job = state.get_upload_job(result.job_id)
    assert not Path(job['staging_path']).exists()


def test_duplicate_staging_cleanup_failure_is_logged(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    logs = []
    executor.set_logger(logs.append)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    hashes = FileHandler().compute_file_hashes(str(source))
    state.upload_job_store.record_fingerprint(
        hashes['sha256'], hashes['md5'], source.name, 'existing-video'
    )

    def refuse_rmdir(path):
        raise OSError('directory in use')

    monkeypatch.setattr(upload_executor_module.os, 'rmdir', refuse_rmdir)

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.DUPLICATE
    assert any(
        'Could not remove duplicate staging snapshot: directory in use' in line
        for line in logs
    )


def test_legacy_md5_only_match_requires_review_instead_of_false_duplicate(
    monkeypatch, tmp_path
):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    hashes = FileHandler().compute_file_hashes(str(source))
    state.upload_job_store.record_fingerprint(
        None, hashes['md5'], source.name, 'legacy-video'
    )

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert 'cannot prove an exact SHA-256 duplicate' in result.message
    assert source.exists()
    assert session.uploaded_paths == []
    assert state.get_upload_job(result.job_id)['sha256'] == hashes['sha256']


def test_processing_failure_preserves_source_and_staging(monkeypatch, tmp_path):
    workflow = Workflow(processing=('failed', 'processing terminated'))
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, workflow=workflow)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.FAILED
    assert source.exists()
    job = state.get_upload_job(result.job_id)
    assert Path(job['staging_path']).exists()
    assert job['phase'] == 'failed'


def test_pending_processing_finishes_within_one_submission(monkeypatch, tmp_path):
    """Each file completes processing, playlist, and archive before returning.

    Waits between processing checks happen outside the executor lock.
    """
    monkeypatch.setattr(config, 'PROCESSING_POLL_INITIAL_SECONDS', 0)
    monkeypatch.setattr(config, 'PROCESSING_POLL_MAX_SECONDS', 0)
    workflow = SequenceWorkflow([
        ('pending', 'still processing'),
        ('pending', 'still processing'),
        ('succeeded', 'processed'),
    ])
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, workflow=workflow)
    waits = []

    def record_wait(seconds):
        assert executor._execution_lock.acquire(blocking=False)
        executor._execution_lock.release()
        waits.append(seconds)

    executor._sleep = record_wait
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.success
    assert result.outcome == UploadOutcome.SUCCESS
    assert result.phase == 'completed'
    assert workflow.processing_calls == 3
    assert len(waits) == 2
    assert not source.exists()
    assert state.get_upload_job(result.job_id)['phase'] == 'completed'


def test_queue_batch_finishes_each_file_before_upload_limit(monkeypatch, tmp_path):
    """Regression for 2026-11-27: uploads waiting on processing were counted as
    skipped and left unfinished behind the upload-limit cooldown."""
    monkeypatch.setattr(config, 'PROCESSING_POLL_INITIAL_SECONDS', 0)
    monkeypatch.setattr(config, 'PROCESSING_POLL_MAX_SECONDS', 0)
    monkeypatch.setattr('services.upload_executor.HttpError', FakeHttpError)
    folder = tmp_path / 'watch'
    folder.mkdir()
    sources = [folder / f'{name}.mp4' for name in ('a', 'b', 'c')]
    for index, path in enumerate(sources):
        path.write_bytes(f'video-{index}'.encode())
        os.utime(path, (1, 1))

    class OneByOneSession(SuccessfulSession):
        def __init__(self):
            super().__init__()
            self.archived_before_upload = []

        def upload(self, filepath, body, *args, **kwargs):
            name = os.path.basename(filepath)
            self.archived_before_upload.append(
                [not path.exists() for path in sources if path.name < name]
            )
            if name == 'c.mp4':
                raise FakeHttpError('upload limit exceeded')
            self.video_id = f'video-{name}'
            return super().upload(filepath, body, *args, **kwargs)

    session = OneByOneSession()
    workflow = SequenceWorkflow([
        ('pending', 'still processing'),
        ('succeeded', 'processed'),
        ('pending', 'still processing'),
        ('succeeded', 'processed'),
    ])
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=session, workflow=workflow
    )
    manager._classify_quota_error = lambda error: (
        'uploadLimitExceeded', str(error), {},
    )
    manager.state_manager = state
    manager.needs_client_refresh = lambda: False
    manager.upload_video = executor.submit_and_wait

    batch = BatchUploader(manager, executor.file_handler).upload_folder(str(folder))

    assert batch['success_count'] == 2
    assert batch['skip_count'] == 0
    assert batch['quota_exceeded'] is True
    assert session.archived_before_upload == [[], [True], [True, True]]
    assert not sources[0].exists() and not sources[1].exists()
    assert sources[2].exists()


def test_future_processing_check_waits_outside_lock_and_stops_cleanly(
    monkeypatch, tmp_path
):
    workflow = SequenceWorkflow([('succeeded', 'processed')])
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, workflow=workflow)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    prepare_staged_job(
        state,
        source,
        'processing',
        video_id='video-id',
        next_action_at=(datetime.now() + timedelta(hours=1)).isoformat(),
    )
    waits = []

    def stop_while_waiting(seconds):
        assert executor._execution_lock.acquire(blocking=False)
        executor._execution_lock.release()
        waits.append(seconds)
        executor.stop()

    executor._sleep = stop_while_waiting

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert result.phase == 'processing'
    assert workflow.processing_calls == 0
    assert waits == [pytest.approx(3600, abs=5)]
    assert source.exists()


def test_persistently_unknown_processing_requires_review(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'PROCESSING_POLL_INITIAL_SECONDS', 0)
    monkeypatch.setattr(config, 'PROCESSING_POLL_MAX_SECONDS', 0)
    monkeypatch.setattr(config, 'MAX_REMOTE_STATUS_FAILURES', 2)
    workflow = SequenceWorkflow([
        ('unknown', 'missing status'),
        ('unknown', 'missing status'),
    ])
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, workflow=workflow)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert workflow.processing_calls == 2
    assert source.exists()
    assert state.get_upload_job(result.job_id)['video_id'] == 'video-id'


def test_source_mutation_after_staging_blocks_archive_and_preserves_both_copies(
    monkeypatch, tmp_path
):
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'original-snapshot')
    session = MutatingSession(str(source))
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    job = state.get_upload_job(result.job_id)
    assert source.read_bytes() == b'changed-after-staging'
    assert Path(job['staging_path']).read_bytes() == b'original-snapshot'
    uploaded = source.parent / 'Uploaded'
    assert not uploaded.exists() or not any(uploaded.iterdir())


def test_selected_playlist_is_required_before_archive(monkeypatch, tmp_path):
    executor, manager, state, _, workflow = make_executor(monkeypatch, tmp_path)
    manager.selected_playlist_id = 'playlist-id'
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.success
    assert workflow.playlist_calls == [('video-id', 'playlist-id')]
    assert state.get_upload_job(result.job_id)['playlist_item_id'] == 'item-id'


def test_unverified_required_playlist_never_archives(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'MAX_UPLOAD_RETRY_ATTEMPTS', 1)
    workflow = FailingPlaylistWorkflow()
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, workflow=workflow
    )
    manager.selected_playlist_id = 'playlist-id'
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')

    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert source.exists()
    assert not (source.parent / 'Uploaded').exists()
    assert state.get_upload_job(result.job_id)['video_id'] == 'video-id'


def test_concurrent_submissions_for_same_source_share_one_transfer(monkeypatch, tmp_path):
    session = BlockingSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    original_create = state.create_or_get_upload_job
    creation_lock = threading.Lock()
    creation_count = 0
    second_job_created = threading.Event()

    def tracked_create(*args, **kwargs):
        nonlocal creation_count
        result = original_create(*args, **kwargs)
        with creation_lock:
            creation_count += 1
            if creation_count == 2:
                second_job_created.set()
        return result

    monkeypatch.setattr(state, 'create_or_get_upload_job', tracked_create)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    results = []

    first_thread = threading.Thread(
        target=lambda: results.append(executor.submit_and_wait(str(source), origin='manual'))
    )
    second_thread = threading.Thread(
        target=lambda: results.append(executor.submit_and_wait(str(source), origin='manual'))
    )
    first_thread.start()
    assert session.started.wait(timeout=5)
    second_thread.start()
    assert second_job_created.wait(timeout=5)

    assert len(session.uploaded_paths) == 0
    session.release.set()
    first_thread.join(timeout=5)
    second_thread.join(timeout=5)

    assert len(results) == 2
    assert {result.job_id for result in results} == {results[0].job_id}
    assert sorted(result.outcome for result in results) == [
        UploadOutcome.DUPLICATE, UploadOutcome.SUCCESS,
    ]
    assert len(session.uploaded_paths) == 1
    assert session.max_active == 1
    assert state.get_upload_job(results[0].job_id)['phase'] == 'completed'


@pytest.mark.parametrize('separate_executor', [False, True])
def test_stale_batch_after_recovery_skips_archived_source(monkeypatch, tmp_path, separate_executor):
    session = BlockingSession()
    executor, manager, state, _, workflow = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / '02-recovered.mp4'
    source.parent.mkdir()
    source.write_bytes(b'recovered video')
    prior = source.parent / '01-review.mp4'
    prior.write_bytes(b'unrelated review')
    for path in (source, prior):
        os.utime(path, (1, 1))
    reviewed, _ = state.create_or_get_upload_job(str(prior), origin='watch')
    state.transition_upload_job(reviewed['job_id'], 'review_required', last_error='Existing review')
    recovered = prepare_staged_job(state, source)
    other_state = StateManager() if separate_executor else None
    batch_executor = executor
    if other_state:
        batch_executor = UploadExecutor(
            manager, FileHandler(), other_state,
            session_adapter=ForbiddenSession(), workflow_service=workflow,
        )
    manager.state_manager = other_state or state
    manager.needs_client_refresh = lambda: False
    manager.upload_video = batch_executor.submit_and_wait
    results = []
    events_before = []

    def release_recovery(filepath, index, total):
        # The real folder scan has already captured both paths here. Wait for
        # recovery to archive the second while the batch is on the first.
        if index == 0:
            assert total == 2
            assert filepath == str(prior)
            session.release.set()
            assert executor.join(timeout=5)
            events_before.extend(state.get_upload_job_events(recovered['job_id']))

    try:
        executor.start_recovery()
        assert session.started.wait(timeout=5)
        batch = BatchUploader(manager, batch_executor.file_handler).upload_folder(
            str(source.parent), callbacks={
                'on_file_start': release_recovery,
                'on_file_result': lambda *args: results.append(args),
            },
        )
        assert state.get_upload_job(recovered['job_id'])['phase'] == 'completed'
        assert len(session.uploaded_paths) == 1
        assert not source.exists()
        assert (source.parent / 'Uploaded' / source.name).read_bytes() == b'recovered video'
        assert batch['success_count'] == 0
        assert batch['fail_count'] == 1  # Only the unrelated pre-existing review.
        assert batch['skip_count'] == 1
        assert results[1][4] == UploadOutcome.DUPLICATE
        assert results[1][3] == session.video_id
        assert state.get_active_upload_job(str(source)) is None
        assert state.get_upload_job_events(recovered['job_id']) == events_before
        assert manager.session_upload_count == 1
    finally:
        session.release.set()
        executor.stop()
        assert executor.join(timeout=5)
        if other_state:
            batch_executor.stop()
            assert batch_executor.join(timeout=5)
            other_state.close()
        state.close()


def test_new_content_at_completed_source_path_still_uploads(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'first recording')
    first = executor.submit_and_wait(str(source))
    assert first.success
    source.write_bytes(b'different recording')
    second = executor.submit_and_wait(str(source))
    assert second.success
    assert second.job_id != first.job_id
    assert len(session.uploaded_paths) == 2
    assert Path(state.get_upload_job(first.job_id)['archive_path']).read_bytes() == b'first recording'
    assert Path(state.get_upload_job(second.job_id)['archive_path']).read_bytes() == b'different recording'


def test_missing_source_without_completion_still_requires_review(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    result = executor.submit_and_wait(str(tmp_path / 'missing.mp4'))
    assert result.outcome == UploadOutcome.REVIEW_REQUIRED
    assert result.message.endswith('Source file is missing before staging')
    assert state.get_upload_job(result.job_id)['phase'] == 'review_required'
    assert session.uploaded_paths == []


def test_completed_submission_is_skip_without_replaying_callbacks(monkeypatch, tmp_path):
    executor, manager, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'video')
    first = executor.submit_and_wait(str(source))
    phases, progress = [], []
    result = executor.submit_and_wait(
        str(source), progress_callback=progress.append,
        phase_callback=lambda *args: phases.append(args),
    )
    assert result.outcome == UploadOutcome.DUPLICATE
    assert not result.success
    assert result.job_id == first.job_id
    assert result.video_id == first.video_id
    assert result.phase == 'completed'
    assert phases == progress == []
    assert manager.session_upload_count == 1
    assert len(session.uploaded_paths) == 1


def test_durable_lease_prevents_transfer_from_second_executor_process(monkeypatch, tmp_path):
    first_session = BlockingSession()
    first, _, state, _, workflow = make_executor(
        monkeypatch, tmp_path, session=first_session
    )
    second_session = SuccessfulSession(video_id='must-not-upload')
    second_manager = DummyManager()
    second = UploadExecutor(
        second_manager,
        FileHandler(),
        state,
        session_adapter=second_session,
        workflow_service=workflow,
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    first_results = []
    thread = threading.Thread(
        target=lambda: first_results.append(
            first.submit_and_wait(str(source), origin='manual')
        )
    )
    thread.start()
    assert first_session.started.wait(timeout=5)

    second_result = second.submit_and_wait(str(source), origin='manual')
    first_session.release.set()
    thread.join(timeout=5)

    assert second_result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert 'another application process' in second_result.message
    assert second_session.uploaded_paths == []
    assert first_results[0].success


def test_global_lease_serializes_different_sources_across_processes(monkeypatch, tmp_path):
    first_session = BlockingSession()
    first, _, state, _, workflow = make_executor(
        monkeypatch, tmp_path, session=first_session
    )
    second_session = SuccessfulSession(video_id='must-not-upload')
    second = UploadExecutor(
        DummyManager(),
        FileHandler(),
        state,
        session_adapter=second_session,
        workflow_service=workflow,
    )
    first_source = tmp_path / 'first' / 'video.mp4'
    second_source = tmp_path / 'second' / 'copy.mp4'
    first_source.parent.mkdir()
    second_source.parent.mkdir()
    first_source.write_bytes(b'identical-video-data')
    second_source.write_bytes(b'identical-video-data')
    results = []
    thread = threading.Thread(
        target=lambda: results.append(first.submit_and_wait(str(first_source)))
    )
    thread.start()
    assert first_session.started.wait(timeout=5)

    blocked = second.submit_and_wait(str(second_source))

    assert blocked.outcome == UploadOutcome.RETRY_SCHEDULED
    assert second_session.uploaded_paths == []
    first_session.release.set()
    thread.join(timeout=5)
    assert results[0].success

    duplicate = second.submit_and_wait(str(second_source))
    assert duplicate.outcome == UploadOutcome.DUPLICATE
    assert second_session.uploaded_paths == []


def test_job_lease_contention_releases_newly_acquired_global_lease(
    monkeypatch,
    tmp_path,
):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')
    future = (datetime.now() + timedelta(minutes=2)).isoformat()
    assert state.claim_upload_job(job['job_id'], 'other-owner', future)

    result = executor._process_job(job['job_id'])

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert result.message == executor.OTHER_PROCESS_MESSAGE
    assert state.claim_upload_execution_lease('replacement-owner', future)


def test_processing_exception_releases_both_acquired_leases(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')
    monkeypatch.setattr(
        executor,
        '_process_claimed_job',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError('phase processing failed')
        ),
    )

    with pytest.raises(RuntimeError, match='phase processing failed'):
        executor._process_job(job['job_id'])

    future = (datetime.now() + timedelta(minutes=2)).isoformat()
    assert state.claim_upload_execution_lease('replacement-owner', future)
    assert state.claim_upload_job(job['job_id'], 'replacement-owner', future)


def test_heartbeat_start_failure_releases_both_acquired_leases(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')

    class FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError('heartbeat thread could not start')

    monkeypatch.setattr(upload_lease_module.threading, 'Thread', FailingThread)

    with pytest.raises(RuntimeError, match='heartbeat thread could not start'):
        executor._process_job(job['job_id'])

    future = (datetime.now() + timedelta(minutes=2)).isoformat()
    assert state.claim_upload_execution_lease('replacement-owner', future)
    assert state.claim_upload_job(job['job_id'], 'replacement-owner', future)


def test_heartbeat_exception_fails_closed(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    job, _ = state.create_or_get_upload_job(
        str(tmp_path / 'video.mp4'),
        origin='manual',
    )
    executor._lease_coordinator.heartbeat_seconds = 0.01
    monkeypatch.setattr(
        state,
        'renew_active_upload_leases',
        lambda *args: (_ for _ in ()).throw(RuntimeError('database unavailable')),
    )
    lease = executor._lease_coordinator.try_acquire(job['job_id'])
    executor._active_lease = lease
    try:
        with lease:
            deadline = time.monotonic() + 1
            while not lease.is_lost() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert lease.is_lost()
            heartbeat = lease._heartbeat_thread
    finally:
        executor._active_lease = None

    assert not heartbeat.is_alive()


def test_expired_lease_blocks_playlist_side_effect(monkeypatch, tmp_path):
    executor, _, state, _, workflow = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state,
        source,
        'playlist_pending',
        video_id='video-id',
        playlist_id='playlist-id',
    )
    past = (datetime.now() - timedelta(minutes=1)).isoformat()
    lease = executor._lease_coordinator.try_acquire(job['job_id'])
    executor._active_lease = lease
    try:
        with lease:
            state.claim_upload_execution_lease(lease.owner_id, past)
            state.claim_upload_job(job['job_id'], lease.owner_id, past)
            result = executor._ensure_playlist(job)
    finally:
        executor._active_lease = None

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert workflow.playlist_calls == []


def test_expired_lease_blocks_resumed_archive_side_effect(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    archive_path = source.parent / 'Uploaded' / source.name
    claim_path = source.parent / 'staging' / 'source__video.mp4'
    job = prepare_staged_job(
        state,
        source,
        'archive_pending',
        video_id='video-id',
        archive_path=str(archive_path),
        source_claim_path=str(claim_path),
    )
    past = (datetime.now() - timedelta(minutes=1)).isoformat()
    monkeypatch.setattr(
        executor.file_handler,
        'archive_verified',
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('archive must not run after lease expiration')
        ),
    )
    lease = executor._lease_coordinator.try_acquire(job['job_id'])
    executor._active_lease = lease
    try:
        with lease:
            state.claim_upload_execution_lease(lease.owner_id, past)
            state.claim_upload_job(job['job_id'], lease.owner_id, past)
            result = executor._archive(job)
    finally:
        executor._active_lease = None

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert source.exists()
    assert not archive_path.exists()


def test_recovery_retries_after_global_lease_contention(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    job = {'job_id': 'job-id'}
    listings = iter([[job], [job], []])
    monkeypatch.setattr(state, 'get_recoverable_upload_jobs', lambda: next(listings))
    results = iter([
        UploadResult(
            False,
            executor.OTHER_PROCESS_MESSAGE,
            None,
            UploadOutcome.RETRY_SCHEDULED,
            job_id='job-id',
            phase='staged',
        ),
        UploadResult(
            True,
            'completed',
            'video-id',
            UploadOutcome.SUCCESS,
            job_id='job-id',
            phase='completed',
        ),
    ])
    process_calls = []
    monkeypatch.setattr(
        executor,
        '_process_job',
        lambda job_id: process_calls.append(job_id) or next(results),
    )
    waits = []
    monkeypatch.setattr(
        executor._recovery_runner,
        '_interruptible_wait',
        lambda seconds: waits.append(seconds) or True,
    )

    executor._recovery_runner._run()

    assert process_calls == ['job-id', 'job-id']
    assert waits


def test_recovery_backs_off_after_quota_stop(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    job = {'job_id': 'job-id'}
    listings = iter([[job], []])
    monkeypatch.setattr(state, 'get_recoverable_upload_jobs', lambda: next(listings))
    process_calls = []
    monkeypatch.setattr(
        executor,
        '_process_job',
        lambda job_id: process_calls.append(job_id) or UploadResult(
            False,
            'quota stop',
            None,
            UploadOutcome.QUOTA_STOP,
            job_id=job_id,
            phase='retry_wait',
        ),
    )
    waits = []
    monkeypatch.setattr(
        executor._recovery_runner,
        '_interruptible_wait',
        lambda seconds: waits.append(seconds) or True,
    )

    executor._recovery_runner._run()

    assert process_calls == ['job-id']
    assert waits


def test_recovery_waits_for_global_cooldown_before_processing(monkeypatch, tmp_path):
    executor, manager, state, _, _ = make_executor(monkeypatch, tmp_path)
    job = {'job_id': 'job-id'}
    monkeypatch.setattr(state, 'get_recoverable_upload_jobs', lambda: [job])
    manager.is_in_cooldown = lambda: True
    manager.get_cooldown_end_time = lambda: datetime.now() + timedelta(hours=1)
    process_calls = []
    monkeypatch.setattr(executor, '_process_job', lambda job_id: process_calls.append(job_id))
    waits = []

    def stop_after_wait(seconds):
        waits.append(seconds)
        executor.stop()
        return False

    monkeypatch.setattr(
        executor._recovery_runner,
        '_interruptible_wait',
        stop_after_wait,
    )

    executor._recovery_runner._run()

    assert process_calls == []
    assert waits and waits[0] > 0


def test_future_retry_wait_returns_without_blocking_watcher(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state,
        source,
        'retry_wait',
        next_action_at=(datetime.now() + timedelta(hours=24)).isoformat(),
        last_error='upload limit exceeded',
    )
    monkeypatch.setattr(
        executor,
        '_interruptible_sleep',
        lambda seconds: (_ for _ in ()).throw(
            AssertionError('retry_wait must not block the watch worker')
        ),
    )

    result = executor._process_job(job['job_id'])

    assert result.outcome == UploadOutcome.RETRY_SCHEDULED
    assert result.phase == 'retry_wait'


def test_join_reports_active_manual_upload_before_state_can_close(monkeypatch, tmp_path):
    session = BlockingSession()
    executor, _, _, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    thread = threading.Thread(
        target=lambda: executor.submit_and_wait(str(source), origin='manual')
    )
    thread.start()
    assert session.started.wait(timeout=5)

    executor.stop()
    assert executor.join(timeout=0.01) is False
    session.release.set()
    thread.join(timeout=5)
    assert executor.join(timeout=1) is True


def test_join_reports_live_recovery_even_when_execution_lock_is_idle(
    monkeypatch,
    tmp_path,
):
    executor, _, _, _, _ = make_executor(monkeypatch, tmp_path)

    class StuckRecoveryThread:
        def __init__(self):
            self.join_calls = []

        def is_alive(self):
            return True

        def join(self, timeout=None):
            self.join_calls.append(timeout)

    recovery = StuckRecoveryThread()
    executor._recovery_runner._thread = recovery

    assert executor.join(timeout=0.01) is False
    assert recovery.join_calls == [0.01]


def test_start_recovery_advances_real_durable_job(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')

    executor.start_recovery()

    assert executor.join(timeout=5) is True
    assert state.get_upload_job(job['job_id'])['phase'] == 'completed'


def test_restart_from_remote_accepted_resumes_without_uploading_again(monkeypatch, tmp_path):
    executor, manager, state, _, workflow = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state,
        source,
        'remote_accepted',
        resumable_uri='session-uri',
        video_id='existing-video-id',
    )
    resumed = UploadExecutor(
        manager,
        FileHandler(),
        state,
        session_adapter=ForbiddenSession(),
        workflow_service=workflow,
        sleep=lambda seconds: None,
    )

    result = resumed._process_job(job['job_id'])

    assert result.success
    assert result.video_id == 'existing-video-id'
    assert state.get_upload_job(job['job_id'])['phase'] == 'completed'


def test_restart_uses_persisted_session_instead_of_creating_new_upload(monkeypatch, tmp_path):
    session = ExistingSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state, source, 'uploading', resumable_uri='persisted-session'
    )

    result = executor._process_job(job['job_id'])

    assert result.success
    assert state.get_upload_job(job['job_id'])['video_id'] == 'video-id'


def test_restart_after_playlist_pending_does_not_reupload(monkeypatch, tmp_path):
    workflow = Workflow()
    executor, _, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=ForbiddenSession(), workflow=workflow
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state,
        source,
        'playlist_pending',
        video_id='existing-video',
        playlist_id='required-playlist',
    )

    result = executor._process_job(job['job_id'])

    assert result.success
    assert workflow.playlist_calls == [('existing-video', 'required-playlist')]


def test_restart_after_archive_publish_and_source_delete_finishes_without_data_loss(
    monkeypatch, tmp_path
):
    executor, _, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=ForbiddenSession()
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state, source, 'archive_pending', video_id='existing-video'
    )
    destination = source.parent / 'Uploaded' / source.name
    destination.parent.mkdir()
    destination.write_bytes(b'video-data')
    source.unlink()
    state.transition_upload_job(
        job['job_id'], 'archive_pending', archive_path=str(destination)
    )

    result = executor._process_job(job['job_id'])

    assert result.success
    assert destination.read_bytes() == b'video-data'
    assert state.get_upload_job(job['job_id'])['phase'] == 'completed'


def test_restart_after_completion_commit_retries_cleanup_only(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(
        monkeypatch, tmp_path, session=ForbiddenSession()
    )
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    job = prepare_staged_job(
        state, source, 'archive_pending', video_id='existing-video'
    )
    destination = source.parent / 'Uploaded' / source.name
    destination.parent.mkdir()
    destination.write_bytes(b'video-data')
    source.unlink()
    state.transition_upload_job(
        job['job_id'], 'archive_pending', archive_path=str(destination)
    )
    state.mark_upload_workflow_complete(job['job_id'], source.name)

    result = executor._process_job(job['job_id'])

    assert result.success
    assert not Path(job['staging_path']).exists()
    assert destination.exists()


def test_restart_recovers_marker_claim_made_before_phase_commit(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    marker = Path(str(source) + config.READY_MARKER_SUFFIX)
    marker.write_bytes(b'')
    job, _ = state.create_or_get_upload_job(
        str(source), origin='watch', marker_path=str(marker), privacy_status='unlisted'
    )
    claimed = Path(
        f"{marker}{config.CLAIMED_MARKER_TOKEN}{job['job_id']}"
    )
    marker.replace(claimed)

    result = executor._process_job(job['job_id'])

    assert result.success
    assert not claimed.exists()


def test_recovery_actions_require_explicit_operator_transition(monkeypatch, tmp_path):
    session = AmbiguousSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    result = executor.submit_and_wait(str(source), origin='manual')
    monkeypatch.setattr(executor, 'start_recovery', lambda: None)

    executor.reconcile_with_video(result.job_id, 'confirmed-video')
    reconciled = state.get_upload_job(result.job_id)

    assert reconciled['phase'] == 'remote_accepted'
    assert reconciled['video_id'] == 'confirmed-video'


def test_confirmed_new_upload_clears_ambiguous_remote_identity(monkeypatch, tmp_path):
    session = AmbiguousSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    result = executor.submit_and_wait(str(source), origin='manual')
    monkeypatch.setattr(executor, 'start_recovery', lambda: None)

    executor.retry_upload_after_confirmation(result.job_id)
    retry = state.get_upload_job(result.job_id)

    assert retry['phase'] == 'staged'
    assert retry['resumable_uri'] is None
    assert retry['video_id'] is None
    assert source.exists()
    assert Path(retry['staging_path']).exists()


def test_local_staging_retry_recovers_without_recreating_job(monkeypatch, tmp_path):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    with monkeypatch.context() as patch:
        patch.setattr(
            executor.file_handler, 'create_verified_staging_copy',
            lambda *_: StagingResult(False, 'Could not create staging snapshot: I/O error'),
        )
        failed = executor.submit_and_wait(str(source), origin='manual')
    assert failed.outcome == UploadOutcome.REVIEW_REQUIRED
    assert session.uploaded_paths == []
    monkeypatch.setattr(executor, 'start_recovery', lambda: None)

    executor.retry_staging(failed.job_id)
    assert state.get_upload_job(failed.job_id)['phase'] == 'staging'
    assert source.exists()
    assert session.uploaded_paths == []
    recovered = executor.submit_and_wait(str(source), origin='manual')
    assert recovered.success
    assert recovered.job_id == failed.job_id
    assert len(session.uploaded_paths) == 1


@pytest.mark.parametrize('remote_phase', ['staged', 'uploading', 'remote_accepted'])
def test_local_staging_retry_rejects_remote_history_even_without_ids(
    monkeypatch, tmp_path, remote_phase
):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')
    state.transition_upload_job(job['job_id'], 'staging')
    state.transition_upload_job(job['job_id'], remote_phase)
    state.transition_upload_job(job['job_id'], 'review_required')
    monkeypatch.setattr(executor, 'start_recovery', lambda: pytest.fail('Must not start'))

    with pytest.raises(ValueError, match='may have reached YouTube'):
        executor.retry_staging(job['job_id'])
    assert state.get_upload_job(job['job_id'])['phase'] == 'review_required'
    assert session.uploaded_paths == []


@pytest.mark.parametrize('field', [
    'sha256', 'md5', 'resumable_uri', 'video_id', 'archive_path', 'source_claim_path',
])
def test_local_staging_retry_rejects_post_staging_evidence(monkeypatch, tmp_path, field):
    executor, _, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'video-data')
    job, _ = state.create_or_get_upload_job(str(source), origin='manual')
    state.transition_upload_job(job['job_id'], 'staging')
    state.transition_upload_job(job['job_id'], 'review_required', **{field: 'evidence'})
    monkeypatch.setattr(executor, 'start_recovery', lambda: pytest.fail('Must not start'))

    with pytest.raises(ValueError, match='may have reached YouTube'):
        executor.retry_staging(job['job_id'])
    assert state.get_upload_job(job['job_id'])['phase'] == 'review_required'
    assert session.uploaded_paths == []


def test_local_staging_retry_requires_source(monkeypatch, tmp_path):
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path)
    job, _ = state.create_or_get_upload_job(str(tmp_path / 'missing.mp4'), origin='manual')
    state.transition_upload_job(job['job_id'], 'staging')
    state.transition_upload_job(job['job_id'], 'review_required')
    with pytest.raises(ValueError, match='source file is unavailable'):
        executor.retry_staging(job['job_id'])
    assert state.get_upload_job(job['job_id'])['phase'] == 'review_required'


def test_abandon_preserves_source_and_staging(monkeypatch, tmp_path):
    session = AmbiguousSession()
    executor, _, state, _, _ = make_executor(monkeypatch, tmp_path, session=session)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    result = executor.submit_and_wait(str(source), origin='manual')
    staging = Path(state.get_upload_job(result.job_id)['staging_path'])

    executor.abandon(result.job_id)

    assert state.get_upload_job(result.job_id)['phase'] == 'abandoned'
    assert source.exists()
    assert staging.exists()


class QuotaPlaylistWorkflow(Workflow):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def ensure_playlist_membership(self, video_id, playlist_id):
        self.playlist_calls.append((video_id, playlist_id))
        if self.failures > 0:
            self.failures -= 1
            raise FakeHttpError('quotaExceeded')
        return self.playlist_item


def test_playlist_quota_error_waits_for_cooldown_without_using_attempts(
    monkeypatch, tmp_path
):
    monkeypatch.setattr('services.upload_executor.HttpError', FakeHttpError)
    workflow = QuotaPlaylistWorkflow(failures=config.MAX_UPLOAD_RETRY_ATTEMPTS + 2)
    executor, manager, state, _, _ = make_executor(
        monkeypatch, tmp_path, workflow=workflow
    )
    manager._classify_quota_error = lambda error: ('quotaExceeded', str(error), {})
    # Already elapsed, so every later pass is due and tries again.
    cooldown_end = datetime.now() - timedelta(seconds=1)
    manager.get_cooldown_end_time = lambda: cooldown_end
    manager.selected_playlist_id = 'playlist-id'
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')

    result = executor.submit_and_wait(str(source), origin='manual')
    # Each later pass hits the quota again; none may send the clip to review.
    for _ in range(config.MAX_UPLOAD_RETRY_ATTEMPTS + 1):
        result = executor._process_job(result.job_id)

    assert result.outcome == UploadOutcome.QUOTA_STOP
    assert result.phase == 'playlist_pending'
    assert manager.quota_reasons == ['quotaExceeded'] * (config.MAX_UPLOAD_RETRY_ATTEMPTS + 2)
    job = state.get_upload_job(result.job_id)
    assert job['phase'] == 'playlist_pending'
    assert job['attempt_count'] == 0
    assert job['next_action_at'] == cooldown_end.isoformat()
    assert source.exists()

    # Once the quota returns, the same job finishes without re-uploading.
    result = executor._process_job(result.job_id)

    assert result.outcome == UploadOutcome.SUCCESS
    assert (source.parent / 'Uploaded' / source.name).exists()


def test_watched_upload_rechecks_cooldown_after_acquiring_execution_lock(
    monkeypatch, tmp_path
):
    executor, manager, state, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    Path(str(source) + config.READY_MARKER_SUFFIX).write_text('ready', encoding='utf-8')
    # The queue saw no cooldown before submitting; recovery then hit the
    # quota while this submission waited for the execution lock.
    in_cooldown = threading.Event()
    manager.is_in_cooldown = in_cooldown.is_set
    with executor._execution_lock:
        submission = {}
        worker = threading.Thread(
            target=lambda: submission.setdefault(
                'result', executor.submit_and_wait(str(source), origin='watch')
            )
        )
        worker.start()
        time.sleep(0.05)
        in_cooldown.set()
    worker.join(5)

    result = submission['result']
    assert result.outcome == UploadOutcome.QUOTA_STOP
    assert session.uploaded_paths == []
    assert source.exists()


def test_force_check_upload_still_bypasses_cooldown_under_lock(monkeypatch, tmp_path):
    executor, manager, _, session, _ = make_executor(monkeypatch, tmp_path)
    source = tmp_path / 'watch' / 'video.mp4'
    source.parent.mkdir()
    source.write_bytes(b'video-data')
    Path(str(source) + config.READY_MARKER_SUFFIX).write_text('ready', encoding='utf-8')
    manager.is_in_cooldown = lambda: True

    result = executor.submit_and_wait(
        str(source), origin='watch', upload_settings={'ignore_cooldown': True}
    )

    assert result.outcome == UploadOutcome.SUCCESS
    assert len(session.uploaded_paths) == 1
