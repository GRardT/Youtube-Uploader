# =============================================================================
# preferences_store.py - User preferences persistence and validation
# =============================================================================

import config
from utils.logging import LoggerMixin


class PreferencesStore(LoggerMixin):
    """
    Owns user preferences persistence and schema validation.
    """

    def __init__(self, json_store, logger=None):
        self.json_store = json_store
        self.logger = logger

    def load(self):
        """
        Loads persisted user preferences and validates schema.

        Returns:
            dict: Preferences payload, or empty dict on missing/corrupt data.
        """
        return self.json_store.load_json_with_validation(
            config.USER_PREFERENCES_FILE,
            self._validate_schema
        )

    def save(self, data):
        """
        Persists user preferences atomically.

        Args:
            data (dict): Preferences payload to write.
        """
        self.json_store.atomic_write_json(config.USER_PREFERENCES_FILE, data)

    def _validate_schema(self, data):
        """
        Validates user-preferences JSON shape and primitive types.

        Args:
            data (dict): Parsed JSON object from preferences file.

        Returns:
            bool: True when schema is accepted.
        """
        if not isinstance(data, dict):
            return False

        optional_string_fields = [
            'last_watch_folder',
            'privacy_setting',
            'playlist_title',
            'video_category',
            'discord_webhook_url'
        ]
        optional_bool_fields = ['autonomous_mode', 'auto_start_watching', 'start_minimized',
                               'notify_when_empty', 'start_with_windows',
                               'notify_upload_success', 'notify_upload_failed', 'notify_quota_exceeded',
                               'notify_batch_complete']

        for field in optional_string_fields:
            if field in data and not isinstance(data[field], str):
                self._log(f"Invalid user_preferences: {field} not a string")
                return False

        for field in optional_bool_fields:
            if field in data and not isinstance(data[field], bool):
                self._log(f"Invalid user_preferences: {field} not a boolean")
                return False

        if 'playlist_folder_pairs' in data:
            folder_pairs = data['playlist_folder_pairs']
            if not isinstance(folder_pairs, dict):
                self._log("Invalid user_preferences: playlist_folder_pairs not a dict")
                return False
            for folder_path, playlist_title in folder_pairs.items():
                if not isinstance(folder_path, str) or not isinstance(playlist_title, str):
                    self._log("Invalid user_preferences: playlist_folder_pairs entries must be strings")
                    return False

        if 'upload_queue' in data:
            queue = data['upload_queue']
            if not isinstance(queue, dict):
                self._log("Invalid user_preferences: upload_queue not a dict")
                return False
            entries = queue.get('entries', [])
            if not isinstance(entries, list):
                self._log("Invalid user_preferences: upload_queue.entries not a list")
                return False
            if 'current_entry_id' in queue and queue['current_entry_id'] is not None:
                if not isinstance(queue['current_entry_id'], str):
                    self._log("Invalid user_preferences: upload_queue.current_entry_id not a string")
                    return False
            for entry in entries:
                if not isinstance(entry, dict):
                    self._log("Invalid user_preferences: upload_queue entry not a dict")
                    return False
                required_strings = ['entry_id', 'folder_path', 'playlist_title', 'privacy_status', 'category']
                for field in required_strings:
                    if field in entry and not isinstance(entry[field], str):
                        self._log(f"Invalid user_preferences: upload_queue.{field} not a string")
                        return False
                if 'playlist_id' in entry and entry['playlist_id'] is not None:
                    if not isinstance(entry['playlist_id'], str):
                        self._log("Invalid user_preferences: upload_queue.playlist_id not a string")
                        return False
                if 'enabled' in entry and not isinstance(entry['enabled'], bool):
                    self._log("Invalid user_preferences: upload_queue.enabled not a boolean")
                    return False
                if 'paused_reason' in entry and entry['paused_reason'] is not None:
                    if not isinstance(entry['paused_reason'], str):
                        self._log("Invalid user_preferences: upload_queue.paused_reason not a string")
                        return False
                for field in ['last_status', 'last_checked_at']:
                    if field in entry and entry[field] is not None:
                        if not isinstance(entry[field], str):
                            self._log(f"Invalid user_preferences: upload_queue.{field} not a string")
                            return False

        return True
