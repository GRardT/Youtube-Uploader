import time

import pytest

import services.upload_lease as upload_lease_module
from services.upload_lease import UploadLeaseCoordinator


class FakeStateManager:
    def __init__(self):
        self.global_claim = True
        self.job_claim = True
        self.job_claim_error = None
        self.renew_result = True
        self.renew_error = None
        self.release_job_error = None
        self.release_global_error = None
        self.calls = []

    def claim_upload_execution_lease(self, owner, expiry):
        self.calls.append(("claim_global", owner, expiry))
        return self.global_claim

    def claim_upload_job(self, job_id, owner, expiry):
        self.calls.append(("claim_job", job_id, owner, expiry))
        if self.job_claim_error:
            raise self.job_claim_error
        return self.job_claim

    def renew_active_upload_leases(self, job_id, owner, expiry):
        self.calls.append(("renew", job_id, owner, expiry))
        if self.renew_error:
            raise self.renew_error
        return self.renew_result

    def release_upload_job(self, job_id, owner):
        self.calls.append(("release_job", job_id, owner))
        if self.release_job_error:
            raise self.release_job_error

    def release_upload_execution_lease(self, owner):
        self.calls.append(("release_global", owner))
        if self.release_global_error:
            raise self.release_global_error


def call_names(state):
    return [call[0] for call in state.calls]


def wait_until(predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


def test_global_contention_does_not_claim_or_release_job():
    state = FakeStateManager()
    state.global_claim = False
    coordinator = UploadLeaseCoordinator(state, owner_id="owner")

    assert coordinator.try_acquire("job-id") is None
    assert call_names(state) == ["claim_global"]


def test_job_contention_releases_acquired_global_lease():
    state = FakeStateManager()
    state.job_claim = False
    coordinator = UploadLeaseCoordinator(state, owner_id="owner")

    assert coordinator.try_acquire("job-id") is None
    assert call_names(state) == ["claim_global", "claim_job", "release_global"]


@pytest.mark.parametrize(
    "primary_error",
    [RuntimeError("job claim failed"), KeyboardInterrupt()],
)
def test_job_claim_failure_preserves_primary_and_releases_global(primary_error):
    state = FakeStateManager()
    state.job_claim_error = primary_error
    state.release_global_error = RuntimeError("secondary release failure")
    messages = []
    coordinator = UploadLeaseCoordinator(
        state,
        logger=messages.append,
        owner_id="owner",
    )

    with pytest.raises(type(primary_error)) as raised:
        coordinator.try_acquire("job-id")

    assert raised.value is primary_error
    assert call_names(state) == ["claim_global", "claim_job", "release_global"]
    assert any("secondary cleanup failure" in message for message in messages)


def test_successful_session_starts_heartbeat_and_releases_in_reverse_order():
    state = FakeStateManager()
    coordinator = UploadLeaseCoordinator(state, owner_id="owner")
    session = coordinator.try_acquire("job-123456789")

    with session:
        heartbeat = session._heartbeat_thread
        assert heartbeat.name == "upload-lease-job-1234"
        assert heartbeat.daemon

    assert not heartbeat.is_alive()
    assert call_names(state)[-2:] == ["release_job", "release_global"]

    session._close()
    assert call_names(state).count("release_job") == 1
    assert call_names(state).count("release_global") == 1


def test_job_release_failure_still_attempts_global_release_and_is_visible():
    state = FakeStateManager()
    state.release_job_error = RuntimeError("job release failed")
    session = UploadLeaseCoordinator(state, owner_id="owner").try_acquire("job-id")

    with pytest.raises(RuntimeError, match="job release failed"):
        with session:
            pass

    assert call_names(state)[-2:] == ["release_job", "release_global"]


def test_body_error_remains_primary_when_release_also_fails():
    state = FakeStateManager()
    state.release_job_error = RuntimeError("job release failed")
    messages = []
    session = UploadLeaseCoordinator(
        state,
        logger=messages.append,
        owner_id="owner",
    ).try_acquire("job-id")
    primary = ValueError("processing failed")

    with pytest.raises(ValueError) as raised:
        with session:
            raise primary

    assert raised.value is primary
    assert call_names(state)[-2:] == ["release_job", "release_global"]
    assert any("secondary cleanup failure" in message for message in messages)


@pytest.mark.parametrize(
    ("renew_result", "renew_error", "expected_log"),
    [
        (False, None, "execution lease was lost"),
        (True, RuntimeError("database unavailable"), "lease heartbeat failed"),
    ],
)
def test_heartbeat_failure_marks_session_lost(
    renew_result,
    renew_error,
    expected_log,
):
    state = FakeStateManager()
    state.renew_result = renew_result
    state.renew_error = renew_error
    messages = []
    coordinator = UploadLeaseCoordinator(
        state,
        logger=messages.append,
        owner_id="owner",
        heartbeat_seconds=0.01,
    )
    session = coordinator.try_acquire("job-id")

    with session:
        assert wait_until(session.is_lost)
        renew_calls = call_names(state).count("renew")
        state.renew_result = True
        state.renew_error = None
        assert session.renew() is False
        assert call_names(state).count("renew") == renew_calls

    assert any(expected_log in message for message in messages)


@pytest.mark.parametrize(
    ("renew_result", "renew_error", "expected"),
    [
        (True, None, True),
        (False, None, False),
        (True, RuntimeError("database unavailable"), False),
    ],
)
def test_synchronous_renew_reports_and_records_lease_state(
    renew_result,
    renew_error,
    expected,
):
    state = FakeStateManager()
    state.renew_result = renew_result
    state.renew_error = renew_error
    session = UploadLeaseCoordinator(state, owner_id="owner").try_acquire("job-id")

    assert session.renew() is expected
    assert session.is_lost() is (not expected)
    if not expected:
        renew_calls = call_names(state).count("renew")
        state.renew_result = True
        state.renew_error = None
        assert session.renew() is False
        assert call_names(state).count("renew") == renew_calls
    session._close()


def test_heartbeat_start_failure_releases_both_claims_and_preserves_error(
    monkeypatch,
):
    class FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("heartbeat start failed")

    state = FakeStateManager()
    coordinator = UploadLeaseCoordinator(state, owner_id="owner")
    session = coordinator.try_acquire("job-id")
    monkeypatch.setattr(upload_lease_module.threading, "Thread", FailingThread)

    with pytest.raises(RuntimeError, match="heartbeat start failed"):
        with session:
            pass

    assert call_names(state)[-2:] == ["release_job", "release_global"]
