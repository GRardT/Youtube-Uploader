# =============================================================================
# logging.py - Shared Logging Helpers
# =============================================================================
# Purpose: Provide a lightweight mixin for shared _log behavior.
# =============================================================================


class LoggerMixin:
    """
    Provides a shared _log helper using a logger callable.
    """

    def _log(self, message):
        """
        Emits a log message using the instance logger if one is configured.

        Args:
            message (str): Message to send to the logger callback.
        """
        logger = getattr(self, "logger", None)
        if logger:
            logger(message)
