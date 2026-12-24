# =============================================================================
# upload_state_store.py - Upload state persistence and validation
# =============================================================================

import config
from utils.logging import LoggerMixin


class UploadStateStore(LoggerMixin):
    """
    Owns upload state persistence and schema validation.
    """

    def __init__(self, json_store, logger=None):
        self.json_store = json_store
        self.logger = logger

    def load(self):
        """
        Loads upload state data and validates schema before returning it.

        Returns:
            dict: Mapping of filepath -> state metadata. Returns an empty dict
                when the file is missing; malformed or invalid safety state
                raises instead of being treated as empty.
        """
        return self.json_store.load_json_with_validation(
            config.UPLOAD_STATE_FILE,
            self._validate_schema,
            fail_closed=True,
        )

    def save(self, data):
        """
        Persists upload state atomically.

        Args:
            data (dict): Upload state mapping to write.
        """
        self.json_store.atomic_write_json(config.UPLOAD_STATE_FILE, data)

    def _validate_schema(self, data):
        """
        Validates upload state JSON shape and field types.

        Args:
            data (dict): Parsed JSON object from upload state file.

        Returns:
            bool: True when schema is accepted.
        """
        if not isinstance(data, dict):
            return False

        valid_states = ['pending', 'uploading', 'completed', 'failed', 'uploaded_move_failed']

        for filepath, state_info in data.items():
            if not isinstance(state_info, dict):
                self._log(f"Invalid upload_state entry: {filepath} (not a dict)")
                return False

            if 'state' not in state_info or 'timestamp' not in state_info:
                self._log(f"Invalid upload_state entry: {filepath} (missing keys)")
                return False

            if state_info['state'] not in valid_states:
                self._log(f"Invalid upload_state entry: {filepath} (invalid state)")
                return False

            if 'retry_count' in state_info and not isinstance(state_info['retry_count'], int):
                self._log(f"Invalid upload_state entry: {filepath} (retry_count not an int)")
                return False

        return True
