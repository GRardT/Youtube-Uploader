# =============================================================================
# youtube_client_factory.py - YouTube API Client Builder
# =============================================================================
# Purpose: Build and refresh YouTube API clients.
# =============================================================================

from googleapiclient.discovery import build
import config


class YoutubeClientFactoryError(Exception):
    """Raised when YouTube client creation fails."""


def build_youtube_client(credentials):
    """
    Builds a YouTube API client from credentials.

    Returns:
        Resource: YouTube API client
    """
    try:
        return build(
            config.YOUTUBE_API_SERVICE_NAME,
            config.YOUTUBE_API_VERSION,
            credentials=credentials
        )
    except Exception as e:
        raise YoutubeClientFactoryError(
            f"Failed to build YouTube client: {str(e)}"
        ) from e


def rebuild_youtube_client(credentials):
    """
    Rebuilds a YouTube API client from existing credentials.

    Returns:
        Resource: YouTube API client
    """
    try:
        return build(
            config.YOUTUBE_API_SERVICE_NAME,
            config.YOUTUBE_API_VERSION,
            credentials=credentials
        )
    except Exception as e:
        raise YoutubeClientFactoryError(
            f"Failed to rebuild YouTube client: {str(e)}"
        ) from e
