# =============================================================================
# config_utils.py - Config Helper Functions
# =============================================================================
# Purpose: Helper functions that use config constants.
# =============================================================================

import os
import config


def get_uploaded_folder_path(watch_folder):
    """
    Returns the full path to the 'Uploaded' subfolder within the watch folder.

    Args:
        watch_folder (str): Path to the watch folder

    Returns:
        str: Full path to the Uploaded subfolder

    Example:
        >>> get_uploaded_folder_path("C:/Videos")
        "C:/Videos/Uploaded"
    """
    return os.path.join(watch_folder, config.UPLOADED_FOLDER_NAME)


def is_supported_video_file(filename):
    """
    Checks if a filename has a supported video extension.

    Args:
        filename (str): Name of the file to check

    Returns:
        bool: True if file has a supported video extension, False otherwise

    Example:
        >>> is_supported_video_file("video.mp4")
        True
        >>> is_supported_video_file("document.pdf")
        False
    """
    return filename.lower().endswith(config.SUPPORTED_VIDEO_EXTENSIONS)


def format_file_size(size_bytes):
    """
    Formats a file size in bytes to a human-readable string.

    Args:
        size_bytes (int): File size in bytes

    Returns:
        str: Formatted file size (e.g., "1.5 GB", "500 MB")

    Example:
        >>> format_file_size(1536)
        "1.50 KB"
        >>> format_file_size(1073741824)
        "1.00 GB"
    """
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.2f} KB"
    elif size_bytes < 1024 ** 3:
        return f"{size_bytes / (1024 ** 2):.2f} MB"
    else:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
