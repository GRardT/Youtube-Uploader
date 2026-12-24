# =============================================================================
# auth_manager.py - Authentication Module
# =============================================================================
# Purpose: Manages OAuth authentication and YouTube API client initialization.
#
# Key Features:
# - OAuth 2.0 token management
# - Automatic token refresh
# - Secure token storage with file permissions
# - Re-authentication flow when tokens expire
# - Internet connectivity checks
# - Playlist fetching
#
# Security:
# - Token files protected with Windows ACLs (owner-only access)
# - Sensitive data never logged
# - Corrupted tokens backed up with timestamp
# =============================================================================

from google.auth.transport.requests import Request
import config
from auth.oauth_flow import run_oauth_flow, OAuthFlowError
from auth.playlist_repository import PlaylistRepository
from auth.token_store import CorruptTokenError, TokenStore, TokenStoreError
from auth.youtube_client_factory import (
    build_youtube_client,
    rebuild_youtube_client,
    YoutubeClientFactoryError
)
from network.connectivity import wait_for_internet as wait_for_internet_network
from utils.logging import LoggerMixin
from utils.youtube_api import test_youtube_api_connection


class AuthenticationError(Exception):
    """
    Custom exception for authentication failures.
    
    This allows calling code to distinguish between authentication errors
    and other types of errors (network, API, etc.)
    """
    pass


class CorruptCredentialsError(AuthenticationError):
    """Raised when stored credentials were confirmed to be malformed."""


class AuthManager(LoggerMixin):
    """
    Manages YouTube API authentication and client initialization.
    
    This class handles:
    - Initial OAuth authorization (browser-based)
    - Token storage and refresh
    - YouTube client creation
    - Playlist fetching
    - Internet connectivity checks
    
    Attributes:
        youtube: Authenticated YouTube API client (googleapiclient Resource)
        playlists (dict): Dropdown labels mapped to IDs, including
            "No Playlist": None. Duplicate titles receive ID-qualified labels.
    """
    
    def __init__(self, logger=None):
        """
        Initialize the AuthManager.
        
        Args:
            logger (callable, optional): Function to call for logging messages.
                                        If None, no logging is performed.
        """
        self.logger = logger
        self.youtube = None
        self.playlists = {"No Playlist": None}  # Default: no playlist selected
        self.playlist_titles_by_id = {}
        self.token_store = TokenStore(token_file=config.TOKEN_FILE, logger=self._log)
        self.playlist_repository = PlaylistRepository(logger=self._log)
        
    # -------------------------------------------------------------------------
    # Internet Connectivity Check (Required Before Auth)
    # -------------------------------------------------------------------------
    
    def wait_for_internet(self, max_wait=None, interval=None):
        """
        Waits for stable internet connection before proceeding.
        
        This is critical because:
        - OAuth requires internet to reach Google's auth servers
        - Token refresh requires internet
        - VPN connections may take time to establish
        
        The function tries multiple URLs to avoid false negatives from
        one service being down or blocked.
        
        Args:
            max_wait (int, optional): Maximum seconds to wait. Uses config default if None.
            interval (int, optional): Seconds between checks. Uses config default if None.
            
        Returns:
            bool: True if internet is available, False if timeout
            
        Example:
            >>> auth = AuthManager()
            >>> if auth.wait_for_internet():
            ...     print("Internet ready!")
            ... else:
            ...     print("No internet after 5 minutes")
        """
        if max_wait is None:
            max_wait = config.MAX_INTERNET_WAIT_SECONDS
        if interval is None:
            interval = config.INTERNET_CHECK_INTERVAL_SECONDS

        return wait_for_internet_network(
            urls=config.CONNECTIVITY_CHECK_URLS,
            timeout=config.CONNECTIVITY_CHECK_TIMEOUT,
            interval=interval,
            max_wait=max_wait,
            logger=self._log
        )
    
    # -------------------------------------------------------------------------
    # OAuth Token Management
    # -------------------------------------------------------------------------

    def _load_credentials(self):
        """
        Loads OAuth credentials from token.pickle file.

        Returns:
            Credentials: Google OAuth credentials, or None if file doesn't exist

        Raises:
            AuthenticationError: If token file is corrupted
        """
        try:
            return self.token_store.load_credentials()
        except CorruptTokenError as e:
            raise CorruptCredentialsError(str(e)) from e
        except TokenStoreError as e:
            raise AuthenticationError(str(e)) from e

    def _save_credentials(self, creds):
        """
        Saves OAuth credentials to token.pickle file with secure permissions.

        Args:
            creds (Credentials): Google OAuth credentials to save
        """
        try:
            self.token_store.save_credentials(creds)
        except TokenStoreError as e:
            raise AuthenticationError(str(e)) from e
    
    def _refresh_credentials(self, creds):
        """
        Refreshes expired OAuth credentials.
        
        OAuth tokens expire after ~1 hour, but they come with a refresh token
        that can be used to get a new access token without re-authenticating.
        
        Args:
            creds (Credentials): Expired credentials with refresh token
            
        Returns:
            Credentials: Refreshed credentials
            
        Raises:
            AuthenticationError: If refresh fails
        """
        try:
            self._log("Refreshing expired credentials...")
            creds.refresh(Request())
            self._log("Credentials refreshed successfully")
            return creds
            
        except Exception as e:
            self._log(f"Failed to refresh credentials: {str(e)}")
            raise AuthenticationError(
                "Token refresh failed, re-authentication required"
            ) from e
    
    def _run_oauth_flow(self):
        """
        Runs the OAuth 2.0 authorization flow (opens browser).
        
        This is the interactive flow where the user:
        1. Browser opens to Google's authorization page
        2. User logs in with their Google account
        3. User grants permissions to the app
        4. Browser redirects with authorization code
        5. App exchanges code for access/refresh tokens
        
        Returns:
            Credentials: New OAuth credentials
            
        Raises:
            AuthenticationError: If authorization fails
        """
        try:
            return run_oauth_flow(
                client_secrets_file=config.CLIENT_SECRETS_FILE,
                scopes=config.YOUTUBE_API_SCOPES,
                logger=self._log
            )
        except OAuthFlowError as e:
            raise AuthenticationError(str(e)) from e
    
    # -------------------------------------------------------------------------
    # YouTube Client Initialization
    # -------------------------------------------------------------------------

    def _test_client_connection(self, youtube_client=None):
        """
        Tests the YouTube API client connection to warm up the connection.

        This uses the shared utility function to verify the connection is working
        before starting uploads. If the connection is bad, it fails fast instead
        of failing on the first upload.

        Returns:
            bool: True if connection test succeeded, False otherwise
        """
        self._log("Testing YouTube API connection...")

        client = self.youtube if youtube_client is None else youtube_client
        if test_youtube_api_connection(client):
            self._log("YouTube API connection test successful")
            return True
        else:
            self._log("YouTube API connection test failed")
            return False

    def initialize_youtube_client(self, force_reauth=False):
        """
        Initializes the YouTube API client with authentication.

        This handles the full authentication flow:
        1. Check for internet connectivity
        2. Load existing credentials (if any)
        3. Refresh if expired
        4. Re-authenticate if necessary
        5. Build YouTube API client
        6. Test client connection (warm-up)
        7. Fetch user's playlists

        Args:
            force_reauth (bool): If True, forces re-authentication even if
                                token exists. Useful for troubleshooting.

        Raises:
            AuthenticationError: If authentication fails

        Example:
            >>> auth = AuthManager()
            >>> auth.initialize_youtube_client()
            >>> # Now auth.youtube is ready to use
        """
        # Step 1: Ensure internet is available
        if not self.wait_for_internet():
            raise AuthenticationError("No internet connection available")

        # Step 2: Get valid credentials
        creds = None

        if not force_reauth:
            # Try to load existing credentials
            try:
                creds = self._load_credentials()
            except CorruptCredentialsError:
                # Token was corrupted, need to re-authenticate
                creds = None

        # Step 3: Check if credentials are valid
        if creds:
            if creds.expired and creds.refresh_token:
                # Token expired but we can refresh it
                try:
                    creds = self._refresh_credentials(creds)
                except AuthenticationError:
                    # Refresh failed, need to re-authenticate
                    creds = None
            elif not creds.valid:
                # Token is invalid for some other reason
                creds = None

        # Step 4: If still no valid credentials, run OAuth flow
        if not creds:
            creds = self._run_oauth_flow()

        # Step 5: Save credentials for future use
        self._save_credentials(creds)

        # Step 6: Build YouTube API client
        try:
            candidate_client = build_youtube_client(creds)
        except YoutubeClientFactoryError as e:
            raise AuthenticationError(str(e)) from e

        # Step 7: Test client connection (warm-up)
        if not self._test_client_connection(candidate_client):
            raise AuthenticationError("Failed to establish connection to YouTube API")

        # Step 8: Fetch user's playlists
        self.youtube = candidate_client
        self._log(config.SUCCESS_AUTH)
        self.fetch_playlists()
    
    def refresh_youtube_client(self):
        """
        Refreshes the YouTube API client without requiring re-authentication.

        This is used periodically to prevent stale connections (e.g., after VPN IP changes).
        It reuses existing credentials and just rebuilds the client and re-fetches playlists.

        This is lighter-weight than full re-authentication because:
        - We reuse valid credentials, or refresh them when a refresh token exists
        - We never open the interactive OAuth flow
        - We just rebuild the API client object
        - We re-fetch playlists in case anything changed

        Returns:
            bool: True if refresh succeeded, False if refresh failed

        A failed refresh leaves the existing client in place and returns False.
        """
        try:
            # Load existing credentials (should be valid from initialization)
            creds = self._load_credentials()

            if not creds:
                self._log("Warning: No credentials available for refresh")
                return False

            if creds.expired and creds.refresh_token:
                creds = self._refresh_credentials(creds)
                self._save_credentials(creds)
            elif not creds.valid:
                self._log("Warning: Stored credentials are invalid for refresh")
                return False

            # Rebuild the YouTube API client with same credentials
            try:
                candidate_client = rebuild_youtube_client(creds)
            except YoutubeClientFactoryError as e:
                raise AuthenticationError(str(e)) from e

            # Test the new client connection
            if not self._test_client_connection(candidate_client):
                raise AuthenticationError("New client connection test failed")

            # Re-fetch playlists in case they changed
            self.youtube = candidate_client
            self.fetch_playlists()

            self._log("YouTube API client refresh completed successfully")
            return True

        except AuthenticationError as e:
            self._log(f"Failed to refresh YouTube client: {str(e)}")
            return False
        except Exception as e:
            self._log(f"Unexpected error refreshing YouTube client: {str(e)}")
            return False

    # -------------------------------------------------------------------------
    # Playlist Operations
    # -------------------------------------------------------------------------
    
    def fetch_playlists(self):
        """
        Fetches the user's YouTube playlists with pagination support.

        This populates self.playlists with display-label-to-ID mappings and
        retains remote titles separately by playlist ID.
        The "No Playlist" option is always included.

        Implements pagination to fetch all playlists, regardless of count.
        Loops through pages using nextPageToken until all playlists are retrieved.

        Returns:
            bool: True if playlists were refreshed, False otherwise.
        """
        if not self.youtube:
            self._log("Cannot fetch playlists: YouTube client not initialized")
            return False
        new_playlists = self.playlist_repository.fetch_playlists(self.youtube)
        if new_playlists is not None:
            self.playlists = new_playlists
            self.playlist_titles_by_id = dict(self.playlist_repository.titles_by_id)
            return True
        return False
    
    def get_playlist_titles(self):
        """
        Returns a list of playlist display labels for the GUI dropdown.
        
        Returns:
            list: Playlist labels including "No Playlist"; duplicate titles
                include their playlist ID.
            
        Example:
            >>> auth = AuthManager()
            >>> auth.initialize_youtube_client()
            >>> titles = auth.get_playlist_titles()
            >>> print(titles)
            ['No Playlist', 'Gaming Clips', 'Tutorials', 'Vlogs']
        """
        return list(self.playlists.keys())
    
    def get_playlist_id(self, title):
        """
        Gets the playlist ID for a dropdown label or an unambiguous legacy title.
        
        Args:
            title (str): Playlist dropdown label or remote title. A legacy raw
                title matching multiple playlists is ambiguous and returns None.
            
        Returns:
            str: Playlist ID, or None if the selection is "No Playlist", missing,
                or ambiguous.
            
        Example:
            >>> auth = AuthManager()
            >>> playlist_id = auth.get_playlist_id("Gaming Clips")
        """
        if title == "No Playlist":
            return None
        playlist_id = self.playlists.get(title)
        if playlist_id:
            return playlist_id

        matches = [
            playlist_id
            for playlist_id, playlist_title in self.playlist_titles_by_id.items()
            if playlist_title == title
        ]
        return matches[0] if len(matches) == 1 else None

    def get_playlist_name_for_label(self, label):
        """Return the remote title represented by a dropdown label."""
        playlist_id = self.get_playlist_id(label)
        return self.playlist_titles_by_id.get(playlist_id, label)

    def get_playlist_label_for_id(self, playlist_id):
        """Return the current dropdown label for a playlist ID."""
        if not playlist_id:
            return "No Playlist"
        for label, candidate_id in self.playlists.items():
            if candidate_id == playlist_id:
                return label
        return None

    def add_playlist(self, title, playlist_id):
        """
        Adds a playlist to the local playlist cache.

        This is used after creating a playlist if a full refresh fails.
        """
        entries = [
            (playlist_title, existing_id)
            for existing_id, playlist_title in self.playlist_titles_by_id.items()
            if existing_id != playlist_id
        ]
        entries.append((title, playlist_id))
        self.playlists, self.playlist_titles_by_id = (
            self.playlist_repository.map_playlist_entries(entries)
        )
    
    # -------------------------------------------------------------------------
    # Client Health Check
    # -------------------------------------------------------------------------
    
    def is_client_ready(self):
        """
        Checks if the YouTube client is initialized and ready to use.
        
        Returns:
            bool: True if client is ready, False otherwise
        """
        return self.youtube is not None
    
    def get_client(self):
        """
        Returns the YouTube API client.
        
        Returns:
            Resource: YouTube API client, or None if not initialized
            
        Raises:
            AuthenticationError: If client is not initialized
        """
        if not self.youtube:
            raise AuthenticationError("YouTube client not initialized")
        return self.youtube
