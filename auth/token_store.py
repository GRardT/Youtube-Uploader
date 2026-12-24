# =============================================================================
# token_store.py - OAuth Token Persistence
# =============================================================================
# Purpose: Load/save credentials and secure token files.
# =============================================================================

import os
import pickle
import tempfile
import time
import config
from utils.logging import LoggerMixin

try:
    import win32security
    import ntsecuritycon as con
    WINDOWS_SECURITY_AVAILABLE = True
except ImportError:
    WINDOWS_SECURITY_AVAILABLE = False


class TokenStoreError(Exception):
    """Raised when token persistence fails."""


class CorruptTokenError(TokenStoreError):
    """Raised when a token was readable but could not be deserialized."""


class TokenStore(LoggerMixin):
    """
    Handles credential persistence and token file security.
    """

    def __init__(self, token_file=None, logger=None):
        """
        Initializes token persistence settings.

        Args:
            token_file (str, optional): Token file path. Defaults to
                `config.TOKEN_FILE`.
            logger (callable, optional): Function that accepts log messages.
        """
        self.token_file = os.fspath(
            token_file if token_file is not None else config.TOKEN_FILE
        )
        self.logger = logger

    def _log_safely(self, message):
        """Keep diagnostic callbacks from changing credential state outcomes."""
        try:
            self._log(message)
        except Exception:
            pass

    def _secure_token_file(self, filepath):
        """
        Sets Windows file permissions to owner-only access.

        On non-Windows systems or if win32security is not available,
        this function does nothing (logs a warning).
        """
        if not WINDOWS_SECURITY_AVAILABLE:
            self._log_safely(
                "Warning: Windows security modules not available, "
                "cannot set restrictive permissions on token file"
            )
            return

        try:
            # Get current user's SID (Security Identifier)
            user, domain, type = win32security.LookupAccountName("", os.getlogin())

            # Create a new security descriptor
            sd = win32security.SECURITY_DESCRIPTOR()

            # Create a DACL (Discretionary Access Control List)
            dacl = win32security.ACL()

            # Add ACE (Access Control Entry) for current user: FULL_CONTROL
            dacl.AddAccessAllowedAce(
                win32security.ACL_REVISION,
                con.FILE_ALL_ACCESS,
                user
            )

            # Set the DACL on the security descriptor
            sd.SetSecurityDescriptorDacl(1, dacl, 0)

            # Apply the security descriptor to the file
            win32security.SetFileSecurity(
                filepath,
                win32security.DACL_SECURITY_INFORMATION,
                sd
            )

            self._log_safely(f"Set restrictive permissions on {filepath}")

        except Exception as e:
            self._log_safely(
                "Warning: Could not set restrictive permissions on token file: "
                f"{e}"
            )

    def load_credentials(self):
        """
        Loads OAuth credentials from token.pickle file.

        Returns:
            Credentials: Google OAuth credentials, or None if file doesn't exist

        Raises:
            CorruptTokenError: If malformed credentials were quarantined.
            TokenStoreError: If the token cannot be read or quarantined.
        """
        token_path = os.path.abspath(self.token_file)
        if not os.path.exists(token_path):
            self._log_safely("No existing token file found")
            return None

        try:
            with open(token_path, 'rb') as token:
                creds = pickle.load(token)

        except OSError as e:
            self._log_safely(f"Could not read token file: {e}")
            raise TokenStoreError(f"Failed to read token file: {e}") from e
        except Exception as e:
            # Token file is corrupted - back it up and start fresh
            token_dir = os.path.dirname(token_path)
            timestamp = time.time_ns()
            backup_name = f"token_corrupt_{timestamp}.pickle"
            backup_path = os.path.join(token_dir, backup_name)
            while os.path.exists(backup_path):
                timestamp += 1
                backup_name = f"token_corrupt_{timestamp}.pickle"
                backup_path = os.path.join(token_dir, backup_name)

            self._log_safely(
                f"Token file corrupted, backing up to {backup_name}"
            )

            try:
                os.replace(token_path, backup_path)
            except Exception as backup_error:
                self._log_safely(
                    f"Could not backup corrupted token: {backup_error}"
                )
                raise TokenStoreError(
                    "Token file is corrupted but could not be backed up: "
                    f"{backup_error}"
                ) from e

            self._secure_token_file(backup_path)
            raise CorruptTokenError(f"Token file corrupted: {e}") from e

        self._log_safely("Loaded credentials from token.pickle")
        return creds

    def save_credentials(self, creds):
        """
        Saves OAuth credentials to token.pickle file with secure permissions.

        Args:
            creds (Credentials): Google OAuth credentials to save
        """
        token_path = os.path.abspath(self.token_file)
        token_dir = os.path.dirname(token_path)
        token_name = os.path.basename(token_path)
        file_descriptor = None
        temp_path = None

        try:
            file_descriptor, temp_path = tempfile.mkstemp(
                dir=token_dir,
                prefix=f".{token_name}.",
                suffix=".tmp",
            )
            # Restrict the empty file before it ever contains credentials.
            self._secure_token_file(temp_path)
            token = os.fdopen(file_descriptor, 'wb')
            file_descriptor = None
            with token:
                pickle.dump(creds, token)
                token.flush()
                os.fsync(token.fileno())

            # A same-directory replacement retains the temporary file's ACL.
            os.replace(temp_path, token_path)
            temp_path = None

        except Exception as e:
            self._log_safely(f"Error saving credentials: {e}")
            raise TokenStoreError(f"Failed to save credentials: {e}") from e
        finally:
            if file_descriptor is not None:
                try:
                    os.close(file_descriptor)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    self._log_safely(
                        "Warning: Could not remove temporary token file: "
                        f"{cleanup_error}"
                    )

        self._log_safely("Saved credentials to token.pickle")
