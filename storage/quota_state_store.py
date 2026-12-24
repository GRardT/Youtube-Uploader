# =============================================================================
# quota_state_store.py - Quota state persistence and validation
# =============================================================================

import config
from utils.logging import LoggerMixin


class QuotaStateStore(LoggerMixin):
    """
    Owns quota state persistence and schema validation.
    """

    def __init__(self, json_store, logger=None):
        self.json_store = json_store
        self.logger = logger

    def load(self):
        """
        Loads quota cooldown state and validates schema before returning it.

        Returns:
            dict: Quota state payload (or empty dict on missing/corrupt data).
        """
        return self.json_store.load_json_with_validation(
            config.QUOTA_STATE_FILE,
            self._validate_schema
        )

    def save(self, data):
        """
        Persists quota cooldown state atomically.

        Args:
            data (dict): Quota state payload to write.
        """
        self.json_store.atomic_write_json(config.QUOTA_STATE_FILE, data)

    def _validate_schema(self, data):
        """
        Validates quota-state JSON shape.

        Args:
            data (dict): Parsed JSON object from quota state file.

        Returns:
            bool: True when schema is accepted.
        """
        if not isinstance(data, dict):
            return False

        if not data:
            return True

        timestamp_fields = {
            'last_quota_hit',
            'last_upload_limit_hit',
            'upload_window_started_at',
            'quota_cooldown_started_at',
        }
        present_fields = timestamp_fields.intersection(data)
        if present_fields and all(
            isinstance(data[field], str) for field in present_fields
        ):
            return True

        self._log("Invalid quota_state schema")
        return False
