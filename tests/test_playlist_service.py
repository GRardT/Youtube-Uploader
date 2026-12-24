import threading

import config
from services.playlist_service import PlaylistService
from services.playlist_sort_planner import PlaylistSortStatus


class FakeRequest:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    def execute(self):
        if self.error:
            raise self.error
        return self.response


class FakePlaylistsResource:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.insert_calls = []

    def insert(self, **kwargs):
        self.insert_calls.append(kwargs)
        return FakeRequest(self.response, self.error)


class FakeYouTube:
    def __init__(self, response=None, error=None):
        self.playlists_resource = FakePlaylistsResource(response, error)

    def playlists(self):
        return self.playlists_resource


def test_create_playlist_posts_title_privacy_and_returns_id():
    youtube = FakeYouTube(response={"id": "playlist-1"})
    service = PlaylistService(youtube, state_manager=None)

    success, message, playlist_id = service.create_playlist("Game Clips", "unlisted")

    assert success is True
    assert playlist_id == "playlist-1"
    assert "Created playlist" in message
    assert youtube.playlists_resource.insert_calls == [
        {
            "part": "snippet,status",
            "body": {
                "snippet": {"title": "Game Clips"},
                "status": {"privacyStatus": "unlisted"},
            },
        }
    ]


def test_create_playlist_fails_when_response_has_no_id():
    youtube = FakeYouTube(response={})
    service = PlaylistService(youtube, state_manager=None)

    success, message, playlist_id = service.create_playlist("Game Clips", "unlisted")

    assert success is False
    assert playlist_id is None
    assert "did not include an ID" in message


def test_create_playlist_handles_http_error(monkeypatch):
    class FakeHttpError(Exception):
        pass

    monkeypatch.setattr("services.playlist_service.HttpError", FakeHttpError)
    youtube = FakeYouTube(error=FakeHttpError("quota"))
    service = PlaylistService(youtube, state_manager=None)

    success, message, playlist_id = service.create_playlist("Game Clips", "unlisted")

    assert success is False
    assert playlist_id is None
    assert "YouTube API error" in message


class CallbackRequest:
    def __init__(self, callback):
        self.callback = callback

    def execute(self):
        return self.callback()


class MutablePlaylistItemsResource:
    def __init__(self, entries):
        self.entries = list(entries)
        self.list_calls = []
        self.update_calls = []
        self.update_error = None
        self.response_override = None
        self.after_update = None

    def _response_items(self):
        return [
            {
                'id': item_id,
                'snippet': {'title': title, 'position': position},
                'contentDetails': {'videoId': video_id},
            }
            for position, (item_id, video_id, title) in enumerate(self.entries)
        ]

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        page_start = int(kwargs.get('pageToken') or 0)

        def respond():
            items = self._response_items()[page_start:page_start + 50]
            response = {'items': items}
            if page_start + 50 < len(self.entries):
                response['nextPageToken'] = str(page_start + 50)
            return response

        return CallbackRequest(respond)

    def update(self, **kwargs):
        self.update_calls.append(kwargs)

        def respond():
            if self.update_error:
                raise self.update_error
            body = kwargs['body']
            item_id = body['id']
            destination = body['snippet']['position']
            source = next(
                index for index, entry in enumerate(self.entries)
                if entry[0] == item_id
            )
            entry = self.entries.pop(source)
            self.entries.insert(destination, entry)
            if self.after_update:
                self.after_update(self)
            if self.response_override is not None:
                return self.response_override
            return {'id': item_id, 'snippet': {'position': destination}}

        return CallbackRequest(respond)


class SortYouTube:
    def __init__(self, entries):
        self.playlist_items = MutablePlaylistItemsResource(entries)

    def playlistItems(self):
        return self.playlist_items


class SortState:
    def __init__(self):
        self.markers = {}
        self.save_attempts = 0

    def save_playlist_sort_marker(self, playlist_id, **marker):
        self.save_attempts += 1
        self.markers[playlist_id] = marker

    def clear_playlist_sort_marker(self, playlist_id):
        self.markers.pop(playlist_id, None)


class FailingSortState(SortState):
    def __init__(self, fail_on_save_attempts):
        super().__init__()
        self.fail_on_save_attempts = set(fail_on_save_attempts)

    def save_playlist_sort_marker(self, playlist_id, **marker):
        self.save_attempts += 1
        if self.save_attempts in self.fail_on_save_attempts:
            raise OSError(f'marker write {self.save_attempts} failed')
        self.markers[playlist_id] = marker


def make_sort_service(
    monkeypatch,
    entries,
    quota_calls=None,
    state=None,
    logger=None,
):
    monkeypatch.setattr(config, 'PLAYLIST_SORT_UPDATE_INTERVAL_SECONDS', 0)
    youtube = SortYouTube(entries)
    state = state or SortState()
    service = PlaylistService(
        youtube,
        state,
        logger=logger,
        quota_recorder=(lambda: quota_calls.append(True)) if quota_calls is not None else None,
    )
    return service, youtube.playlist_items, state


def test_legacy_sort_contract_keeps_positional_callback_and_tuple(monkeypatch):
    service, _, _ = make_sort_service(monkeypatch, [
        ('a', 'video-a', 'A'),
        ('b', 'video-b', 'B'),
    ])
    progress = []

    result = service.sort_playlist_alphabetically(
        'playlist',
        lambda current, total, message: progress.append(
            (current, total, message)
        ),
    )
    success, message, items_sorted = result

    assert isinstance(result, tuple)
    assert success is True
    assert 'already sorted' in message
    assert items_sorted == 2
    assert progress


def test_legacy_sort_contract_reports_accepted_updates_on_partial_failure(
    monkeypatch,
):
    service, resource, _ = make_sort_service(monkeypatch, [
        ('d', 'video-d', 'D'),
        ('c', 'video-c', 'C'),
        ('b', 'video-b', 'B'),
        ('a', 'video-a', 'A'),
    ])
    resource.after_update = lambda mutable: setattr(
        mutable,
        'update_error',
        RuntimeError('network unavailable'),
    )

    success, message, items_sorted = service.sort_playlist_alphabetically(
        'playlist'
    )

    assert success is False
    assert 'stopped after 1 accepted update' in message
    assert items_sorted == 1


def test_already_sorted_playlist_uses_one_scan_and_zero_updates(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('a', 'video-a', 'A'),
        ('b', 'video-b', 'B'),
    ])

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.ALREADY_SORTED
    assert result.verified
    assert len(resource.list_calls) == 1
    assert resource.update_calls == []
    assert state.markers == {}


def test_sort_uses_minimum_moves_and_verifies_fresh_remote_order(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('c', 'video-c', 'C'),
        ('a', 'video-a', 'A'),
        ('b', 'video-b', 'B'),
    ])
    analyses = []

    result = service.sort_playlist_with_verification(
        'playlist',
        playlist_title='Playlist',
        confirm_callback=lambda analysis: analyses.append(analysis) or True,
    )

    assert result.status == PlaylistSortStatus.COMPLETED
    assert result.applied_updates == 1
    assert result.verified
    assert [entry[0] for entry in resource.entries] == ['a', 'b', 'c']
    assert len(resource.update_calls) == 1
    assert len(resource.list_calls) == 2
    assert analyses[0].planned_updates == 1
    assert state.markers == {}


def test_each_sort_invocation_rescans_current_playlist(monkeypatch):
    service, resource, _ = make_sort_service(monkeypatch, [
        ('a', 'video-a', 'A'),
        ('b', 'video-b', 'B'),
    ])
    first = service.sort_playlist_with_verification('playlist')
    resource.entries.insert(0, ('c', 'video-c', 'C'))

    second = service.sort_playlist_with_verification('playlist')

    assert first.status == PlaylistSortStatus.ALREADY_SORTED
    assert second.status == PlaylistSortStatus.COMPLETED
    assert [entry[0] for entry in resource.entries] == ['a', 'b', 'c']
    assert len(resource.list_calls) == 3


def test_first_generic_update_failure_stops_remaining_plan(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('d', 'video-d', 'D'),
        ('c', 'video-c', 'C'),
        ('b', 'video-b', 'B'),
        ('a', 'video-a', 'A'),
    ])
    resource.update_error = RuntimeError('network unavailable')

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.FAILED
    assert len(resource.update_calls) == 1
    assert state.markers['playlist']['reason'] == 'api_error'


def test_unconfirmed_update_response_stops_without_assuming_move(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('b', 'video-b', 'B'),
        ('a', 'video-a', 'A'),
    ])
    resource.response_override = {'id': 'wrong', 'snippet': {'position': 0}}

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.UNVERIFIED
    assert result.applied_updates == 0
    assert state.markers['playlist']['reason'] == 'update_unverified'


def test_daily_quota_pauses_uploads_but_rate_limit_does_not(monkeypatch):
    class FakeHttpError(Exception):
        def __init__(self, reason, status=403):
            self.content = (
                '{"error":{"errors":[{"reason":"' + reason + '"}]}}'
            ).encode()
            self.resp = type('Response', (), {'status': status})()

    monkeypatch.setattr('services.playlist_service.HttpError', FakeHttpError)

    quota_calls = []
    daily_service, daily_resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        quota_calls,
    )
    daily_resource.update_error = FakeHttpError('quotaExceeded')
    daily_result = daily_service.sort_playlist_with_verification('playlist')

    rate_service, rate_resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        quota_calls,
    )
    rate_resource.update_error = FakeHttpError('rateLimitExceeded')
    rate_result = rate_service.sort_playlist_with_verification('playlist')

    assert daily_result.status == PlaylistSortStatus.LIMITED
    assert rate_result.status == PlaylistSortStatus.LIMITED
    assert quota_calls == [True]


def test_safe_stop_after_accepted_move_skips_final_verification(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('d', 'video-d', 'D'),
        ('c', 'video-c', 'C'),
        ('b', 'video-b', 'B'),
        ('a', 'video-a', 'A'),
    ])

    result = service.sort_playlist_with_verification(
        'playlist',
        should_stop=lambda: len(resource.update_calls) >= 1,
    )

    assert result.status == PlaylistSortStatus.CANCELLED
    assert result.applied_updates == 1
    assert len(resource.list_calls) == 1
    assert state.markers['playlist']['reason'] == 'user_stop'


def test_initial_marker_failure_blocks_all_remote_updates(monkeypatch):
    state = FailingSortState({1})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
    )

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.FAILED
    assert result.applied_updates == 0
    assert 'no updates were sent' in result.message
    assert resource.update_calls == []


def test_marker_failure_preserves_generic_api_failure(monkeypatch):
    messages = []
    state = FailingSortState({2})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
        logger=messages.append,
    )
    resource.update_error = RuntimeError('network unavailable')

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.FAILED
    assert result.applied_updates == 0
    assert 'network unavailable' in result.message
    assert any(
        'playlist=playlist' in message
        and 'reason=api_error' in message
        and 'accepted=0/1' in message
        and 'marker write 2 failed' in message
        for message in messages
    )


def test_marker_failure_preserves_daily_quota_result(monkeypatch):
    class FakeHttpError(Exception):
        def __init__(self):
            self.content = b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'
            self.resp = type('Response', (), {'status': 403})()

    monkeypatch.setattr('services.playlist_service.HttpError', FakeHttpError)
    quota_calls = []
    state = FailingSortState({2})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        quota_calls=quota_calls,
        state=state,
    )
    resource.update_error = FakeHttpError()

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.LIMITED
    assert result.applied_updates == 0
    assert 'quotaExceeded' in result.message
    assert quota_calls == [True]


def test_marker_failure_preserves_unconfirmed_update_result(monkeypatch):
    state = FailingSortState({2})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
    )
    resource.response_override = {'id': 'wrong', 'snippet': {'position': 0}}

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.UNVERIFIED
    assert result.applied_updates == 0
    assert result.message == 'YouTube did not positively confirm the requested position.'


def test_failed_checkpoint_does_not_abort_verified_sort(monkeypatch):
    messages = []
    state = FailingSortState({2})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [
            ('c', 'video-c', 'C'),
            ('a', 'video-a', 'A'),
            ('b', 'video-b', 'B'),
        ],
        state=state,
        logger=messages.append,
    )

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.COMPLETED
    assert result.applied_updates == 1
    assert result.verified
    assert len(resource.update_calls) == 1
    assert any('reason=sorting' in message for message in messages)


def test_marker_failures_preserve_cancellation_after_accepted_move(monkeypatch):
    state = FailingSortState({2, 3})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [
            ('d', 'video-d', 'D'),
            ('c', 'video-c', 'C'),
            ('b', 'video-b', 'B'),
            ('a', 'video-a', 'A'),
        ],
        state=state,
    )

    result = service.sort_playlist_with_verification(
        'playlist',
        should_stop=lambda: len(resource.update_calls) >= 1,
    )

    assert result.status == PlaylistSortStatus.CANCELLED
    assert result.applied_updates == 1
    assert len(resource.list_calls) == 1


def test_marker_failure_preserves_cancellation_before_first_move(monkeypatch):
    stop_values = iter([False, True])
    state = FailingSortState({2})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
    )

    result = service.sort_playlist_with_verification(
        'playlist',
        should_stop=lambda: next(stop_values),
    )

    assert result.status == PlaylistSortStatus.CANCELLED
    assert result.applied_updates == 0
    assert resource.update_calls == []


def test_marker_failure_preserves_cancellation_during_pacing(monkeypatch):
    stop_values = iter([False, False, False, True])
    state = FailingSortState({3})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [
            ('d', 'video-d', 'D'),
            ('c', 'video-c', 'C'),
            ('b', 'video-b', 'B'),
            ('a', 'video-a', 'A'),
        ],
        state=state,
    )

    result = service.sort_playlist_with_verification(
        'playlist',
        should_stop=lambda: next(stop_values),
    )

    assert result.status == PlaylistSortStatus.CANCELLED
    assert result.applied_updates == 1
    assert len(resource.update_calls) == 1


def test_marker_failure_preserves_final_verification_failure(monkeypatch):
    state = FailingSortState({3})
    service, _, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
    )
    fetch_snapshot = service._fetch_playlist_snapshot
    fetch_calls = []

    def fail_second_snapshot(*args, **kwargs):
        fetch_calls.append(True)
        if len(fetch_calls) == 2:
            raise RuntimeError('verification unavailable')
        return fetch_snapshot(*args, **kwargs)

    monkeypatch.setattr(service, '_fetch_playlist_snapshot', fail_second_snapshot)

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.UNVERIFIED
    assert result.applied_updates == 1
    assert 'verification unavailable' in result.message


def test_marker_failure_preserves_concurrent_remote_change(monkeypatch):
    state = FailingSortState({3})
    service, resource, _ = make_sort_service(
        monkeypatch,
        [('b', 'video-b', 'B'), ('a', 'video-a', 'A')],
        state=state,
    )
    resource.after_update = lambda mutable: mutable.entries.insert(
        0, ('z', 'video-z', 'Z')
    )

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.REMOTE_CHANGED
    assert result.applied_updates == 1
    assert not result.verified


def test_final_verification_reports_concurrent_remote_change(monkeypatch):
    service, resource, state = make_sort_service(monkeypatch, [
        ('b', 'video-b', 'B'),
        ('a', 'video-a', 'A'),
    ])
    resource.after_update = lambda mutable: mutable.entries.insert(
        0, ('z', 'video-z', 'Z')
    )

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.REMOTE_CHANGED
    assert not result.verified
    assert len(resource.update_calls) == 1
    assert state.markers['playlist']['reason'] == 'remote_changed'


def test_snapshot_paginates_with_reduced_fields_and_no_count_preflight(monkeypatch):
    entries = [
        (f'item-{index:02}', f'video-{index:02}', f'{index:02}')
        for index in range(51)
    ]
    service, resource, _ = make_sort_service(monkeypatch, entries)

    result = service.sort_playlist_with_verification('playlist')

    assert result.status == PlaylistSortStatus.ALREADY_SORTED
    assert len(resource.list_calls) == 2
    assert all(call['maxResults'] == 50 for call in resource.list_calls)
    assert all('fields' in call for call in resource.list_calls)


def test_playlist_membership_waits_for_same_playlist_sort_lock(monkeypatch):
    service, _, _ = make_sort_service(monkeypatch, [])
    monkeypatch.setattr(
        service,
        '_find_playlist_item_unlocked',
        lambda video_id, playlist_id: 'existing-item',
    )
    lock_held = threading.Event()
    release_lock = threading.Event()
    membership_finished = threading.Event()

    def hold_sort_lock():
        with service.playlist_mutation('playlist'):
            lock_held.set()
            release_lock.wait(2)

    holder = threading.Thread(target=hold_sort_lock)
    holder.start()
    assert lock_held.wait(1)

    member = threading.Thread(target=lambda: (
        service.ensure_playlist_membership('video', 'playlist'),
        membership_finished.set(),
    ))
    member.start()
    assert not membership_finished.wait(0.05)

    release_lock.set()
    holder.join(1)
    member.join(1)
    assert membership_finished.is_set()
