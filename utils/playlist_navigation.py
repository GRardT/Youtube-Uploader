# =============================================================================
# playlist_navigation.py - Playlist dropdown ordering and key navigation
# =============================================================================

NO_PLAYLIST_TITLE = "No Playlist"


def get_sorted_playlist_titles(playlist_titles):
    """
    Returns playlist titles for display with No Playlist first.

    Real playlists are sorted alphabetically, ignoring case. Duplicate titles
    are ignored defensively; the YouTube playlist map normally prevents them.
    """
    seen = {NO_PLAYLIST_TITLE}
    real_titles = []

    for title in playlist_titles or []:
        if not isinstance(title, str):
            continue
        if title == NO_PLAYLIST_TITLE or title in seen:
            continue
        seen.add(title)
        real_titles.append(title)

    return [NO_PLAYLIST_TITLE] + sorted(real_titles, key=str.casefold)


def get_next_title_for_keypress(playlist_titles, current_title, key):
    """
    Finds the next playlist whose title starts with the pressed key.

    Matching is case-insensitive, prefix-only, and cycles through display order.
    No Playlist is excluded from key-jump matches.
    """
    if not key or len(key) != 1 or not key.isalnum():
        return current_title

    key = key.casefold()
    matches = [
        title for title in playlist_titles
        if title != NO_PLAYLIST_TITLE and title.casefold().startswith(key)
    ]

    if not matches:
        return current_title

    try:
        current_index = playlist_titles.index(current_title)
    except ValueError:
        current_index = -1

    for title in matches:
        if playlist_titles.index(title) > current_index:
            return title

    return matches[0]
