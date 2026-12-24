import os

from utils.playlist_pairs import (
    find_playlist_matching_folder,
    get_remembered_playlist,
    normalize_folder_path,
    remember_playlist_for_folder,
)


def test_normalize_folder_path_uses_platform_normalization():
    folder_path = os.path.join("C:\\Videos", "..", "Videos", "Game")

    assert normalize_folder_path(folder_path) == os.path.normcase(os.path.normpath(folder_path))


def test_remember_playlist_for_folder_saves_normalized_key():
    folder_path = os.path.join("C:\\Videos", "Game")

    pairs = remember_playlist_for_folder({}, folder_path, "Game Clips")

    assert pairs == {normalize_folder_path(folder_path): "Game Clips"}


def test_get_remembered_playlist_uses_normalized_key():
    folder_path = os.path.join("C:\\Videos", "Game")
    pairs = {normalize_folder_path(folder_path): "Game Clips"}

    assert get_remembered_playlist(pairs, folder_path) == "Game Clips"


def test_get_remembered_playlist_handles_missing_or_invalid_pairs():
    assert get_remembered_playlist({}, "C:\\Videos\\Game") is None
    assert get_remembered_playlist(None, "C:\\Videos\\Game") is None
    assert get_remembered_playlist({"x": "Playlist"}, "") is None


def test_find_playlist_matching_folder_finds_exact_match():
    folder_path = os.path.join("C:\\Videos", "Game Clips")
    playlist_titles = ["No Playlist", "Game Clips", "Other"]

    assert find_playlist_matching_folder(folder_path, playlist_titles) == "Game Clips"


def test_find_playlist_matching_folder_is_case_insensitive():
    folder_path = os.path.join("C:\\Videos", "game clips")
    playlist_titles = ["No Playlist", "Game Clips"]

    assert find_playlist_matching_folder(folder_path, playlist_titles) == "Game Clips"


def test_find_playlist_matching_folder_ignores_no_playlist():
    assert find_playlist_matching_folder("C:\\Videos\\No Playlist", ["No Playlist"]) is None


def test_find_playlist_matching_folder_rejects_partial_match():
    folder_path = os.path.join("C:\\Videos", "Game")
    playlist_titles = ["No Playlist", "Game Clips"]

    assert find_playlist_matching_folder(folder_path, playlist_titles) is None


def test_find_playlist_matching_folder_handles_trailing_separator():
    folder_path = os.path.join("C:\\Videos", "Game Clips") + os.sep
    playlist_titles = ["No Playlist", "Game Clips"]

    assert find_playlist_matching_folder(folder_path, playlist_titles) == "Game Clips"
