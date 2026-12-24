# =============================================================================
# playlist_repository.py - YouTube Playlist Fetching
# =============================================================================
# Purpose: Fetch and map user playlists to IDs with pagination.
# =============================================================================

from collections import Counter

from googleapiclient.errors import HttpError
import config
from utils.logging import LoggerMixin


class PlaylistRepository(LoggerMixin):
    """
    Fetches playlists and maps unique display labels to IDs without collapsing
    duplicate remote titles.
    """

    def __init__(self, logger=None):
        """
        Initializes the repository.

        Args:
            logger (callable, optional): Function that accepts log messages.
        """
        self.logger = logger
        self.titles_by_id = {}

    @staticmethod
    def map_playlist_entries(entries):
        """Return unique display labels and the corresponding real titles."""
        counts = Counter(title for title, _playlist_id in entries)
        reserved_labels = {title for title, _playlist_id in entries}
        reserved_labels.add("No Playlist")
        playlists = {"No Playlist": None}
        titles_by_id = {}

        for title, playlist_id in entries:
            label = (
                title
                if counts[title] == 1 and title != "No Playlist"
                else f"{title} [ID: {playlist_id}]"
            )
            suffix = 1
            while label in playlists or (
                label in reserved_labels and label != title
            ):
                label = f"{title} [ID: {playlist_id}; {suffix}]"
                suffix += 1
            playlists[label] = playlist_id
            titles_by_id[playlist_id] = title

        return playlists, titles_by_id

    def fetch_playlists(self, youtube_client):
        """
        Fetches the user's YouTube playlists with pagination support.

        Args:
            youtube_client: Authenticated YouTube Data API client.

        Returns:
            dict: Display-label-to-ID mapping including "No Playlist". Duplicate
                titles include their playlist IDs in the display label.
        """
        playlist_entries = []

        try:
            next_page_token = None
            page_count = 0

            while True:
                request = youtube_client.playlists().list(
                    part="snippet",
                    mine=True,
                    maxResults=config.MAX_PLAYLISTS_TO_FETCH,
                    pageToken=next_page_token
                )

                response = request.execute()
                page_count += 1

                for item in response.get("items", []):
                    playlist_title = item["snippet"]["title"]
                    playlist_id = item["id"]
                    playlist_entries.append((playlist_title, playlist_id))

                next_page_token = response.get('nextPageToken')
                if not next_page_token:
                    break

                self._log(f"Fetching playlists page {page_count + 1}...")

            new_playlists, titles_by_id = self.map_playlist_entries(playlist_entries)
            self.titles_by_id = titles_by_id
            playlist_count = len(playlist_entries)
            self._log(f"Fetched {playlist_count} playlist(s) from YouTube ({page_count} page(s))")

        except HttpError as e:
            self._log(f"HTTP error fetching playlists: {str(e)}")
            return None
        except Exception as e:
            self._log(f"Unexpected error fetching playlists: {str(e)}")
            return None

        return new_playlists
