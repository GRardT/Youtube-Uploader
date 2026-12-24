"""Thread-safe daily rotation for the plaintext runtime log."""

import logging
from logging.handlers import TimedRotatingFileHandler


class RuntimeLogWriter:
    """Writes GUI runtime diagnostics and retains daily backups."""

    def __init__(self, filepath, retention_days):
        if retention_days <= 0:
            raise ValueError("Runtime log retention must be positive")

        self._logger = logging.Logger(
            f"youtube-uploader-runtime-{id(self)}",
            level=logging.INFO,
        )
        self._logger.propagate = False
        self._handler = TimedRotatingFileHandler(
            filepath,
            when="midnight",
            interval=1,
            backupCount=retention_days,
            encoding="utf-8",
            delay=True,
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(self._handler)

    def write(self, log_line):
        """Writes one already-formatted GUI log entry."""
        self._logger.info(log_line.rstrip("\r\n"))

    def close(self):
        """Releases the handler without making shutdown depend on logging."""
        self._logger.removeHandler(self._handler)
        self._handler.close()
