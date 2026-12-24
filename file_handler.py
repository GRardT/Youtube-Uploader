# =============================================================================
# file_handler.py - File Operations Module
# =============================================================================
# Purpose: Handles all file operations with data integrity guarantees.
#          This module is CRITICAL for preventing data loss.
#
# The upload workflow stages and verifies SHA-256 snapshots, then archives by
# verified same-volume rename. Generic file helpers also retain legacy MD5
# comparison and copy/move operations for compatibility.
# =============================================================================

import hashlib
import os
import shutil
import stat
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple
import config
from utils.logging import LoggerMixin
from utils.config_utils import is_supported_video_file, format_file_size


class FileOperationError(Exception):
    """
    Custom exception for file operation failures.
    
    This allows calling code to distinguish between file operation errors
    and other types of errors (network, API, etc.)
    """
    pass


@dataclass(frozen=True)
class StagingResult:
    success: bool
    message: str
    staging_path: Optional[str] = None
    sha256: Optional[str] = None
    md5: Optional[str] = None
    size: Optional[int] = None
    mtime_ns: Optional[int] = None
    # Failures that may clear up by themselves; nothing was uploaded yet.
    retryable: bool = False
    insufficient_space: bool = False


@dataclass(frozen=True)
class ArchiveResult:
    success: bool
    destination: Optional[str]
    message: str
    verified: bool = False
    source_removed: bool = False


class FileHandler(LoggerMixin):
    """
    Handles all file operations with data integrity guarantees.
    
    This class encapsulates the critical file operations that must never
    corrupt or lose user data. Every operation is designed to be atomic
    and verifiable.
    
    The active upload lifecycle uses `compute_file_hashes`, staging checks,
    and `archive_verified`. `compute_file_hash`, `verify_copy`, and `safe_move`
    remain generic compatibility helpers.
    """
    
    def __init__(self, logger=None):
        """
        Initialize the FileHandler.
        
        Args:
            logger (callable, optional): Function to call for logging messages.
                                        Should accept a string message.
                                        If None, no logging is performed.
        """
        self.logger = logger

    def set_logger(self, logger):
        """
        Update the logger callback.

        This allows changing the logger after initialization,
        e.g., to switch from startup logging to GUI logging.

        Args:
            logger (callable): Function to call for logging messages
        """
        self.logger = logger

    # -------------------------------------------------------------------------
    # Path Validation (Security)
    # -------------------------------------------------------------------------
    
    def validate_path(self, filepath, base_dir=None):
        """
        Validates that a file path is safe to use.
        
        This prevents directory traversal attacks where a malicious filename
        could try to escape the intended directory using ".." or absolute paths.
        
        Args:
            filepath (str): Path to validate
            base_dir (str, optional): Base directory that filepath must be within.
                                     If None, only checks for obvious attacks.
        
        Returns:
            bool: True if path is safe, False otherwise
            
        Security Checks:
        - No ".." components (prevents traversal up directories)
        - If base_dir provided, ensures resolved path is within base_dir
        - Checks for null bytes (can cause issues on some systems)
        
        Example:
            >>> fh = FileHandler()
            >>> fh.validate_path("video.mp4", "C:/WatchFolder")
            True
            >>> fh.validate_path("../../../etc/passwd", "C:/WatchFolder")
            False
        """
        try:
            # Check for null bytes (security issue on some systems)
            if '\0' in filepath:
                self._log(f"Path validation failed: null byte in path: {filepath}")
                return False
            
            # Resolve to absolute path (follows symlinks, resolves ..)
            abs_path = Path(filepath).resolve()
            
            # If base_dir is specified, ensure the file is within it
            if base_dir:
                base_path = Path(base_dir).resolve()
                try:
                    # relative_to() raises ValueError if abs_path is not under base_path
                    abs_path.relative_to(base_path)
                except ValueError:
                    self._log(f"Path validation failed: {filepath} is outside {base_dir}")
                    return False
            
            return True
            
        except Exception as e:
            self._log(f"Error validating path {filepath}: {str(e)}")
            return False
    
    # -------------------------------------------------------------------------
    # Legacy MD5 Hash Helper
    # -------------------------------------------------------------------------
    
    def compute_file_hash(self, filepath):
        """
        Computes the legacy-compatible MD5 fingerprint of a file.
        
        This is the SAME algorithm as the original implementation:
        - Uses 64KB chunks for memory efficiency
        - Returns hexdigest (32-character hex string)
        
        The active upload lifecycle uses SHA-256 as its primary identity and
        retains MD5 only for compatibility with older history records.
        
        Args:
            filepath (str): Path to the file to hash
            
        Returns:
            str: MD5 hash as hexadecimal string (32 chars), or None on error
            
        Example:
            >>> fh = FileHandler()
            >>> hash1 = fh.compute_file_hash("video.mp4")
            >>> hash2 = fh.compute_file_hash("video_copy.mp4")
            >>> hash1 == hash2  # True if files are identical
            
        Note:
            This reads the entire file, so it may take time for large videos.
            For a 1GB file, this typically takes 2-5 seconds.
        """
        try:
            # Validate the path exists and is a file
            if not os.path.isfile(filepath):
                self._log(f"Cannot hash: {filepath} is not a file")
                return None

            # Get file size for progress tracking
            file_size = os.path.getsize(filepath)
            filename = os.path.basename(filepath)

            # Format file size for display
            size_str = format_file_size(file_size)

            self._log(f"Hashing {filename} ({size_str})...")

            # Initialize MD5 hasher
            hasher = hashlib.md5()

            # Track progress
            bytes_read = 0
            last_logged_percent = 0

            # Read file in chunks to avoid loading entire file into memory
            # This is critical for large video files (can be several GB)
            with open(filepath, 'rb') as f:
                while True:
                    # Read one chunk (64KB by default from config)
                    chunk = f.read(config.MD5_CHUNK_SIZE)

                    # If chunk is empty, we've reached end of file
                    if not chunk:
                        break

                    # Update hash with this chunk
                    hasher.update(chunk)

                    # Track and log progress every 10%
                    bytes_read += len(chunk)
                    if file_size > 0:
                        current_percent = int((bytes_read / file_size) * 100)
                        # Log at 10% intervals (10, 20, 30, etc.)
                        if current_percent >= last_logged_percent + 10:
                            last_logged_percent = (current_percent // 10) * 10
                            # Format bytes read
                            read_str = format_file_size(bytes_read)
                            self._log(f"Hashing {filename}: {last_logged_percent}% ({read_str} / {size_str})")

            # Return hash as hexadecimal string
            hash_value = hasher.hexdigest()
            self._log(f"Hash complete for {filename}: {hash_value}")
            return hash_value
            
        except PermissionError:
            self._log(f"Permission denied reading file: {filepath}")
            return None
        except IOError as e:
            self._log(f"I/O error reading file {filepath}: {str(e)}")
            return None
        except Exception as e:
            self._log(f"Unexpected error computing hash for {filepath}: {str(e)}")
            return None

    def compute_file_hashes(self, filepath):
        """Returns stable SHA-256 and MD5 fingerprints for one file snapshot."""
        try:
            before = os.stat(filepath)
            sha256 = hashlib.sha256()
            md5 = hashlib.md5()

            with open(filepath, 'rb') as file_handle:
                while True:
                    chunk = file_handle.read(config.MD5_CHUNK_SIZE)
                    if not chunk:
                        break
                    sha256.update(chunk)
                    md5.update(chunk)

            after = os.stat(filepath)
            if (
                before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                self._log(f"File changed while hashing: {filepath}")
                return None

            return {
                'sha256': sha256.hexdigest(),
                'md5': md5.hexdigest(),
                'size': after.st_size,
                'mtime_ns': after.st_mtime_ns,
            }
        except Exception as error:
            self._log(f"Could not compute stable hashes for {filepath}: {error}")
            return None

    def create_verified_staging_copy(self, source_path, staging_path):
        """Creates an immutable, independently hash-verified upload snapshot."""
        source_path = os.path.abspath(source_path)
        staging_path = os.path.abspath(staging_path)
        staging_directory = os.path.dirname(staging_path)
        part_path = f"{staging_path}.part"
        operation = 'inspect source'
        copied_bytes = 0

        try:
            source_before = os.stat(source_path)
            operation = 'prepare staging directory'
            os.makedirs(staging_directory, exist_ok=True)
            free_bytes = shutil.disk_usage(staging_directory).free
            required_bytes = (
                source_before.st_size + config.STAGING_FREE_SPACE_RESERVE_BYTES
            )
            if free_bytes < required_bytes:
                return StagingResult(
                    False,
                    f"Insufficient staging space: need {required_bytes} bytes, have {free_bytes}",
                    retryable=True,
                    insufficient_space=True,
                )

            if os.path.exists(staging_path):
                operation = 'verify existing snapshot'
                source_hashes = self.compute_file_hashes(source_path)
                staging_hashes = self.compute_file_hashes(staging_path)
                if source_hashes and staging_hashes and (
                    source_hashes['sha256'] == staging_hashes['sha256']
                    and source_hashes['size'] == staging_hashes['size']
                ):
                    os.chmod(staging_path, stat.S_IREAD)
                    return StagingResult(
                        True,
                        'Existing staging snapshot verified',
                        staging_path,
                        staging_hashes['sha256'],
                        staging_hashes['md5'],
                        staging_hashes['size'],
                        source_hashes['mtime_ns'],
                    )
                return StagingResult(False, 'Existing staging snapshot does not match source')

            if os.path.exists(part_path):
                operation = 'remove incomplete snapshot'
                os.remove(part_path)

            source_sha256 = hashlib.sha256()
            source_md5 = hashlib.md5()
            operation = 'open source and temporary snapshot'
            with open(source_path, 'rb') as source, open(part_path, 'xb') as destination:
                while True:
                    operation = 'read source'
                    chunk = source.read(config.COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    operation = 'write temporary snapshot'
                    destination.write(chunk)
                    copied_bytes += len(chunk)
                    source_sha256.update(chunk)
                    source_md5.update(chunk)
                operation = 'flush temporary snapshot'
                destination.flush()
                operation = 'sync temporary snapshot to disk'
                os.fsync(destination.fileno())
                operation = 'close source and temporary snapshot'

            operation = 'recheck source metadata'
            source_after = os.stat(source_path)
            if (
                source_before.st_size != source_after.st_size
                or source_before.st_mtime_ns != source_after.st_mtime_ns
            ):
                os.remove(part_path)
                return StagingResult(
                    False,
                    'Source changed while creating staging snapshot',
                    retryable=True,
                )

            operation = 'verify temporary snapshot'
            staged_hashes = self.compute_file_hashes(part_path)
            expected_sha256 = source_sha256.hexdigest()
            if not staged_hashes or (
                staged_hashes['sha256'] != expected_sha256
                or staged_hashes['size'] != source_after.st_size
            ):
                if os.path.exists(part_path):
                    os.remove(part_path)
                return StagingResult(
                    False, 'Staging copy verification failed', retryable=True
                )

            operation = 'publish verified snapshot'
            os.replace(part_path, staging_path)
            operation = 'protect verified snapshot'
            os.chmod(staging_path, stat.S_IREAD)
            return StagingResult(
                True,
                'Staging snapshot created and verified',
                staging_path,
                expected_sha256,
                source_md5.hexdigest(),
                source_after.st_size,
                source_after.st_mtime_ns,
            )
        except Exception as error:
            message = (
                f"Could not create staging snapshot during {operation} "
                f"after {copied_bytes} bytes: {error}"
            )
            try:
                self._log(
                    f"{message}\nSource: {source_path}\nStaging: {staging_path}\n"
                    f"{traceback.format_exc()}"
                )
            except Exception:
                # Diagnostics must not mask the I/O error or prevent cleanup.
                pass
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except Exception:
                pass
            return StagingResult(False, message, retryable=True)

    def select_archive_destination(self, source_path, expected_sha256, job_id):
        """Selects a deterministic destination without replacing existing data."""
        uploaded_directory = os.path.join(
            os.path.dirname(source_path), config.UPLOADED_FOLDER_NAME
        )
        filename = os.path.basename(source_path)
        original = os.path.join(uploaded_directory, filename)
        if not os.path.exists(original):
            return original

        stem, extension = os.path.splitext(filename)
        candidate_stem = f"{stem}__{job_id}"
        counter = 0
        while True:
            suffix = '' if counter == 0 else f"_{counter}"
            candidate = os.path.join(
                uploaded_directory, f"{candidate_stem}{suffix}{extension}"
            )
            if not os.path.exists(candidate):
                return candidate
            counter += 1

    def archive_verified(
        self,
        source_path,
        staging_path,
        destination_path,
        expected_sha256,
        job_id,
        source_claim_path=None,
    ):
        """Atomically moves a verified source through a durable claim path."""
        destination_path = os.path.abspath(destination_path)
        destination_directory = os.path.dirname(destination_path)
        source_claim_path = source_claim_path or os.path.join(
            os.path.dirname(staging_path), f"source__{os.path.basename(source_path)}"
        )
        source_claim_path = os.path.abspath(source_claim_path)

        try:
            staging_hashes = self.compute_file_hashes(staging_path)
            if not staging_hashes or staging_hashes['sha256'] != expected_sha256:
                return ArchiveResult(
                    False, destination_path, 'Staging snapshot failed archive verification'
                )

            os.makedirs(destination_directory, exist_ok=True)
            if os.path.exists(destination_path):
                destination_hashes = self.compute_file_hashes(destination_path)
                if not destination_hashes or destination_hashes['sha256'] != expected_sha256:
                    return ArchiveResult(
                        False,
                        destination_path,
                        'Archive destination exists with different content',
                    )
                if os.path.exists(source_path) or os.path.exists(source_claim_path):
                    return ArchiveResult(
                        False,
                        destination_path,
                        'Verified archive exists but another source copy also exists; '
                        'automatic deletion is forbidden',
                        verified=True,
                    )
                return ArchiveResult(
                    True,
                    destination_path,
                    'Previously published archive verified',
                    verified=True,
                    source_removed=True,
                )

            if os.path.exists(source_path) and os.path.exists(source_claim_path):
                return ArchiveResult(
                    False,
                    destination_path,
                    'Both source and claimed source exist; operator review is required',
                )

            if not os.path.exists(source_claim_path):
                if not os.path.exists(source_path):
                    return ArchiveResult(
                        False,
                        destination_path,
                        'Source, claimed source, and archive destination are all missing',
                    )
                source_hashes = self.compute_file_hashes(source_path)
                if not source_hashes or source_hashes['sha256'] != expected_sha256:
                    return ArchiveResult(
                        False,
                        destination_path,
                        'Source changed after staging; preserving source and staging copy',
                    )
                try:
                    os.rename(source_path, source_claim_path)
                except Exception as error:
                    return ArchiveResult(
                        False,
                        destination_path,
                        f"Could not atomically claim source for archival: {error}",
                    )

            claimed_hashes = self.compute_file_hashes(source_claim_path)
            if not claimed_hashes or claimed_hashes['sha256'] != expected_sha256:
                try:
                    if not os.path.exists(source_path):
                        os.rename(source_claim_path, source_path)
                except Exception:
                    pass
                return ArchiveResult(
                    False,
                    destination_path,
                    'Claimed source changed; archival stopped and data was preserved',
                )

            try:
                os.rename(source_claim_path, destination_path)
            except Exception as error:
                try:
                    if not os.path.exists(source_path) and os.path.exists(source_claim_path):
                        os.rename(source_claim_path, source_path)
                except Exception:
                    pass
                return ArchiveResult(
                    False,
                    destination_path,
                    f"Could not atomically publish archive: {error}",
                )

            destination_hashes = self.compute_file_hashes(destination_path)
            if not destination_hashes or destination_hashes['sha256'] != expected_sha256:
                try:
                    if not os.path.exists(source_path):
                        os.rename(destination_path, source_path)
                except Exception:
                    pass
                return ArchiveResult(
                    False,
                    destination_path,
                    'Published archive hash changed; data was preserved for review',
                )

            if os.path.exists(source_path) or os.path.exists(source_claim_path):
                return ArchiveResult(
                    False,
                    destination_path,
                    'Archive verified but an unexpected source copy remains',
                    verified=True,
                )

            return ArchiveResult(
                True,
                destination_path,
                'Source atomically archived and verified',
                verified=True,
                source_removed=True,
            )
        except Exception as error:
            return ArchiveResult(
                False, destination_path, f"Verified archive operation failed: {error}"
            )
    
    # -------------------------------------------------------------------------
    # File Verification (Data Integrity)
    # -------------------------------------------------------------------------
    
    def verify_copy(self, source_path, destination_path, cached_source_hash=None):
        """
        Compares two files using MD5 fingerprints for legacy generic file-copy
        verification. The active upload lifecycle uses SHA-256 snapshot checks.

        This helper is separate from the active upload archive path. It checks
        that copied files have matching MD5 fingerprints before a caller may
        choose to remove the source.

        Supports hash caching to avoid redundant hash computation.
        If cached_source_hash is provided, it's used instead of recomputing.

        Args:
            source_path (str): Path to original file
            destination_path (str): Path to copied file
            cached_source_hash (str, optional): Pre-computed hash of source file

        Returns:
            bool: True if files are identical, False otherwise

        Example:
            >>> fh = FileHandler()
            >>> shutil.copy2("video.mp4", "backup/video.mp4")
            >>> if fh.verify_copy("video.mp4", "backup/video.mp4"):
            ...     os.remove("video.mp4")  # Safe to delete original

        Note:
            This computes hashes for both files, so it takes time for large files.
            For a 1GB file, this typically takes 4-10 seconds total.
            Using cached_source_hash can save 2-5 seconds for large files.
        """
        try:
            # Use cached hash or compute hash of original file
            if cached_source_hash:
                source_hash = cached_source_hash
                self._log(f"Using cached hash for {os.path.basename(source_path)}: {source_hash}")
            else:
                source_hash = self.compute_file_hash(source_path)
                if source_hash is None:
                    self._log(f"Failed to hash source file: {source_path}")
                    return False

            # Compute hash of copied file
            dest_hash = self.compute_file_hash(destination_path)
            if dest_hash is None:
                self._log(f"Failed to hash destination file: {destination_path}")
                return False

            # Compare hashes
            if source_hash == dest_hash:
                self._log(f"Copy verification successful: {os.path.basename(source_path)}")
                return True
            else:
                self._log(f"Copy verification FAILED: {os.path.basename(source_path)} "
                         f"(source: {source_hash}, dest: {dest_hash})")
                return False

        except Exception as e:
            self._log(f"Error during copy verification: {str(e)}")
            return False
    
    # -------------------------------------------------------------------------
    # Safe File Operations (Atomic Operations)
    # -------------------------------------------------------------------------
    
    def safe_copy_and_verify(self, source_path, destination_path, cached_source_hash=None):
        """
        Safely copies a file and verifies the copy is identical.

        This is an atomic operation from the caller's perspective:
        - Either the copy succeeds and is verified (returns True)
        - Or something fails and no changes are made (returns False)

        Supports hash caching to avoid redundant hash computation.

        Args:
            source_path (str): Path to file to copy
            destination_path (str): Where to copy the file
            cached_source_hash (str, optional): Pre-computed hash of source file

        Returns:
            bool: True if copy succeeded and was verified, False otherwise

        Side Effects:
            - Creates destination_path file if successful
            - Preserves metadata (timestamps, permissions) via shutil.copy2

        Example:
            >>> fh = FileHandler()
            >>> if fh.safe_copy_and_verify("video.mp4", "backup/video.mp4"):
            ...     print("Copy verified!")
        """
        try:
            # Validate both paths
            if not os.path.isfile(source_path):
                self._log(f"Source file does not exist: {source_path}")
                return False

            # Ensure destination directory exists
            dest_dir = os.path.dirname(destination_path)
            if dest_dir and not os.path.exists(dest_dir):
                self._log(f"Destination directory does not exist: {dest_dir}")
                return False

            # Copy file with progress logging
            # Using chunked copy instead of shutil.copy2 for visibility
            filename = os.path.basename(source_path)
            file_size = os.path.getsize(source_path)

            # Format file size for display
            size_str = format_file_size(file_size)

            self._log(f"Copying {filename} ({size_str})...")

            bytes_copied = 0
            last_logged_percent = 0

            with open(source_path, 'rb') as src, open(destination_path, 'wb') as dst:
                while True:
                    # Use larger chunk size for copying (more efficient writes)
                    chunk = src.read(config.COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    dst.write(chunk)

                    # Track and log progress every 10%
                    bytes_copied += len(chunk)
                    if file_size > 0:
                        current_percent = int((bytes_copied / file_size) * 100)
                        if current_percent >= last_logged_percent + 10:
                            last_logged_percent = (current_percent // 10) * 10
                            copied_str = format_file_size(bytes_copied)
                            self._log(f"Copying {filename}: {last_logged_percent}% ({copied_str} / {size_str})")

            # Preserve metadata (timestamps, permissions) like shutil.copy2
            shutil.copystat(source_path, destination_path)
            self._log(f"Copy complete for {filename}")

            # Verify the copy is identical (using cached hash if available)
            if self.verify_copy(source_path, destination_path, cached_source_hash):
                self._log(f"Successfully copied and verified: {os.path.basename(source_path)}")
                return True
            else:
                self._log(f"Copy verification failed for: {os.path.basename(source_path)}")
                # Clean up the failed copy
                try:
                    if os.path.exists(destination_path):
                        os.remove(destination_path)
                        self._log(f"Cleaned up failed copy: {destination_path}")
                except Exception as cleanup_error:
                    self._log(f"Warning: Could not clean up failed copy: {cleanup_error}")
                return False

        except PermissionError:
            self._log(f"Permission denied copying {source_path} to {destination_path}")
            return False
        except IOError as e:
            self._log(f"I/O error copying file: {str(e)}")
            return False
        except Exception as e:
            self._log(f"Unexpected error copying file: {str(e)}")
            return False
    
    def _are_on_same_drive(self, path1, path2):
        """
        Check if two paths are on the same drive/filesystem.

        On Windows, compares drive letters.
        On Unix, compares mount points via os.stat().st_dev.

        Args:
            path1 (str): First path
            path2 (str): Second path

        Returns:
            bool: True if both paths are on the same drive/filesystem
        """
        try:
            # Resolve to absolute paths
            abs1 = os.path.abspath(path1)
            abs2 = os.path.abspath(path2)

            if os.name == 'nt':  # Windows
                # Compare drive letters (case-insensitive)
                drive1 = os.path.splitdrive(abs1)[0].upper()
                drive2 = os.path.splitdrive(abs2)[0].upper()
                return drive1 == drive2
            else:  # Unix/Linux/Mac
                # Compare device IDs
                # For destination, check parent directory since file may not exist yet
                stat1 = os.stat(abs1)
                parent2 = os.path.dirname(abs2)
                stat2 = os.stat(parent2) if os.path.exists(parent2) else os.stat(abs2)
                return stat1.st_dev == stat2.st_dev
        except Exception:
            # If we can't determine, assume different drives (use safe copy)
            return False

    def safe_move(self, source_path, destination_path, cached_source_hash=None):
        """
        Safely moves a file with optimized handling for same-drive operations.

        For SAME-DRIVE moves (instant):
        1. Check if destination exists; if so, add timestamp suffix
        2. Use os.rename() which is atomic and instant (just updates metadata)

        For CROSS-DRIVE moves (copy + verify):
        1. Check if destination exists; if so, add timestamp suffix
        2. Copy the file to destination
        3. Verify the copy is identical (MD5 hash comparison)
        4. Delete the original with retry logic

        If any step fails, the original file is preserved.
        Supports hash caching to avoid redundant hash computation for cross-drive moves.

        Args:
            source_path (str): Path to file to move
            destination_path (str): Where to move the file
            cached_source_hash (str, optional): Pre-computed hash of source file
                                                (only used for cross-drive moves)

        Returns:
            Tuple[bool, str]: (success, message)
                success (bool): True if move succeeded, False otherwise
                message (str): Description of what happened

        Example:
            >>> fh = FileHandler()
            >>> success, msg = fh.safe_move("video.mp4", "Uploaded/video.mp4")
            >>> if success:
            ...     print(f"Moved successfully: {msg}")
            ... else:
            ...     print(f"Move failed: {msg}")
        """
        import time
        try:
            # Step 0: Check if destination exists; if so, add timestamp suffix
            if os.path.exists(destination_path):
                # Extract components
                dest_dir = os.path.dirname(destination_path)
                dest_filename = os.path.basename(destination_path)
                name_without_ext, ext = os.path.splitext(dest_filename)

                # Add timestamp suffix
                from datetime import datetime
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                new_filename = f"{name_without_ext}_{timestamp}{ext}"
                destination_path = os.path.join(dest_dir, new_filename)

                self._log(f"Destination file exists; using {new_filename} instead")

            # Ensure destination directory exists
            dest_dir = os.path.dirname(destination_path)
            if dest_dir and not os.path.exists(dest_dir):
                try:
                    os.makedirs(dest_dir, exist_ok=True)
                except Exception as e:
                    return False, f"Could not create destination directory: {e}"

            # Check if source and destination are on the same drive
            same_drive = self._are_on_same_drive(source_path, destination_path)

            if same_drive:
                # FAST PATH: Same drive - use atomic rename (instant, no copying)
                # os.rename() is atomic on the same filesystem - it either succeeds
                # completely or fails completely, no partial state possible
                try:
                    os.rename(source_path, destination_path)
                    msg = f"Successfully moved {os.path.basename(source_path)}"
                    self._log(msg)
                    return True, msg
                except OSError as e:
                    # If rename fails (e.g., file locked), fall back to copy+delete
                    self._log(f"Fast move failed ({e}), falling back to copy+verify...")
                    # Continue to slow path below
                    same_drive = False

            if not same_drive:
                # SLOW PATH: Cross-drive or rename failed - copy + verify + delete
                # Step 1: Copy and verify (using cached hash if available)
                if not self.safe_copy_and_verify(source_path, destination_path, cached_source_hash):
                    return False, "Copy or verification failed"

                # Step 2: Delete original with retry logic (exponential backoff)
                # This handles file locks from antivirus or slow disk I/O
                last_error = None
                for attempt in range(config.MAX_FILE_OPERATION_RETRIES):
                    try:
                        # Wait before attempting delete (increases with each retry)
                        if attempt == 0:
                            delay = config.INITIAL_FILE_OPERATION_DELAY
                        else:
                            delay = min(
                                config.INITIAL_FILE_OPERATION_DELAY * (2 ** attempt),
                                config.MAX_FILE_OPERATION_DELAY
                            )

                        if delay > 0:
                            time.sleep(delay)

                        # Attempt to delete the original file
                        os.remove(source_path)

                        # Success!
                        msg = f"Successfully moved {os.path.basename(source_path)}"
                        if attempt > 0:
                            msg += f" (after {attempt + 1} attempts)"
                        self._log(msg)
                        return True, msg

                    except PermissionError as e:
                        last_error = e
                        if attempt < config.MAX_FILE_OPERATION_RETRIES - 1:
                            self._log(f"File locked (attempt {attempt + 1}/{config.MAX_FILE_OPERATION_RETRIES}), "
                                    f"retrying in {delay:.1f}s...")
                            continue
                        else:
                            msg = (f"Could not delete original file after {config.MAX_FILE_OPERATION_RETRIES} attempts "
                                 f"(file may be locked by antivirus or another process): {source_path}")
                            self._log(msg)
                            return False, msg

                    except Exception as e:
                        last_error = e
                        if attempt < config.MAX_FILE_OPERATION_RETRIES - 1:
                            self._log(f"Error deleting file (attempt {attempt + 1}/{config.MAX_FILE_OPERATION_RETRIES}): {str(e)}, "
                                    f"retrying in {delay:.1f}s...")
                            continue
                        else:
                            msg = f"Could not delete original file after {config.MAX_FILE_OPERATION_RETRIES} attempts: {str(e)}"
                            self._log(msg)
                            return False, msg

                # Should not reach here, but just in case
                msg = f"Could not delete original file: {str(last_error)}"
                self._log(msg)
                return False, msg

        except Exception as e:
            msg = f"Error during safe move: {str(e)}"
            self._log(msg)
            return False, msg
    
    # -------------------------------------------------------------------------
    # Directory Operations
    # -------------------------------------------------------------------------
    
    def ensure_directory_exists(self, directory_path):
        """
        Ensures a directory exists, creating it if necessary.
        
        This is safe to call multiple times - if the directory already exists,
        no error is raised.
        
        Args:
            directory_path (str): Path to directory to create
            
        Returns:
            bool: True if directory exists (or was created), False on error
            
        Example:
            >>> fh = FileHandler()
            >>> fh.ensure_directory_exists("C:/Videos/Uploaded")
            True
        """
        try:
            os.makedirs(directory_path, exist_ok=True)
            return True
        except PermissionError:
            self._log(f"Permission denied creating directory: {directory_path}")
            return False
        except Exception as e:
            self._log(f"Error creating directory {directory_path}: {str(e)}")
            return False
    
    def _get_video_files(self, directory_path, log_result=True):
        """
        Returns a list of video files in a directory.
        
        Only returns files with supported extensions (from config).
        Files are sorted alphabetically for predictable upload order.
        
        Args:
            directory_path (str): Path to directory to scan
            
        Returns:
            list: List of filenames (not full paths) of video files
            
        Example:
            >>> fh = FileHandler()
            >>> videos = fh.get_video_files("C:/Videos")
            >>> print(videos)
            ['clip1.mp4', 'clip2.mov', 'recording.avi']
        """
        try:
            if not os.path.isdir(directory_path):
                self._log(f"Not a directory: {directory_path}")
                return []
            
            # List all files in directory
            all_files = os.listdir(directory_path)
            
            # Filter to direct video files whose resolved paths remain inside
            # the selected directory. This rejects symlinks/reparse points that
            # escape the watch folder while preserving normal filename handling.
            video_files = []
            for filename in all_files:
                if not is_supported_video_file(filename):
                    continue

                filepath = os.path.join(directory_path, filename)
                if not os.path.isfile(filepath):
                    continue

                if not self.validate_path(filepath, base_dir=directory_path):
                    continue

                video_files.append(filename)
            
            # Sort alphabetically for predictable order
            video_files.sort()
            
            if log_result:
                self._log(f"Found {len(video_files)} video file(s) in {directory_path}")
            return video_files
            
        except PermissionError:
            self._log(f"Permission denied accessing directory: {directory_path}")
            return []
        except Exception as e:
            self._log(f"Error listing video files in {directory_path}: {str(e)}")
            return []

    def get_video_files(self, directory_path):
        """
        Returns a logged list of uploadable video files in a directory.
        """
        return self._get_video_files(directory_path, log_result=True)

    def is_watch_file_settled(self, filepath):
        """Returns whether a watched file has been unchanged long enough."""
        try:
            stat_result = os.stat(filepath)
        except OSError as error:
            self._log(f"Could not stat watched file {filepath}: {error}")
            return False

        age_seconds = max(0, (time.time_ns() - stat_result.st_mtime_ns) / 1_000_000_000)
        return age_seconds >= config.WATCH_FILE_SETTLE_SECONDS

    def get_ready_video_files(self, directory_path):
        """Returns watched videos with a marker or sufficient unchanged age."""
        ready_files = []
        for filename in self._get_video_files(directory_path, log_result=False):
            filepath = os.path.join(directory_path, filename)
            marker_path = filepath + config.READY_MARKER_SUFFIX
            try:
                if os.path.isfile(marker_path):
                    if os.stat(marker_path).st_mtime_ns < os.stat(filepath).st_mtime_ns:
                        self._log(f"Ignoring stale ready marker for {filename}")
                    else:
                        ready_files.append(filename)
                        continue

                if self.is_watch_file_settled(filepath):
                    ready_files.append(filename)
            except OSError as error:
                self._log(f"Could not validate watched file readiness for {filename}: {error}")
        self._log(f"Found {len(ready_files)} ready video file(s) in {directory_path}")
        return ready_files

    def count_video_files(self, directory_path):
        """
        Returns the number of uploadable video files in a directory.
        """
        return len(self._get_video_files(directory_path, log_result=False))
    
    # -------------------------------------------------------------------------
    # File Information
    # -------------------------------------------------------------------------
    
    def get_file_size_mb(self, filepath):
        """
        Returns the size of a file in megabytes.
        
        Useful for logging and progress indication.
        
        Args:
            filepath (str): Path to file
            
        Returns:
            float: File size in MB, or 0 on error
            
        Example:
            >>> fh = FileHandler()
            >>> size = fh.get_file_size_mb("video.mp4")
            >>> print(f"File size: {size:.2f} MB")
        """
        try:
            size_bytes = os.path.getsize(filepath)
            size_mb = size_bytes / (1024 * 1024)
            return size_mb
        except Exception as e:
            self._log(f"Error getting file size for {filepath}: {str(e)}")
            return 0
