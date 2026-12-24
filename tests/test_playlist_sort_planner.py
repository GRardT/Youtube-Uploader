import itertools

from services.playlist_sort_planner import (
    PlaylistItemSnapshot,
    build_sort_analysis,
)


def make_items(order, titles=None):
    titles = titles or {item_id: item_id for item_id in order}
    return [
        PlaylistItemSnapshot(item_id, f"video-{item_id}", titles[item_id], position)
        for position, item_id in enumerate(order)
    ]


def apply_moves(order, moves):
    order = list(order)
    for move in moves:
        assert order.index(move.playlist_item_id) == move.from_position
        item_id = order.pop(move.from_position)
        order.insert(move.to_position, item_id)
    return tuple(order)


def lis_length(values):
    best = [1] * len(values)
    for index in range(len(values)):
        for previous in range(index):
            if values[previous] < values[index]:
                best[index] = max(best[index], best[previous] + 1)
    return max(best, default=0)


def test_planner_is_minimal_for_all_permutations_through_seven_items():
    target = tuple("ABCDEFG")
    target_index = {item_id: index for index, item_id in enumerate(target)}

    for size in range(8):
        expected = target[:size]
        for current in itertools.permutations(expected):
            analysis = build_sort_analysis("playlist", make_items(current))
            values = [target_index[item_id] for item_id in current]

            assert analysis.target_ids == expected
            assert apply_moves(current, analysis.moves) == expected
            assert len(analysis.moves) == size - lis_length(values)


def test_equal_titles_keep_their_remote_relative_order():
    current = ("third", "first", "second")
    titles = {"third": "B", "first": "a", "second": "A"}

    analysis = build_sort_analysis("playlist", make_items(current, titles))

    assert analysis.target_ids == ("first", "second", "third")


def test_duplicate_video_ids_remain_distinct_playlist_items():
    items = [
        PlaylistItemSnapshot("item-b", "same-video", "B", 0),
        PlaylistItemSnapshot("item-a", "same-video", "A", 1),
    ]

    analysis = build_sort_analysis("playlist", items)

    assert analysis.target_ids == ("item-a", "item-b")
    assert len(analysis.moves) == 1


def test_missing_or_duplicate_playlist_item_ids_are_rejected():
    missing = [PlaylistItemSnapshot("", "video", "A", 0)]
    duplicate = [
        PlaylistItemSnapshot("item", "one", "A", 0),
        PlaylistItemSnapshot("item", "two", "B", 1),
    ]

    for items in (missing, duplicate):
        try:
            build_sort_analysis("playlist", items)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid snapshot was accepted")
