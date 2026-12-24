from utils.playlist_navigation import get_next_title_for_keypress, get_sorted_playlist_titles


def test_get_sorted_playlist_titles_keeps_no_playlist_first():
    titles = ["zeta", "No Playlist", "Alpha", "beta"]

    assert get_sorted_playlist_titles(titles) == [
        "No Playlist",
        "Alpha",
        "beta",
        "zeta",
    ]


def test_get_sorted_playlist_titles_deduplicates_no_playlist():
    titles = ["No Playlist", "Gamma", "No Playlist", "alpha"]

    assert get_sorted_playlist_titles(titles) == [
        "No Playlist",
        "alpha",
        "Gamma",
    ]


def test_get_next_title_for_keypress_selects_first_match():
    titles = ["No Playlist", "Alpha", "beta", "Bravo"]

    assert get_next_title_for_keypress(titles, "No Playlist", "b") == "beta"


def test_get_next_title_for_keypress_cycles_to_next_match():
    titles = ["No Playlist", "Alpha", "beta", "Bravo"]

    assert get_next_title_for_keypress(titles, "beta", "b") == "Bravo"


def test_get_next_title_for_keypress_wraps_to_first_match():
    titles = ["No Playlist", "Alpha", "beta", "Bravo"]

    assert get_next_title_for_keypress(titles, "Bravo", "b") == "beta"


def test_get_next_title_for_keypress_ignores_unmatched_or_control_keys():
    titles = ["No Playlist", "Alpha", "beta"]

    assert get_next_title_for_keypress(titles, "Alpha", "z") == "Alpha"
    assert get_next_title_for_keypress(titles, "Alpha", "\r") == "Alpha"
