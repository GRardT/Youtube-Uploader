from types import SimpleNamespace

import pytest

import auth_manager
from auth.oauth_flow import OAuthFlowError
from auth.token_store import CorruptTokenError, TokenStoreError
from auth.youtube_client_factory import YoutubeClientFactoryError
from auth_manager import AuthenticationError, AuthManager


class FakePlaylistRepository:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.titles_by_id = {}

    def fetch_playlists(self, youtube_client):
        self.calls.append(youtube_client)
        if self.result is not None:
            self.titles_by_id = {
                playlist_id: title
                for title, playlist_id in self.result.items()
                if playlist_id
            }
        return self.result


class FakeTokenStore:
    def __init__(self, credentials=None, load_error=None, save_error=None):
        self.credentials = credentials
        self.load_error = load_error
        self.save_error = save_error
        self.load_calls = 0
        self.saved = []

    def load_credentials(self):
        self.load_calls += 1
        if self.load_error:
            raise self.load_error
        return self.credentials

    def save_credentials(self, credentials):
        if self.save_error:
            raise self.save_error
        self.saved.append(credentials)


class FakeCredentials:
    def __init__(
        self,
        *,
        valid=True,
        expired=False,
        refresh_token=None,
        refresh_error=None,
    ):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.refresh_error = refresh_error
        self.refresh_requests = []

    def refresh(self, request):
        self.refresh_requests.append(request)
        if self.refresh_error:
            raise self.refresh_error
        self.expired = False
        self.valid = True


def _configure_initialization(
    monkeypatch,
    credentials,
    *,
    oauth_credentials=None,
    connection_ready=True,
    playlists=None,
):
    manager = AuthManager()
    manager.token_store = FakeTokenStore(credentials)
    manager.wait_for_internet = lambda: True
    manager._test_client_connection = lambda _client=None: connection_ready
    manager.playlist_repository = FakePlaylistRepository(
        playlists or {"No Playlist": None, "Uploads": "playlist-1"}
    )

    oauth_calls = []
    oauth_result = oauth_credentials or FakeCredentials()

    def fake_oauth_flow(**kwargs):
        oauth_calls.append(kwargs)
        return oauth_result

    built_clients = []

    def fake_build(credentials_to_build):
        client = SimpleNamespace(credentials=credentials_to_build)
        built_clients.append(client)
        return client

    monkeypatch.setattr(auth_manager, "run_oauth_flow", fake_oauth_flow)
    monkeypatch.setattr(auth_manager, "build_youtube_client", fake_build)
    return manager, oauth_calls, built_clients, oauth_result


def test_initialize_fails_before_loading_credentials_without_internet():
    manager = AuthManager()
    manager.token_store = FakeTokenStore(FakeCredentials())
    manager.wait_for_internet = lambda: False

    with pytest.raises(AuthenticationError, match="No internet"):
        manager.initialize_youtube_client()

    assert manager.token_store.load_calls == 0


def test_initialize_uses_valid_credentials_without_oauth(monkeypatch):
    credentials = FakeCredentials(valid=True)
    manager, oauth_calls, built_clients, _ = _configure_initialization(
        monkeypatch,
        credentials,
    )

    manager.initialize_youtube_client()

    assert oauth_calls == []
    assert manager.token_store.saved == [credentials]
    assert built_clients[0].credentials is credentials
    assert manager.youtube is built_clients[0]
    assert manager.playlists["Uploads"] == "playlist-1"


def test_initialize_refreshes_expired_credentials(monkeypatch):
    request = object()
    credentials = FakeCredentials(
        valid=False,
        expired=True,
        refresh_token="available",
    )
    manager, oauth_calls, built_clients, _ = _configure_initialization(
        monkeypatch,
        credentials,
    )
    monkeypatch.setattr(auth_manager, "Request", lambda: request)

    manager.initialize_youtube_client()

    assert credentials.refresh_requests == [request]
    assert oauth_calls == []
    assert manager.token_store.saved == [credentials]
    assert built_clients[0].credentials is credentials


def test_initialize_falls_back_to_oauth_after_refresh_failure(monkeypatch):
    refresh_error = RuntimeError("refresh rejected")
    expired = FakeCredentials(
        valid=False,
        expired=True,
        refresh_token="available",
        refresh_error=refresh_error,
    )
    replacement = FakeCredentials()
    manager, oauth_calls, built_clients, _ = _configure_initialization(
        monkeypatch,
        expired,
        oauth_credentials=replacement,
    )

    manager.initialize_youtube_client()

    assert len(oauth_calls) == 1
    assert manager.token_store.saved == [replacement]
    assert built_clients[0].credentials is replacement


@pytest.mark.parametrize(
    "stored_credentials",
    [None, FakeCredentials(valid=False)],
    ids=["missing", "invalid"],
)
def test_initialize_uses_oauth_for_missing_or_invalid_credentials(
    monkeypatch,
    stored_credentials,
):
    replacement = FakeCredentials()
    manager, oauth_calls, _, _ = _configure_initialization(
        monkeypatch,
        stored_credentials,
        oauth_credentials=replacement,
    )

    manager.initialize_youtube_client()

    assert len(oauth_calls) == 1
    assert manager.token_store.saved == [replacement]


def test_initialize_uses_oauth_after_corrupt_token(monkeypatch):
    replacement = FakeCredentials()
    manager, oauth_calls, _, _ = _configure_initialization(
        monkeypatch,
        None,
        oauth_credentials=replacement,
    )
    manager.token_store.load_error = CorruptTokenError("corrupt token")

    manager.initialize_youtube_client()

    assert len(oauth_calls) == 1
    assert manager.token_store.saved == [replacement]


def test_initialize_does_not_replace_token_after_access_failure(monkeypatch):
    manager, oauth_calls, built_clients, _ = _configure_initialization(
        monkeypatch,
        None,
    )
    read_error = TokenStoreError("failed to read token")
    manager.token_store.load_error = read_error

    with pytest.raises(AuthenticationError) as caught:
        manager.initialize_youtube_client()

    assert caught.value.__cause__ is read_error
    assert oauth_calls == []
    assert manager.token_store.saved == []
    assert built_clients == []


def test_force_reauth_skips_existing_token(monkeypatch):
    stored = FakeCredentials()
    replacement = FakeCredentials()
    manager, oauth_calls, built_clients, _ = _configure_initialization(
        monkeypatch,
        stored,
        oauth_credentials=replacement,
    )

    manager.initialize_youtube_client(force_reauth=True)

    assert manager.token_store.load_calls == 0
    assert len(oauth_calls) == 1
    assert built_clients[0].credentials is replacement


def test_initialize_preserves_client_build_failure_cause(monkeypatch):
    manager, _, _, _ = _configure_initialization(
        monkeypatch,
        FakeCredentials(),
    )
    factory_error = YoutubeClientFactoryError("factory failed")
    monkeypatch.setattr(
        auth_manager,
        "build_youtube_client",
        lambda _credentials: (_ for _ in ()).throw(factory_error),
    )

    with pytest.raises(AuthenticationError) as caught:
        manager.initialize_youtube_client()

    assert caught.value.__cause__ is factory_error


def test_initialize_stops_before_client_build_when_token_save_fails(monkeypatch):
    manager, _, built_clients, _ = _configure_initialization(
        monkeypatch,
        FakeCredentials(),
    )
    save_error = TokenStoreError("disk unavailable")
    manager.token_store.save_error = save_error

    with pytest.raises(AuthenticationError) as caught:
        manager.initialize_youtube_client()

    assert caught.value.__cause__ is save_error
    assert built_clients == []


def test_initialize_rejects_failed_connection_test(monkeypatch):
    manager, _, _, _ = _configure_initialization(
        monkeypatch,
        FakeCredentials(),
        connection_ready=False,
    )
    existing_client = object()
    manager.youtube = existing_client

    with pytest.raises(AuthenticationError, match="establish connection"):
        manager.initialize_youtube_client()

    assert manager.youtube is existing_client


def test_initialize_does_not_log_success_for_rejected_client(monkeypatch):
    manager, _, _, _ = _configure_initialization(
        monkeypatch,
        FakeCredentials(),
        connection_ready=False,
    )
    messages = []
    manager.logger = messages.append

    with pytest.raises(AuthenticationError):
        manager.initialize_youtube_client()

    assert auth_manager.config.SUCCESS_AUTH not in messages


def test_initialize_keeps_client_when_playlist_fetch_fails(monkeypatch):
    manager, _, built_clients, _ = _configure_initialization(
        monkeypatch,
        FakeCredentials(),
    )
    existing_playlists = {"No Playlist": None, "Existing": "playlist-old"}
    manager.playlists = existing_playlists.copy()
    manager.playlist_repository = FakePlaylistRepository(None)

    manager.initialize_youtube_client()

    assert manager.youtube is built_clients[0]
    assert manager.playlists == existing_playlists


def test_oauth_wrapper_preserves_failure_cause(monkeypatch):
    manager = AuthManager()
    oauth_error = OAuthFlowError("authorization failed")
    monkeypatch.setattr(
        auth_manager,
        "run_oauth_flow",
        lambda **_kwargs: (_ for _ in ()).throw(oauth_error),
    )

    with pytest.raises(AuthenticationError) as caught:
        manager._run_oauth_flow()

    assert caught.value.__cause__ is oauth_error


def test_token_wrappers_preserve_store_failure_causes():
    load_error = TokenStoreError("load failed")
    save_error = TokenStoreError("save failed")
    manager = AuthManager()
    manager.token_store = FakeTokenStore(
        load_error=load_error,
        save_error=save_error,
    )

    with pytest.raises(AuthenticationError) as load_caught:
        manager._load_credentials()
    with pytest.raises(AuthenticationError) as save_caught:
        manager._save_credentials(FakeCredentials())

    assert load_caught.value.__cause__ is load_error
    assert save_caught.value.__cause__ is save_error


def test_refresh_credentials_preserves_library_failure_cause(monkeypatch):
    refresh_error = RuntimeError("refresh failed")
    credentials = FakeCredentials(refresh_error=refresh_error)
    manager = AuthManager()
    monkeypatch.setattr(auth_manager, "Request", lambda: object())

    with pytest.raises(AuthenticationError) as caught:
        manager._refresh_credentials(credentials)

    assert caught.value.__cause__ is refresh_error


def test_refresh_client_rebuilds_tests_and_fetches(monkeypatch):
    credentials = FakeCredentials()
    manager = AuthManager()
    manager.token_store = FakeTokenStore(credentials)
    manager.playlist_repository = FakePlaylistRepository(
        {"No Playlist": None, "Current": "playlist-2"}
    )
    rebuilt = SimpleNamespace(credentials=credentials)
    monkeypatch.setattr(
        auth_manager,
        "rebuild_youtube_client",
        lambda supplied: rebuilt if supplied is credentials else None,
    )
    manager._test_client_connection = lambda _client=None: True

    assert manager.refresh_youtube_client() is True
    assert manager.youtube is rebuilt
    assert manager.playlists["Current"] == "playlist-2"


def test_refresh_client_returns_false_without_credentials():
    manager = AuthManager()
    manager.token_store = FakeTokenStore(None)

    assert manager.refresh_youtube_client() is False


def test_refresh_client_refreshes_expired_credentials_without_oauth(monkeypatch):
    request = object()
    credentials = FakeCredentials(
        valid=False,
        expired=True,
        refresh_token="available",
    )
    manager = AuthManager()
    manager.token_store = FakeTokenStore(credentials)
    existing_client = object()
    candidate_client = object()
    manager.youtube = existing_client
    manager.playlist_repository = FakePlaylistRepository({"No Playlist": None})
    oauth_calls = []
    monkeypatch.setattr(auth_manager, "Request", lambda: request)
    monkeypatch.setattr(
        auth_manager,
        "run_oauth_flow",
        lambda **kwargs: oauth_calls.append(kwargs),
    )
    monkeypatch.setattr(
        auth_manager,
        "rebuild_youtube_client",
        lambda supplied: candidate_client if supplied is credentials else None,
    )
    manager._test_client_connection = lambda client=None: client is candidate_client

    assert manager.refresh_youtube_client() is True
    assert credentials.refresh_requests == [request]
    assert manager.token_store.saved == [credentials]
    assert oauth_calls == []
    assert manager.youtube is candidate_client


@pytest.mark.parametrize(
    ("credentials", "load_error"),
    [
        (FakeCredentials(valid=False), None),
        (None, CorruptTokenError("corrupt token")),
    ],
    ids=["invalid", "corrupt"],
)
def test_refresh_client_rejects_unusable_credentials_without_oauth(
    monkeypatch,
    credentials,
    load_error,
):
    manager = AuthManager()
    manager.token_store = FakeTokenStore(credentials, load_error=load_error)
    existing_client = object()
    manager.youtube = existing_client
    oauth_calls = []
    rebuild_calls = []
    monkeypatch.setattr(
        auth_manager,
        "run_oauth_flow",
        lambda **kwargs: oauth_calls.append(kwargs),
    )
    monkeypatch.setattr(
        auth_manager,
        "rebuild_youtube_client",
        lambda supplied: rebuild_calls.append(supplied),
    )

    assert manager.refresh_youtube_client() is False
    assert oauth_calls == []
    assert rebuild_calls == []
    assert manager.token_store.saved == []
    assert manager.youtube is existing_client


def test_refresh_failure_for_expired_credentials_retains_existing_client(
    monkeypatch,
):
    refresh_error = RuntimeError("refresh rejected")
    credentials = FakeCredentials(
        valid=False,
        expired=True,
        refresh_token="available",
        refresh_error=refresh_error,
    )
    manager = AuthManager()
    manager.token_store = FakeTokenStore(credentials)
    existing_client = object()
    manager.youtube = existing_client
    rebuild_calls = []
    monkeypatch.setattr(
        auth_manager,
        "rebuild_youtube_client",
        lambda supplied: rebuild_calls.append(supplied),
    )

    assert manager.refresh_youtube_client() is False
    assert rebuild_calls == []
    assert manager.token_store.saved == []
    assert manager.youtube is existing_client


def test_refresh_connection_failure_retains_existing_client(monkeypatch):
    manager = AuthManager()
    manager.token_store = FakeTokenStore(FakeCredentials())
    existing_client = object()
    candidate_client = object()
    manager.youtube = existing_client
    monkeypatch.setattr(
        auth_manager,
        "rebuild_youtube_client",
        lambda _credentials: candidate_client,
    )
    tested = []
    manager._test_client_connection = lambda client=None: (
        tested.append(client) or False
    )

    assert manager.refresh_youtube_client() is False
    assert tested == [candidate_client]
    assert manager.youtube is existing_client


@pytest.mark.parametrize("failure", ["build", "connection"])
def test_refresh_client_returns_false_for_rebuild_or_connection_failure(
    monkeypatch,
    failure,
):
    manager = AuthManager()
    manager.token_store = FakeTokenStore(FakeCredentials())
    if failure == "build":
        monkeypatch.setattr(
            auth_manager,
            "rebuild_youtube_client",
            lambda _credentials: (_ for _ in ()).throw(
                YoutubeClientFactoryError("rebuild failed")
            ),
        )
        manager._test_client_connection = lambda _client=None: True
    else:
        monkeypatch.setattr(
            auth_manager,
            "rebuild_youtube_client",
            lambda _credentials: object(),
        )
        manager._test_client_connection = lambda _client=None: False

    assert manager.refresh_youtube_client() is False


def test_wait_for_internet_preserves_explicit_zero_values(monkeypatch):
    manager = AuthManager()
    calls = []

    def fake_wait(**kwargs):
        calls.append(kwargs)
        return False

    monkeypatch.setattr(auth_manager, "wait_for_internet_network", fake_wait)

    assert manager.wait_for_internet(max_wait=0, interval=0) is False
    assert calls[0]["max_wait"] == 0
    assert calls[0]["interval"] == 0


def test_fetch_playlists_updates_cache_and_returns_true():
    youtube_client = object()
    playlists = {"No Playlist": None, "Game Clips": "playlist-1"}
    manager = AuthManager()
    manager.youtube = youtube_client
    manager.playlist_repository = FakePlaylistRepository(playlists)

    refreshed = manager.fetch_playlists()

    assert refreshed is True
    assert manager.playlists == playlists
    assert manager.playlist_repository.calls == [youtube_client]


def test_fetch_playlists_returns_false_when_repository_fails():
    youtube_client = object()
    original_playlists = {"No Playlist": None, "Existing": "playlist-old"}
    manager = AuthManager()
    manager.youtube = youtube_client
    manager.playlists = original_playlists.copy()
    manager.playlist_repository = FakePlaylistRepository(None)

    refreshed = manager.fetch_playlists()

    assert refreshed is False
    assert manager.playlists == original_playlists
    assert manager.playlist_repository.calls == [youtube_client]


def test_fetch_playlists_returns_false_without_client():
    manager = AuthManager()
    manager.playlist_repository = FakePlaylistRepository({"No Playlist": None})

    refreshed = manager.fetch_playlists()

    assert refreshed is False
    assert manager.playlist_repository.calls == []


def test_add_playlist_updates_local_cache():
    manager = AuthManager()

    manager.add_playlist("Game Clips", "playlist-1")

    assert manager.get_playlist_id("Game Clips") == "playlist-1"
