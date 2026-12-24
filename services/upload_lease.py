"""Durable execution-lease ownership for one upload job."""

import threading
import uuid
from datetime import datetime, timedelta


class UploadLeaseCoordinator:
    """Creates per-job lease sessions for one executor process."""

    def __init__(
        self,
        state_manager,
        logger=None,
        owner_id=None,
        lease_seconds=120,
        heartbeat_seconds=30,
    ):
        self.state_manager = state_manager
        self.logger = logger
        self.owner_id = owner_id or str(uuid.uuid4())
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds

    def _log(self, message):
        if self.logger:
            self.logger(message)

    def _lease_expiry(self):
        return (
            datetime.now() + timedelta(seconds=self.lease_seconds)
        ).isoformat()

    def try_acquire(self, job_id):
        """Returns an acquired session, or None when either lease is busy."""
        session = UploadLeaseSession(self, job_id)
        return session if session._acquire() else None


class UploadLeaseSession:
    """Owns the acquired leases and heartbeat for one durable job."""

    def __init__(self, coordinator, job_id):
        self.coordinator = coordinator
        self.state_manager = coordinator.state_manager
        self.job_id = job_id
        self.owner_id = coordinator.owner_id
        self._global_acquired = False
        self._job_acquired = False
        self._heartbeat_stop = threading.Event()
        self._lease_lost = threading.Event()
        self._renew_lock = threading.Lock()
        self._heartbeat_thread = None
        self._closed = False

    def _log(self, message):
        self.coordinator._log(message)

    def _log_secondary_cleanup_error(self, context, error):
        try:
            self._log(
                f"Upload job {self.job_id}: {context}; secondary cleanup "
                f"failure: {error}"
            )
        except BaseException:
            pass

    def _acquire(self):
        if not self.state_manager.claim_upload_execution_lease(
            self.owner_id,
            self.coordinator._lease_expiry(),
        ):
            return False
        self._global_acquired = True

        try:
            claimed = self.state_manager.claim_upload_job(
                self.job_id,
                self.owner_id,
                self.coordinator._lease_expiry(),
            )
        except BaseException:
            self._close_preserving_primary("lease acquisition failed")
            raise

        if not claimed:
            self._close()
            return False
        self._job_acquired = True
        return True

    def __enter__(self):
        try:
            heartbeat = threading.Thread(
                target=self._heartbeat,
                name=f"upload-lease-{self.job_id[:8]}",
                daemon=True,
            )
            heartbeat.start()
            self._heartbeat_thread = heartbeat
        except BaseException:
            self._close_preserving_primary("heartbeat start failed")
            raise
        return self

    def __exit__(self, exc_type, _exc, _traceback):
        try:
            self._close()
        except BaseException as cleanup_error:
            if exc_type is None:
                raise
            self._log_secondary_cleanup_error(
                "lease cleanup failed while another error was active",
                cleanup_error,
            )
        return False

    def is_lost(self):
        return self._lease_lost.is_set()

    def renew(self):
        """Renews the active pair before a remote or filesystem side effect."""
        with self._renew_lock:
            if self.is_lost():
                renewed = False
            else:
                try:
                    renewed = self.state_manager.renew_active_upload_leases(
                        self.job_id,
                        self.owner_id,
                        self.coordinator._lease_expiry(),
                    )
                except Exception as error:
                    self._log(
                        f"Upload job {self.job_id}: lease validation failed: {error}"
                    )
                    renewed = False

            if not renewed:
                self._lease_lost.set()
                self._log(
                    f"Upload job {self.job_id}: side effect blocked after lease loss"
                )
            return renewed

    def _heartbeat(self):
        while not self._heartbeat_stop.wait(self.coordinator.heartbeat_seconds):
            with self._renew_lock:
                if self.is_lost():
                    return
                try:
                    renewed = self.state_manager.renew_active_upload_leases(
                        self.job_id,
                        self.owner_id,
                        self.coordinator._lease_expiry(),
                    )
                    if renewed:
                        continue
                    self._log(
                        f"Upload job {self.job_id}: execution lease was lost"
                    )
                    self._lease_lost.set()
                    return
                except Exception as error:
                    self._log(
                        f"Upload job {self.job_id}: lease heartbeat failed: {error}"
                    )
                    self._lease_lost.set()
                    return

    def _close_preserving_primary(self, context):
        try:
            self._close()
        except BaseException as cleanup_error:
            self._log_secondary_cleanup_error(context, cleanup_error)

    def _close(self):
        if self._closed:
            return
        self._closed = True
        self._heartbeat_stop.set()
        cleanup_errors = []

        heartbeat = self._heartbeat_thread
        if heartbeat is not None:
            try:
                heartbeat.join(timeout=1)
            except BaseException as error:
                cleanup_errors.append(error)

        if self._job_acquired:
            self._job_acquired = False
            try:
                self.state_manager.release_upload_job(
                    self.job_id,
                    self.owner_id,
                )
            except BaseException as error:
                cleanup_errors.append(error)

        if self._global_acquired:
            self._global_acquired = False
            try:
                self.state_manager.release_upload_execution_lease(self.owner_id)
            except BaseException as error:
                cleanup_errors.append(error)

        if cleanup_errors:
            raise cleanup_errors[0]
