from datetime import datetime, timedelta

import pytest

import storage.upload_job_store as upload_job_store_module
from storage.upload_job_store import UploadJobStore, UploadJobStoreError


def test_job_transitions_and_events_are_durable(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = UploadJobStore(str(path))
    job, created = store.create_or_get_job(
        str(tmp_path / "video.mp4"),
        origin="manual",
        privacy_status="unlisted",
    )
    assert created

    store.transition(
        job["job_id"],
        "staged",
        expected_phases={"discovered"},
        sha256="sha",
        md5="md5",
    )
    store.close()

    reopened = UploadJobStore(str(path))
    durable = reopened.get_job(job["job_id"])
    events = reopened.list_events(job["job_id"])

    assert durable["phase"] == "staged"
    assert durable["sha256"] == "sha"
    assert [event["phase"] for event in events] == ["discovered", "staged"]
    assert reopened.integrity_check()


def test_active_source_is_claimed_once(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    source = str(tmp_path / "video.mp4")

    first, first_created = store.create_or_get_job(source, origin="watch")
    second, second_created = store.create_or_get_job(source, origin="manual")

    assert first_created
    assert not second_created
    assert first["job_id"] == second["job_id"]


def test_fingerprints_match_sha256_or_legacy_md5(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    store.record_fingerprint("sha", "md5", "video.mp4", "video-id", "job-id")

    assert store.is_uploaded(sha256="sha")
    assert store.is_uploaded(md5="md5")
    assert not store.is_uploaded(sha256="other", md5="different")


def test_missing_completed_source_reuses_history_across_connections(tmp_path):
    path = str(tmp_path / 'jobs.sqlite3')
    source = str(tmp_path / 'video.mp4')
    first = UploadJobStore(path)
    second = UploadJobStore(path)
    try:
        job, _ = first.create_or_get_job(source, origin='watch')
        first.transition(job['job_id'], 'completed', video_id='accepted-video')
        events_before = first.list_events(job['job_id'])

        reused, created = second.create_or_get_job(source, origin='watch')

        assert not created
        assert reused['job_id'] == job['job_id']
        assert reused['phase'] == 'completed'
        assert reused['video_id'] == 'accepted-video'
        assert second.get_active_job_for_source(source) is None
        assert second.list_events(job['job_id']) == events_before
    finally:
        second.close()
        first.close()


@pytest.mark.parametrize('phase', ['staging', 'cleanup_pending', 'review_required', 'failed'])
def test_missing_source_keeps_active_job_priority(tmp_path, phase):
    store = UploadJobStore(str(tmp_path / 'jobs.sqlite3'))
    source = tmp_path / 'video.mp4'
    try:
        old, _ = store.create_or_get_job(str(source), origin='watch')
        store.transition(old['job_id'], 'completed')
        source.write_bytes(b'new recording')
        active, _ = store.create_or_get_job(str(source), origin='watch')
        store.transition(active['job_id'], phase)
        source.unlink()

        result, created = store.create_or_get_job(str(source), origin='watch')
        assert not created
        assert result['job_id'] == active['job_id']
        assert result['phase'] == phase
    finally:
        store.close()


@pytest.mark.parametrize('phase', ['abandoned', 'duplicate'])
def test_missing_source_does_not_resurrect_completion_before_later_job(tmp_path, phase):
    store = UploadJobStore(str(tmp_path / 'jobs.sqlite3'))
    source = tmp_path / 'video.mp4'
    try:
        old, _ = store.create_or_get_job(str(source), origin='watch')
        store.transition(old['job_id'], 'completed')
        source.write_bytes(b'new recording')
        newer, _ = store.create_or_get_job(str(source), origin='watch')
        store.transition(newer['job_id'], phase)
        source.unlink()

        result, created = store.create_or_get_job(str(source), origin='watch')
        assert created
        assert result['job_id'] not in {old['job_id'], newer['job_id']}
        assert result['phase'] == 'discovered'
    finally:
        store.close()


def test_source_stat_error_does_not_reuse_completed_history(monkeypatch, tmp_path):
    store = UploadJobStore(str(tmp_path / 'jobs.sqlite3'))
    source = str(tmp_path / 'video.mp4')
    try:
        job, _ = store.create_or_get_job(source, origin='watch')
        store.transition(job['job_id'], 'completed')
        original_stat = upload_job_store_module.os.stat

        def denied_stat(path, *args, **kwargs):
            if path == source:
                raise PermissionError('Source access denied')
            return original_stat(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(upload_job_store_module.os, 'stat', denied_stat)
            with pytest.raises(PermissionError, match='Source access denied'):
                store.create_or_get_job(source, origin='watch')
        assert store.get_active_job_for_source(source) is None
        assert store.integrity_check()
    finally:
        store.close()


def test_corrupt_database_fails_closed(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    path.write_bytes(b"not-a-sqlite-database")

    with pytest.raises(UploadJobStoreError):
        UploadJobStore(str(path))


def test_prepublication_connection_failure_closes_local_connection(
    tmp_path,
    monkeypatch,
):
    class FailingConnection:
        def __init__(self):
            self.row_factory = None
            self.close_calls = 0

        def execute(self, _statement):
            raise RuntimeError("pragma failed")

        def close(self):
            self.close_calls += 1

    connection = FailingConnection()
    monkeypatch.setattr(
        upload_job_store_module.sqlite3,
        "connect",
        lambda *_args, **_kwargs: connection,
    )

    with pytest.raises(UploadJobStoreError, match="pragma failed"):
        UploadJobStore(str(tmp_path / "jobs.sqlite3"))

    assert connection.close_calls == 1


def test_prepublication_keyboard_interrupt_closes_local_connection(
    tmp_path,
    monkeypatch,
):
    class InterruptedConnection:
        def __init__(self):
            self.row_factory = None
            self.close_calls = 0

        def execute(self, _statement):
            raise KeyboardInterrupt()

        def close(self):
            self.close_calls += 1

    connection = InterruptedConnection()
    monkeypatch.setattr(
        upload_job_store_module.sqlite3,
        "connect",
        lambda *_args, **_kwargs: connection,
    )

    with pytest.raises(KeyboardInterrupt):
        UploadJobStore(str(tmp_path / "jobs.sqlite3"))

    assert connection.close_calls == 1


def test_interrupted_transaction_rolls_back_and_store_remains_usable(
    tmp_path,
    monkeypatch,
):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    insert_event = store._insert_event

    def interrupt_event(job_id, phase, message, details, created_at=None):
        if phase == "staged":
            raise KeyboardInterrupt()
        return insert_event(job_id, phase, message, details, created_at)

    monkeypatch.setattr(store, "_insert_event", interrupt_event)

    with pytest.raises(KeyboardInterrupt):
        store.transition(job["job_id"], "staged", sha256="sha", md5="md5")

    assert store.get_job(job["job_id"])["phase"] == "discovered"
    assert [event["phase"] for event in store.list_events(job["job_id"])] == [
        "discovered"
    ]

    monkeypatch.setattr(store, "_insert_event", insert_event)
    transitioned = store.transition(
        job["job_id"],
        "staged",
        sha256="sha",
        md5="md5",
    )
    assert transitioned["phase"] == "staged"


def test_transaction_preserves_primary_error_when_rollback_reports_failure(
    tmp_path,
    monkeypatch,
):
    class RollbackReportingFailure:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, statement, parameters=()):
            result = self.connection.execute(statement, parameters)
            if statement == "ROLLBACK":
                raise RuntimeError("rollback reported failure")
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    store._connection = RollbackReportingFailure(store._connection)

    def fail_event(*_args, **_kwargs):
        raise ValueError("primary transition failure")

    monkeypatch.setattr(store, "_insert_event", fail_event)

    with pytest.raises(ValueError, match="primary transition failure"):
        store.transition(job["job_id"], "staged")

    assert store.get_job(job["job_id"])["phase"] == "discovered"


def test_legacy_history_import_is_all_or_nothing(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    history = {
        "first-md5": {
            "filename": "first.mp4",
            "video_id": "first-video",
            "upload_date": "2026-07-14T10:00:00",
        },
        "invalid-md5": {
            "video_id": "invalid-video",
            "upload_date": "2026-07-14T10:01:00",
        },
    }

    with pytest.raises(KeyError, match="filename"):
        store.import_legacy_history(history)

    assert store.find_fingerprint(md5="first-md5") is None

    store.import_legacy_history({"first-md5": history["first-md5"]})
    assert store.find_fingerprint(md5="first-md5")["video_id"] == "first-video"


def test_expected_phase_prevents_stale_transition(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")

    with pytest.raises(UploadJobStoreError):
        store.transition(job["job_id"], "completed", expected_phases={"archive_pending"})


def test_workflow_completion_atomically_records_fingerprint(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    store.transition(
        job["job_id"],
        "archive_pending",
        sha256="sha",
        md5="md5",
        video_id="video-id",
        archive_path=str(tmp_path / "Uploaded" / "video.mp4"),
    )

    completed = store.mark_workflow_complete(job["job_id"], "video.mp4")

    assert completed["phase"] == "cleanup_pending"
    assert store.is_uploaded(sha256="sha", md5="md5")


def test_job_lease_prevents_second_process_and_can_be_released(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    future = (datetime.now() + timedelta(minutes=2)).isoformat()

    assert store.claim_job(job["job_id"], "owner-1", future)
    assert not store.claim_job(job["job_id"], "owner-2", future)
    assert store.renew_job_lease(job["job_id"], "owner-1", future)
    store.release_job(job["job_id"], "owner-1")
    assert store.claim_job(job["job_id"], "owner-2", future)


def test_execution_lease_serializes_different_jobs_across_processes(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    future = (datetime.now() + timedelta(minutes=2)).isoformat()

    assert store.claim_execution_lease("owner-1", future)
    assert not store.claim_execution_lease("owner-2", future)
    assert store.renew_execution_lease("owner-1", future)
    store.release_execution_lease("owner-1")
    assert store.claim_execution_lease("owner-2", future)


def test_schema_version_includes_global_execution_lease(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))

    version = store._connection.execute("PRAGMA user_version").fetchone()[0]

    assert version == 2


def test_execution_lease_contends_across_independent_connections(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    first = UploadJobStore(str(path))
    second = UploadJobStore(str(path))
    future = (datetime.now() + timedelta(minutes=2)).isoformat()

    assert first.claim_execution_lease("owner-1", future)
    assert not second.claim_execution_lease("owner-2", future)
    first.release_execution_lease("owner-1")
    assert second.claim_execution_lease("owner-2", future)


def test_expired_leases_cannot_be_revived_by_old_owner(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    past = (datetime.now() - timedelta(minutes=1)).isoformat()
    future = (datetime.now() + timedelta(minutes=2)).isoformat()

    assert store.claim_execution_lease("owner", past)
    assert store.claim_job(job["job_id"], "owner", past)
    assert not store.renew_active_leases(job["job_id"], "owner", future)


def test_expired_job_lease_can_be_recovered(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    past = (datetime.now() - timedelta(minutes=1)).isoformat()
    future = (datetime.now() + timedelta(minutes=2)).isoformat()

    assert store.claim_job(job["job_id"], "dead-owner", past)
    assert store.claim_job(job["job_id"], "new-owner", future)


def test_failed_job_still_blocks_a_new_job_for_same_source(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    source = str(tmp_path / "video.mp4")
    first, _ = store.create_or_get_job(source, origin="manual")
    store.transition(first["job_id"], "failed", last_error="remote failure")

    second, created = store.create_or_get_job(source, origin="manual")

    assert not created
    assert second["job_id"] == first["job_id"]


def test_stale_lease_owner_cannot_transition_job(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(str(tmp_path / "video.mp4"), origin="manual")
    future = (datetime.now() + timedelta(minutes=2)).isoformat()
    assert store.claim_job(job["job_id"], "owner-1", future)

    with pytest.raises(UploadJobStoreError, match="lease is not held"):
        store.transition(
            job["job_id"], "staging", lease_owner="owner-2"
        )


def test_workflow_completion_rejects_conflicting_fingerprint(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    store.record_fingerprint("sha", "md5", "first.mp4", "first-video", "first-job")
    job, _ = store.create_or_get_job(str(tmp_path / "second.mp4"), origin="manual")
    store.transition(
        job["job_id"],
        "archive_pending",
        sha256="sha",
        md5="md5",
        video_id="second-video",
        archive_path=str(tmp_path / "Uploaded" / "second.mp4"),
    )

    with pytest.raises(UploadJobStoreError, match="fingerprint conflicts"):
        store.mark_workflow_complete(job["job_id"], "second.mp4")

    assert store.get_job(job["job_id"])["phase"] == "archive_pending"


def test_earliest_remote_accept_since_ignores_older_and_other_phases(tmp_path):
    store = UploadJobStore(str(tmp_path / "jobs.sqlite3"))
    job, _ = store.create_or_get_job(
        str(tmp_path / "video.mp4"), origin="queue", privacy_status="unlisted"
    )
    job_id = job["job_id"]
    with store._transaction():
        store._insert_event(job_id, "remote_accepted", "old", None, created_at="2026-01-01T09:00:00")
        store._insert_event(job_id, "uploading", "other", None, created_at="2026-01-01T10:30:00")
        store._insert_event(job_id, "remote_accepted", "new", None, created_at="2026-01-01T11:00:00")

    assert store.earliest_remote_accept_since("2026-01-01T10:00:00") == "2026-01-01T11:00:00"
    assert store.earliest_remote_accept_since("2026-01-01T12:00:00") is None

