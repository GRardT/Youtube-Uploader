# =============================================================================
# playlist_pairs.py - Remembered watch-folder to playlist associations
# =============================================================================

import os

from utils.playlist_navigation import NO_PLAYLIST_TITLE


def normalize_folder_path(folder_path):
    """
    Returns a stable key for folder/playlist pair lookups.
    """
    return os.path.normcase(os.path.normpath(folder_path))


def get_remembered_playlist(folder_pairs, folder_path):
    """
    Gets the remembered playlist title for a folder.
    """
    if not isinstance(folder_pairs, dict) or not folder_path:
        return None
    return folder_pairs.get(normalize_folder_path(folder_path))


def remember_playlist_for_folder(folder_pairs, folder_path, playlist_title):
    """
    Returns an updated folder/playlist pair map.
    """
    updated_pairs = dict(folder_pairs or {})
    updated_pairs[normalize_folder_path(folder_path)] = playlist_title
    return updated_pairs


def get_folder_basename(folder_path):
    """
    Returns the selected folder's basename.
    """
    if not folder_path:
        return ""
    return os.path.basename(os.path.normpath(folder_path))


def find_playlist_matching_folder(folder_path, playlist_titles):
    """
    Finds a playlist whose title exactly matches the folder basename.
    """
    folder_name = get_folder_basename(folder_path).casefold()
    if not folder_name:
        return None

    for playlist_title in playlist_titles:
        if playlist_title == NO_PLAYLIST_TITLE:
            continue
        if playlist_title.casefold() == folder_name:
            return playlist_title

    return None
