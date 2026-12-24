"""Queue passes through real managers: outages must never strand waiting clips."""

import json
import os
import shutil
import socket
import time
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

import config
from file_handler import FileHandler
from services.upload_queue import QueueEntry, UploadQueueDispatcher
from state_manager import StateManager
from upload_manager import UploadManager
from utils.upload_utils import STOP_FOLDER, STOP_QUEUE
from utils.youtube_api import is_service_unavailable_error

CLIPS = 4


def http_error(status, reason):
    content = {'error': {'code': status, 'errors': [
        {'reason': reason, 'domain': 'youtube.quota'}
    ]}}
    return HttpError(
        SimpleNamespace(status=status, reason=reason), json.dumps(content).encode()
    )


class FakeSession:
    logger = None
    youtube = None

    def __init__(self):
        self.error = None
        self.calls = []

    def upload(self, path, body, uri, persist, progress_callback=None, should_stop=None):
        self.calls.append(os.path.basename(path))
        if self.error:
            raise self.error
        persist('session-uri')
        return 'video-' + os.path.basename(path)


class Queue:
    def __init__(self, folder):
        self.folder = folder
        self.state = StateManager()
        self.manager = UploadManager(object(), FileHandler(), self.state)
        self.session = FakeSession()
        self.executor = self.manager.upload_executor
        self.executor.session_adapter = self.session
        self.workflow = self.executor.workflow
        self.workflow.get_processing_state = lambda _video: ('succeeded', 'processed')
        self.workflow.ensure_playlist_membership = lambda _video, _playlist: 'item'
        self.dispatcher = UploadQueueDispatcher(self.manager, self.manager.file_handler)
        self.waiting = []

    def run(self, passes=1, **callbacks):
        entry = QueueEntry('entry', str(self.folder), 'Clips', 'playlist', 'unlisted')
        callbacks.setdefault(
            'on_uploads_waiting', lambda _entry, scope: self.waiting.append(scope)
        )
        for _ in range(passes):
            self.dispatcher.run_once([entry], callbacks=callbacks)
            time.sleep(0.03)  # Let the shortened retry delays elapse.

    def jobs(self):
        rows = self.state.upload_job_store._connection.execute(
            'SELECT * FROM upload_jobs ORDER BY source_path'
        )
        return [dict(row) for row in rows]

    def phases(self):
        return Counter(job['phase'] for job in self.jobs())


def add_clip(path, content):
    path.write_bytes(content)
    old = time.time() - 9999
    os.utime(path, (old, old))


@pytest.fixture
def queue(monkeypatch, tmp_path):
    for name in (
        'UPLOAD_HISTORY_FILE', 'UPLOAD_STATE_FILE', 'QUOTA_STATE_FILE',
        'PLAYLIST_SORT_STATE_FILE', 'USER_PREFERENCES_FILE',
        'UPLOAD_JOB_DB_FILE', 'UPLOAD_STATE_BACKUP_DIR',
    ):
        monkeypatch.setattr(config, name, str(tmp_path / name))
    monkeypatch.setattr(config, 'INITIAL_RETRY_DELAY_SECONDS', 0.01)
    monkeypatch.setattr(config, 'MAX_RETRY_DELAY_SECONDS', 0.02)
    monkeypatch.setattr(config, 'PROCESSING_POLL_INITIAL_SECONDS', 0)
    monkeypatch.setattr(config, 'PROCESSING_POLL_MAX_SECONDS', 0)
    folder = tmp_path / 'watch'
    folder.mkdir()
    for index in range(CLIPS):
        add_clip(folder / f'clip{index}.mp4', b'clip-%d' % index)
    harness = Queue(folder)
    yield harness
    harness.state.close()


@pytest.mark.parametrize('error', [
    httplib2.ServerNotFoundError('Unable to find the server'),
    RefreshError('invalid_grant: Token has been expired or revoked.'),
    http_error(503, 'backendError'),
])
def test_outage_never_uses_attempts_and_uploads_finish_afterwards(queue, error):
    queue.session.error = error

    queue.run(passes=config.MAX_UPLOAD_RETRY_ATTEMPTS + 3)

    # Every pass stopped at its first failure, so later clips were not touched.
    assert queue.phases() == {'retry_wait': 1}
    assert queue.jobs()[0]['attempt_count'] == 0
    assert set(queue.waiting) == {STOP_QUEUE}

    queue.session.error = None
    queue.run(passes=2)

    assert queue.phases() == {'completed': CLIPS}


def test_failure_tied_to_one_file_still_reaches_review(queue):
    queue.session.error = http_error(400, 'invalidVideoMetadata')

    queue.run(passes=config.MAX_UPLOAD_RETRY_ATTEMPTS)

    assert queue.phases() == {'review_required': CLIPS}


def test_low_disk_space_pauses_folder_until_space_returns(queue, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(shutil, 'disk_usage', lambda _path: SimpleNamespace(free=1000))
        queue.run(passes=5)
        assert queue.phases() == {'staging': 1}
        assert set(queue.waiting) == {STOP_FOLDER}

    queue.run(passes=2)

    assert queue.phases() == {'completed': CLIPS}


def test_folder_lost_during_a_pass_resumes_when_it_returns(queue):
    away = queue.folder.with_name('away')

    def disconnect(_entry, _success, _message, filepath, _video, _outcome):
        if filepath.endswith('clip0.mp4'):
            queue.folder.rename(away)

    queue.run(on_file_result=disconnect)
    assert queue.phases() == {'completed': 1, 'staging': 1}

    away.rename(queue.folder)
    queue.run(passes=2)

    assert queue.phases() == {'completed': CLIPS}


def test_unreadable_file_backs_off_without_blocking_other_clips(queue, monkeypatch):
    copy = queue.manager.file_handler.create_verified_staging_copy
    real_copyfile = {'fail': True}

    def failing_copy(source, staging):
        if real_copyfile['fail'] and source.endswith('clip0.mp4'):
            with monkeypatch.context() as patch:
                patch.setattr(os, 'fsync', bad_descriptor)
                return copy(source, staging)
        return copy(source, staging)

    def bad_descriptor(_descriptor):
        raise OSError(9, 'Bad file descriptor')

    monkeypatch.setattr(
        queue.manager.file_handler, 'create_verified_staging_copy', failing_copy
    )
    queue.run(passes=4)
    assert queue.phases() == {'staging': 1, 'completed': CLIPS - 1}

    real_copyfile['fail'] = False
    queue.run()

    assert queue.phases() == {'completed': CLIPS}


def test_scheduled_staging_retry_is_not_copied_early(queue, monkeypatch):
    monkeypatch.setattr(config, 'INITIAL_RETRY_DELAY_SECONDS', 60)
    monkeypatch.setattr(config, 'MAX_RETRY_DELAY_SECONDS', 60)
    copies = []

    def fail(source, _staging):
        from file_handler import StagingResult
        copies.append(source)
        return StagingResult(False, 'read error', retryable=True)

    monkeypatch.setattr(
        queue.manager.file_handler, 'create_verified_staging_copy', fail
    )
    queue.run(passes=3)

    assert len(copies) == CLIPS


def test_stuck_processing_lets_other_clips_upload_and_finishes_later(
    queue, monkeypatch
):
    monkeypatch.setattr(config, 'PROCESSING_WAIT_LIMIT_SECONDS', 0)
    checks = Counter()

    def processing(video_id):
        checks[video_id] += 1
        if video_id == 'video-clip0.mp4':
            return 'pending', 'still processing'
        return 'succeeded', 'processed'

    queue.workflow.get_processing_state = processing
    queue.run(passes=3)

    assert queue.phases() == {'processing': 1, 'completed': CLIPS - 1}
    assert checks['video-clip0.mp4'] == 3  # Once per pass, without waiting.
    assert (queue.folder / 'clip0.mp4').exists()

    queue.workflow.get_processing_state = lambda _video: ('succeeded', 'processed')
    queue.run()

    assert queue.phases() == {'completed': CLIPS}
    assert queue.session.calls.count('clip0.mp4') == 1


def test_processing_within_the_limit_is_still_waited_for(queue):
    answers = {'video-clip0.mp4': [('pending', 'busy')] * 5}
    queue.workflow.get_processing_state = lambda video: (
        answers[video].pop() if answers.get(video) else ('succeeded', 'processed')
    )

    queue.run()

    assert queue.phases() == {'completed': CLIPS}


def test_quota_during_processing_check_starts_cooldown_not_review(queue):
    def quota(_video):
        raise http_error(403, 'quotaExceeded')

    queue.workflow.get_processing_state = quota
    queue.run(passes=3)

    job = queue.jobs()[0]
    assert queue.phases() == {'processing': 1}
    assert job['remote_check_failures'] == 0
    assert queue.manager.is_in_cooldown()
    assert datetime.fromisoformat(job['next_action_at']) > (
        datetime.now() + timedelta(hours=20)
    )


def test_outage_during_processing_checks_never_counts_toward_review(queue):
    answers = [httplib2.ServerNotFoundError('offline')] * (
        config.MAX_REMOTE_STATUS_FAILURES + 5
    )

    def processing(_video):
        if answers:
            raise answers.pop()
        return 'succeeded', 'processed'

    queue.workflow.get_processing_state = processing
    queue.run()

    assert queue.phases() == {'completed': CLIPS}


def test_outage_during_playlist_step_backs_off_and_finishes(queue, monkeypatch):
    monkeypatch.setattr(config, 'INITIAL_RETRY_DELAY_SECONDS', 60)
    monkeypatch.setattr(config, 'MAX_RETRY_DELAY_SECONDS', 3600)
    attempts = Counter()

    def unavailable(video, _playlist):
        attempts[video] += 1
        raise http_error(503, 'backendError')

    queue.workflow.ensure_playlist_membership = unavailable
    queue.run(passes=2)

    # The scheduled clip is not tried again early; each try can cost quota.
    assert attempts['video-clip0.mp4'] == 1
    assert 'review_required' not in queue.phases()
    assert (queue.folder / 'clip0.mp4').exists()

    job = queue.jobs()[0]
    queue.state.transition_upload_job(
        job['job_id'], 'playlist_pending', next_action_at=datetime.now().isoformat()
    )
    queue.workflow.ensure_playlist_membership = lambda _video, _playlist: 'item'
    queue.run()

    assert queue.jobs()[0]['phase'] == 'completed'


def test_unchanged_duplicate_is_copied_once_until_it_changes(queue, monkeypatch):
    queue.run()
    copy = queue.manager.file_handler.create_verified_staging_copy
    copies = []
    monkeypatch.setattr(
        queue.manager.file_handler, 'create_verified_staging_copy',
        lambda source, staging: copies.append(source) or copy(source, staging),
    )
    again = queue.folder / 'again.mp4'
    add_clip(again, b'clip-0')

    queue.run(passes=5)

    assert len(copies) == 1
    assert queue.phases() == {'completed': CLIPS, 'duplicate': 1}
    assert again.exists()

    add_clip(again, b'a new recording')
    queue.run()

    assert queue.phases() == {'completed': CLIPS + 1, 'duplicate': 1}


@pytest.mark.parametrize('error, unavailable', [
    (ConnectionResetError(10054, 'reset'), True),
    (socket.gaierror(11001, 'getaddrinfo failed'), True),
    (TimeoutError('timed out'), True),
    (http_error(401, 'authError'), True),
    (http_error(400, 'badRequest'), False),
    (http_error(403, 'forbidden'), False),
    (OSError(9, 'Bad file descriptor'), False),
    (PermissionError(13, 'denied', 'clip.mp4'), False),
    (RuntimeError('unexpected'), False),
])
def test_service_unavailable_classification(error, unavailable):
    assert is_service_unavailable_error(error) is unavailable
