import threading
from logging.handlers import TimedRotatingFileHandler

import config
import pytest
from utils.runtime_log import RuntimeLogWriter


def test_runtime_log_writer_preserves_gui_log_format(tmp_path):
    target = tmp_path / "app_runtime.log"
    writer = RuntimeLogWriter(str(target), retention_days=180)

    writer.write("12:34:56: first message\n")
    writer.write("12:34:57: second message\n")
    writer.close()

    assert target.read_text(encoding="utf-8") == (
        "12:34:56: first message\n"
        "12:34:57: second message\n"
    )


def test_runtime_log_writer_rotates_daily_with_configured_retention(tmp_path):
    target = tmp_path / "app_runtime.log"
    writer = RuntimeLogWriter(
        str(target),
        retention_days=config.RUNTIME_LOG_RETENTION_DAYS,
    )

    assert isinstance(writer._handler, TimedRotatingFileHandler)
    assert writer._handler.when == "MIDNIGHT"
    assert writer._handler.interval == 24 * 60 * 60
    assert writer._handler.backupCount == 180

    writer.write("before rollover\n")
    writer._handler.doRollover()
    writer.write("after rollover\n")
    writer.close()

    backups = list(tmp_path.glob("app_runtime.log.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "before rollover\n"
    assert target.read_text(encoding="utf-8") == "after rollover\n"


def test_runtime_log_retention_must_be_positive(tmp_path):
    target = tmp_path / "app_runtime.log"

    with pytest.raises(ValueError, match="retention must be positive"):
        RuntimeLogWriter(str(target), retention_days=0)


def test_runtime_log_writer_serializes_worker_messages(tmp_path):
    target = tmp_path / "app_runtime.log"
    writer = RuntimeLogWriter(str(target), retention_days=180)

    def write_messages(worker_id):
        for index in range(50):
            writer.write(f"{worker_id}:{index}\n")

    workers = [
        threading.Thread(target=write_messages, args=(worker_id,))
        for worker_id in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=2)

    writer.close()
    assert all(not worker.is_alive() for worker in workers)
    assert set(target.read_text(encoding="utf-8").splitlines()) == {
        f"{worker_id}:{index}"
        for worker_id in range(4)
        for index in range(50)
    }
