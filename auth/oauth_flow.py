# =============================================================================
# oauth_flow.py - OAuth Browser Flow
# =============================================================================
# Purpose: Run the interactive OAuth authorization flow.
# =============================================================================

from google_auth_oauthlib.flow import InstalledAppFlow


class OAuthFlowError(Exception):
    """Raised when OAuth authorization fails."""


def run_oauth_flow(client_secrets_file, scopes, logger=None):
    """
    Runs the interactive OAuth 2.0 authorization flow.

    Opens the user's browser and starts a temporary local callback server to
    complete the OAuth redirect handshake.

    Args:
        client_secrets_file (str): Path to Google OAuth client secrets JSON.
        scopes (list[str]): OAuth scopes requested for the token.
        logger (callable, optional): Function that accepts log messages.

    Returns:
        Credentials: Newly authorized OAuth credentials.

    Raises:
        OAuthFlowError: If the authorization flow fails.
    """
    log = logger or (lambda message: None)

    try:
        log("Starting OAuth authorization flow...")

        # Create flow from client secrets file
        flow = InstalledAppFlow.from_client_secrets_file(
            client_secrets_file,
            scopes
        )

        # Run local server to receive OAuth callback
        # port=0 means use any available port
        creds = flow.run_local_server(port=0)

        log("OAuth authorization successful")
        return creds

    except Exception as e:
        log(f"OAuth authorization failed: {str(e)}")
        raise OAuthFlowError(f"Authorization failed: {str(e)}") from e
