# =============================================================================
# playlist_sort_store.py - Playlist sort state persistence and validation
# =============================================================================

import config
from utils.logging import LoggerMixin


class PlaylistSortStore(LoggerMixin):
    """
    Owns playlist sort state persistence and schema validation.
    """

    def __init__(self, json_store, logger=None):
        self.json_store = json_store
        self.logger = logger

    def load(self):
        """
        Loads playlist-sort diagnostic state and validates schema.

        Returns:
            dict: Playlist sort state payload, or empty dict on missing/corrupt
                data.
        """
        return self.json_store.load_json_with_validation(
            config.PLAYLIST_SORT_STATE_FILE,
            self._validate_schema
        )

    def save(self, data):
        """
        Persists playlist-sort diagnostic state atomically.

        Args:
            data (dict): Playlist sort state payload to write.
        """
        self.json_store.atomic_write_json(config.PLAYLIST_SORT_STATE_FILE, data)

    def _validate_schema(self, data):
        """
        Validates playlist-sort JSON shape and required keys.

        Args:
            data (dict): Parsed JSON object from playlist sort state file.

        Returns:
            bool: True when schema is accepted.
        """
        if not isinstance(data, dict):
            return False

        if not data:
            return True

        # Version 1 is accepted only so StateManager can migrate it into a
        # non-authoritative diagnostic marker. Its saved plan is never executed.
        if 'schema_version' not in data:
            required_keys = ['playlist_id', 'sorted_items', 'last_position']
            return (
                all(key in data for key in required_keys)
                and isinstance(data['playlist_id'], str)
                and isinstance(data['sorted_items'], list)
                and isinstance(data['last_position'], int)
            )

        if data.get('schema_version') != 2:
            self._log("Invalid playlist_sort_state schema version")
            return False
        markers = data.get('playlists')
        if not isinstance(markers, dict):
            self._log("Invalid playlist_sort_state playlists mapping")
            return False
        for playlist_id, marker in markers.items():
            if not isinstance(playlist_id, str) or not isinstance(marker, dict):
                return False
            required_strings = ['status', 'reason', 'started_at', 'updated_at']
            if any(not isinstance(marker.get(field), str) for field in required_strings):
                return False
            if marker['status'] not in {'in_progress', 'interrupted'}:
                return False
            for field in ('planned_updates', 'accepted_updates'):
                if not isinstance(marker.get(field), int) or marker[field] < 0:
                    return False
            if marker.get('playlist_title') is not None and not isinstance(
                marker['playlist_title'], str
            ):
                return False
            if marker.get('last_error') is not None and not isinstance(
                marker['last_error'], str
            ):
                return False
        return True
