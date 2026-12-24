"""Pure minimum-move planning for playlist reordering."""

from bisect import bisect_left
from dataclasses import dataclass
from enum import Enum


class PlaylistSortStatus(str, Enum):
    ALREADY_SORTED = "already_sorted"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    LIMITED = "limited"
    FAILED = "failed"
    REMOTE_CHANGED = "remote_changed"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class PlaylistItemSnapshot:
    playlist_item_id: str
    video_id: str
    title: str
    position: int


@dataclass(frozen=True)
class PlaylistMove:
    playlist_item_id: str
    video_id: str
    title: str
    from_position: int
    to_position: int


@dataclass(frozen=True)
class PlaylistSortAnalysis:
    playlist_id: str
    items: tuple
    target_ids: tuple
    moves: tuple
    scan_request_count: int = 0

    @property
    def item_count(self):
        return len(self.items)

    @property
    def planned_updates(self):
        return len(self.moves)


@dataclass(frozen=True)
class PlaylistSortResult:
    status: PlaylistSortStatus
    message: str
    item_count: int
    planned_updates: int
    applied_updates: int
    verified: bool = False

    @property
    def success(self):
        return self.status in {
            PlaylistSortStatus.ALREADY_SORTED,
            PlaylistSortStatus.COMPLETED,
        }


def _longest_increasing_subsequence_ids(current_ids, target_index):
    """Returns one deterministic maximum subsequence already in target order."""
    values = [target_index[item_id] for item_id in current_ids]
    tails = []
    tail_indices = []
    predecessors = [-1] * len(values)

    for index, value in enumerate(values):
        slot = bisect_left(tails, value)
        if slot == len(tails):
            tails.append(value)
            tail_indices.append(index)
        else:
            tails[slot] = value
            tail_indices[slot] = index
        if slot:
            predecessors[index] = tail_indices[slot - 1]

    if not tail_indices:
        return set()

    kept_indices = []
    index = tail_indices[-1]
    while index >= 0:
        kept_indices.append(index)
        index = predecessors[index]
    return {current_ids[index] for index in reversed(kept_indices)}


def build_sort_analysis(playlist_id, items, scan_request_count=0):
    """Builds a verified minimum-update plan for one immutable snapshot."""
    items = tuple(items)
    current_ids = [item.playlist_item_id for item in items]
    if any(not item_id for item_id in current_ids):
        raise ValueError("Playlist snapshot contains an item without an ID")
    if len(set(current_ids)) != len(current_ids):
        raise ValueError("Playlist snapshot contains duplicate playlist-item IDs")

    # Python sorting is stable, so equal lowercase titles retain remote order.
    target_items = tuple(sorted(items, key=lambda item: item.title.lower()))
    target_ids = tuple(item.playlist_item_id for item in target_items)
    target_index = {item_id: index for index, item_id in enumerate(target_ids)}
    kept_ids = _longest_increasing_subsequence_ids(current_ids, target_index)
    by_id = {item.playlist_item_id: item for item in items}

    working = list(current_ids)
    moves = []
    anchor_id = None
    for item_id in reversed(target_ids):
        if item_id in kept_ids:
            anchor_id = item_id
            continue

        source_position = working.index(item_id)
        if anchor_id is None:
            destination_position = len(working) - 1
        else:
            anchor_position = working.index(anchor_id)
            destination_position = (
                anchor_position - 1
                if source_position < anchor_position
                else anchor_position
            )

        item = by_id[item_id]
        moves.append(PlaylistMove(
            playlist_item_id=item_id,
            video_id=item.video_id,
            title=item.title,
            from_position=source_position,
            to_position=destination_position,
        ))
        working.pop(source_position)
        working.insert(destination_position, item_id)
        anchor_id = item_id

    if tuple(working) != target_ids:
        raise RuntimeError("Playlist planner did not produce the target order")
    if len(moves) != len(items) - len(kept_ids):
        raise RuntimeError("Playlist planner did not produce a minimum move plan")

    return PlaylistSortAnalysis(
        playlist_id=playlist_id,
        items=items,
        target_ids=target_ids,
        moves=tuple(moves),
        scan_request_count=scan_request_count,
    )
