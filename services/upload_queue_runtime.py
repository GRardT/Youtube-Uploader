"""Concrete background runtime for GUI queue dispatch."""

import threading

import config


class UploadQueueRuntime:
    """Owns one queue dispatcher's worker lifecycle and wake state."""

    def __init__(
        self,
        dispatcher,
        upload_manager,
        entries_provider,
        callbacks_provider,
        activity_callback,
        ui_call,
        stopped_callback,
        logger=None,
        sleep_increment_seconds=None,
    ):
        self._dispatcher = dispatcher
        self._upload_manager = upload_manager
        self._entries_provider = entries_provider
        self._callbacks_provider = callbacks_provider
        self._activity_callback = activity_callback
        self._ui_call = ui_call
        self._stopped_callback = stopped_callback
        self._logger = logger
        self._sleep_increment_seconds = (
            config.SLEEP_INCREMENT_SECONDS
            if sleep_increment_seconds is None
            else sleep_increment_seconds
        )

        self._state_lock = threading.RLock()
        self._worker = None
        self._wake_event = threading.Event()
        self._force_cooldown_event = threading.Event()
        self._pass_active = False

    def _log(self, message):
        if self._logger:
            self._logger(message)

    def is_running(self):
        """Return whether a worker still owns the queue UI lifecycle."""
        with self._state_lock:
            return self._worker is not None

    def is_pass_active(self):
        with self._state_lock:
            return self._pass_active

    def start(self):
        """Publish and start one worker, returning false when one already exists."""
        with self._state_lock:
            if self._worker is not None:
                return False

            self._wake_event.clear()
            self._force_cooldown_event.clear()
            self._pass_active = False
            worker = None
            try:
                self._upload_manager.reset_upload_executor_stop()
                self._dispatcher.reset_stop()
                worker = threading.Thread(
                    target=self._worker_loop,
                    name='upload-queue',
                    daemon=True,
                )
                self._worker = worker
                worker.start()
            except BaseException:
                self._pass_active = False
                self._wake_event.set()
                for stop in (
                    self._dispatcher.request_stop,
                    self._upload_manager.stop_upload_executor,
                ):
                    try:
                        stop()
                    except BaseException:
                        pass
                worker_stopped = worker is None
                if worker is not None:
                    is_alive = getattr(worker, 'is_alive', None)
                    if is_alive:
                        try:
                            worker_stopped = not is_alive()
                        except BaseException:
                            worker_stopped = False
                if worker_stopped and self._worker is worker:
                    self._worker = None
                raise
            return True

    def request_stop(self):
        """Stop dispatch and executor waits, waking any queue sleep."""
        self._dispatcher.request_stop()
        self._wake_event.set()
        self._upload_manager.stop_upload_executor()
        self._log(
            "Queue stop requested; active upload/processing waits will pause safely"
        )

    def request_force_check(self):
        """Wake sleep and request one cooldown override unless a pass is active."""
        with self._state_lock:
            worker = self._worker
            if worker is None or self._dispatcher.should_stop or self._pass_active:
                return False
            is_alive = getattr(worker, 'is_alive', None)
            if is_alive and not is_alive():
                return False
            self._force_cooldown_event.set()
            self._wake_event.set()
            return True

    def _finish_worker(self, worker):
        """Reconcile matching worker completion on the UI thread."""
        with self._state_lock:
            if self._worker is not worker:
                return
            is_alive = getattr(worker, 'is_alive', None)
            if is_alive and is_alive():
                self._ui_call(self._finish_worker, worker)
                return
            self._worker = None
            self._pass_active = False
        self._stopped_callback()

    def join(self, timeout=None):
        """Wait for the same published worker and report whether it stopped."""
        with self._state_lock:
            worker = self._worker
        if worker is None:
            return True
        is_alive = getattr(worker, 'is_alive', None)
        if not is_alive or not is_alive():
            return True
        if worker is threading.current_thread():
            return False
        worker.join(timeout=timeout)
        return not worker.is_alive()

    def _worker_loop(self):
        worker = threading.current_thread()
        try:
            while not self._dispatcher.should_stop:
                self._run_pass()
                if self._dispatcher.should_stop:
                    break
                self._sleep_until_next_check()
        except Exception as error:
            self._log(f"Upload queue worker stopped unexpectedly: {error}")
        finally:
            self._ui_call(self._finish_worker, worker)

    def _run_pass(self):
        with self._state_lock:
            self._pass_active = True
            force_cooldown_check = self._force_cooldown_event.is_set()
            self._force_cooldown_event.clear()
            if force_cooldown_check:
                self._wake_event.clear()

        try:
            self._activity_callback(
                "checking",
                status="Queue active: checking folders",
                next_check="Queue active: checking folders",
                progress_mode="active",
                force_check_enabled=False,
            )
            return self._dispatcher.run_once(
                self._entries_provider(),
                callbacks=self._callbacks_provider(),
                force_cooldown_check=force_cooldown_check,
            )
        except Exception as error:
            self._log(f"Error in queue check: {error}")
            self._activity_callback("error", status="Queue error")
            return None
        finally:
            with self._state_lock:
                self._pass_active = False

    def _sleep_until_next_check(self):
        self._activity_callback(
            "sleeping",
            status="Watching queue...",
            progress_mode="idle",
            force_check_enabled=True,
        )
        sleep_seconds = self._dispatcher.sleep_after_run(
            {
                'set_next_check': lambda message: self._activity_callback(
                    "sleeping",
                    next_check=message,
                )
            }
        )
        if sleep_seconds is None:
            return

        remaining = max(0, sleep_seconds)
        while remaining > 0 and not self._dispatcher.should_stop:
            wait_for = min(self._sleep_increment_seconds, remaining)
            if self._wake_event.wait(wait_for):
                self._wake_event.clear()
                break
            remaining -= wait_for
