# =============================================================================
# youtube_api.py - YouTube API Utilities
# =============================================================================
# Purpose: Shared helper utilities for YouTube API operations.
# =============================================================================

import errno
import socket
import ssl
from http.client import HTTPException

import httplib2
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

_NETWORK_ERRNOS = {
    errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ENETRESET,
    errno.EADDRNOTAVAIL, errno.ENOBUFS,
}


def is_service_unavailable_error(error):
    """
    Returns True when a request failed because of the connection, the Google
    sign-in, or a YouTube server error, so the failure says nothing about the
    file being uploaded.
    """
    if isinstance(error, HttpError):
        status = int(getattr(error.resp, 'status', None) or 0)
        return status == 401 or status >= 500
    if isinstance(error, (
        httplib2.HttpLib2Error, HTTPException, GoogleAuthError,
        ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError,
    )):
        return True
    # Any other OSError may be a local disk problem with this one file.
    return isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS


def test_youtube_api_connection(youtube_client):
    """
    Tests YouTube API client connection by making a lightweight test call.

    This utility is used by AuthManager during initialization and client
    refresh. Batch uploads request a refresh through the upload manager when
    the client is aging, rather than calling this helper for every batch.

    Args:
        youtube_client: Authenticated YouTube API client

    Returns:
        bool: True if connection test succeeded, False otherwise

    Example:
        >>> if test_youtube_api_connection(youtube):
        ...     print("Connection is healthy")
    """
    if not youtube_client:
        return False

    try:
        # Make a small authenticated API call to verify the client connection.
        request = youtube_client.channels().list(
            part="id",
            mine=True,
            maxResults=1
        )
        response = request.execute()

        # Check if we got a valid response
        return bool(response.get('items'))

    except Exception:
        # Any exception means connection test failed
        return False
