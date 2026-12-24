from types import SimpleNamespace

import pytest
import requests

import auth.oauth_flow as oauth_flow
import auth.youtube_client_factory as client_factory
import network.connectivity as connectivity
from auth.oauth_flow import OAuthFlowError
from auth.playlist_repository import PlaylistRepository
from auth_manager import AuthManager
from auth.youtube_client_factory import YoutubeClientFactoryError


class FakePlaylistList:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        response = next(self.responses)
        return SimpleNamespace(execute=lambda: response)


def test_oauth_flow_builds_and_runs_local_server(monkeypatch):
    credentials = object()
    flow = SimpleNamespace(run_local_server=lambda **kwargs: (kwargs, credentials))
    factory_calls = []

    def build_flow(client_secrets_file, scopes):
        factory_calls.append((client_secrets_file, scopes))
        return flow

    monkeypatch.setattr(
        oauth_flow.InstalledAppFlow,
        "from_client_secrets_file",
        build_flow,
    )

    result = oauth_flow.run_oauth_flow("client.json", ["scope"])

    assert factory_calls == [("client.json", ["scope"])]
    assert result == ({"port": 0}, credentials)


def test_oauth_flow_preserves_library_failure_cause(monkeypatch):
    library_error = RuntimeError("browser unavailable")
    monkeypatch.setattr(
        oauth_flow.InstalledAppFlow,
        "from_client_secrets_file",
        lambda *_args: (_ for _ in ()).throw(library_error),
    )

    with pytest.raises(OAuthFlowError) as caught:
        oauth_flow.run_oauth_flow("client.json", ["scope"])

    assert caught.value.__cause__ is library_error


@pytest.mark.parametrize(
    ("function_name", "expected_service"),
    [("build_youtube_client", "youtube"), ("rebuild_youtube_client", "youtube")],
)
def test_client_factories_forward_credentials(
    monkeypatch,
    function_name,
    expected_service,
):
    credentials = object()
    calls = []
    client = object()

    def fake_build(service, version, *, credentials):
        calls.append((service, version, credentials))
        return client

    monkeypatch.setattr(client_factory, "build", fake_build)

    assert getattr(client_factory, function_name)(credentials) is client
    assert calls == [
        (
            client_factory.config.YOUTUBE_API_SERVICE_NAME,
            client_factory.config.YOUTUBE_API_VERSION,
            credentials,
        )
    ]
    assert calls[0][0] == expected_service


@pytest.mark.parametrize(
    "function_name",
    ["build_youtube_client", "rebuild_youtube_client"],
)
def test_client_factories_preserve_build_failure_cause(
    monkeypatch,
    function_name,
):
    build_error = RuntimeError("discovery failed")
    monkeypatch.setattr(
        client_factory,
        "build",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(build_error),
    )

    with pytest.raises(YoutubeClientFactoryError) as caught:
        getattr(client_factory, function_name)(object())

    assert caught.value.__cause__ is build_error


def test_playlist_repository_fetches_all_pages():
    playlist_list = FakePlaylistList(
        [
            {
                "items": [{"id": "one", "snippet": {"title": "First"}}],
                "nextPageToken": "next",
            },
            {"items": [{"id": "two", "snippet": {"title": "Second"}}]},
        ]
    )
    client = SimpleNamespace(playlists=lambda: playlist_list)

    result = PlaylistRepository().fetch_playlists(client)

    assert result == {
        "No Playlist": None,
        "First": "one",
        "Second": "two",
    }
    assert [call["pageToken"] for call in playlist_list.calls] == [None, "next"]


def test_playlist_repository_disambiguates_duplicate_titles_by_id():
    playlist_list = FakePlaylistList([
        {
            "items": [
                {"id": "one", "snippet": {"title": "Clips"}},
                {"id": "two", "snippet": {"title": "Clips"}},
            ]
        },
    ])
    client = SimpleNamespace(playlists=lambda: playlist_list)
    repository = PlaylistRepository()

    result = repository.fetch_playlists(client)

    assert result == {
        "No Playlist": None,
        "Clips [ID: one]": "one",
        "Clips [ID: two]": "two",
    }
    assert repository.titles_by_id == {"one": "Clips", "two": "Clips"}


def test_playlist_repository_avoids_display_label_collisions():
    playlists, titles_by_id = PlaylistRepository.map_playlist_entries([
        ("Clips", "one"),
        ("Clips", "two"),
        ("Clips [ID: one]", "three"),
    ])

    assert len(playlists) == 4
    assert set(playlists.values()) == {None, "one", "two", "three"}
    assert titles_by_id == {
        "one": "Clips",
        "two": "Clips",
        "three": "Clips [ID: one]",
    }


def test_auth_manager_resolves_qualified_labels_and_rejects_ambiguous_legacy_title():
    auth = AuthManager.__new__(AuthManager)
    auth.playlists = {
        "No Playlist": None,
        "Clips [ID: one]": "one",
        "Clips [ID: two]": "two",
    }
    auth.playlist_titles_by_id = {"one": "Clips", "two": "Clips"}

    assert auth.get_playlist_id("Clips [ID: one]") == "one"
    assert auth.get_playlist_id("Clips [ID: two]") == "two"
    assert auth.get_playlist_id("Clips") is None
    assert auth.get_playlist_name_for_label("Clips [ID: two]") == "Clips"
    assert auth.get_playlist_label_for_id("one") == "Clips [ID: one]"


def test_playlist_repository_returns_none_without_replacing_partial_data():
    class FailingRequest:
        def execute(self):
            raise RuntimeError("playlist request failed")

    client = SimpleNamespace(
        playlists=lambda: SimpleNamespace(list=lambda **_kwargs: FailingRequest())
    )

    assert PlaylistRepository().fetch_playlists(client) is None


def test_connectivity_succeeds_when_any_endpoint_responds(monkeypatch):
    calls = []

    def fake_get(url, timeout):
        calls.append((url, timeout))
        if url == "first":
            raise requests.RequestException("unavailable")
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(connectivity.requests, "get", fake_get)

    assert connectivity.wait_for_internet(
        ["first", "second"],
        timeout=3,
        interval=1,
        max_wait=5,
    ) is True
    assert calls == [("first", 3), ("second", 3)]


def test_connectivity_stops_at_timeout(monkeypatch):
    now = [0]
    calls = []

    def fake_get(url, timeout):
        calls.append((url, timeout))
        raise requests.RequestException("unavailable")

    def fake_sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(connectivity.requests, "get", fake_get)
    monkeypatch.setattr(connectivity.time, "time", lambda: now[0])
    monkeypatch.setattr(connectivity.time, "sleep", fake_sleep)

    assert connectivity.wait_for_internet(
        ["only"],
        timeout=3,
        interval=1,
        max_wait=2,
    ) is False
    assert calls == [("only", 3), ("only", 3)]
