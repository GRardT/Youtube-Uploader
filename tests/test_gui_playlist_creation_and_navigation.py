from types import SimpleNamespace

import ui.upload_settings_panel as settings_panel_module
from gui import YouTubeUploaderGUI


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeCombo:
    def __init__(self, values):
        self.values = list(values)
        self.current_calls = []

    def cget(self, key):
        if key != 'values':
            raise KeyError(key)
        return self.values

    def current(self, index):
        self.current_calls.append(index)


class FakeButton:
    def __init__(self):
        self.states = []

    def config(self, state=None):
        self.states.append(state)


class SynchronousThread:
    def __init__(self, target=None, daemon=None):
        self.target = target
        self.daemon = daemon

    def start(self):
        self.target()


class FakeStateManager:
    def __init__(self):
        self.set_calls = []
        self.preferences = {}

    def get_preference(self, key, default=None):
        return self.preferences.get(key, default)

    def set_preference(self, key, value):
        self.preferences[key] = value
        self.set_calls.append((key, value))


class FakeAuthManager:
    def __init__(self, playlists=None, fetch_results=None):
        self.playlists = dict(playlists or {"No Playlist": None})
        self.fetch_results = list(fetch_results or [])
        self.fetch_calls = 0
        self.youtube = object()
        self.refresh_calls = 0

    def get_playlist_titles(self):
        return list(self.playlists.keys())

    def get_playlist_id(self, title):
        return self.playlists.get(title)

    def get_playlist_name_for_label(self, label):
        return label

    def get_playlist_label_for_id(self, playlist_id):
        if not playlist_id:
            return "No Playlist"
        for label, candidate_id in self.playlists.items():
            if candidate_id == playlist_id:
                return label
        return None

    def fetch_playlists(self):
        self.fetch_calls += 1
        if self.fetch_results:
            result = self.fetch_results.pop(0)
            if isinstance(result, Exception):
                raise result
            if isinstance(result, tuple):
                success, playlists = result
                if playlists is not None:
                    self.playlists = dict(playlists)
                return success
            return result
        return True

    def refresh_youtube_client(self):
        self.refresh_calls += 1
        return True


class FakeUploadManager:
    def __init__(self, create_results=None, needs_refresh=False):
        self.create_results = list(create_results or [])
        self.needs_refresh = needs_refresh
        self.create_calls = []
        self.playlist_calls = []
        self.youtube_updates = []

    def create_playlist(self, title, privacy_status):
        self.create_calls.append((title, privacy_status))
        if not self.create_results:
            raise AssertionError("No configured create result left")
        return self.create_results.pop(0)

    def is_transient_network_error(self, error):
        return "connection reset" in str(error).lower()

    def needs_client_refresh(self):
        return self.needs_refresh

    def set_youtube_client(self, youtube_client):
        self.youtube_updates.append(youtube_client)
        self.needs_refresh = False

    def set_playlist(self, playlist_id):
        self.playlist_calls.append(playlist_id)


def build_gui_stub(playlists=None, create_results=None, fetch_results=None, needs_refresh=False):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.queue_runtime = type(
        "QueueRuntime",
        (),
        {"is_running": lambda self: False},
    )()
    gui.playlist_var = FakeVar("No Playlist")
    gui.folder_path_var = FakeVar("C:\\Videos\\Game")
    gui.playlist_combo = FakeCombo(["No Playlist", "Alpha", "Apex", "Beta"])
    gui.state_manager = FakeStateManager()
    gui.auth_manager = FakeAuthManager(playlists=playlists, fetch_results=fetch_results)
    gui.upload_manager = FakeUploadManager(
        create_results=create_results,
        needs_refresh=needs_refresh,
    )
    gui.logs = []
    gui.log = gui.logs.append
    return gui


def test_playlist_keypress_cycles_visible_selection_without_committing():
    gui = build_gui_stub(playlists={"No Playlist": None, "Alpha": "pl-a", "Apex": "pl-x"})
    gui.playlist_var.set("No Playlist")

    result = gui._on_playlist_keypress(SimpleNamespace(char="a"))

    assert result == "break"
    assert gui.playlist_var.get() == "Alpha"
    assert gui.playlist_combo.current_calls == [1]
    assert gui.upload_manager.playlist_calls == []
    assert gui.state_manager.set_calls == []


def test_playlist_confirm_commits_visible_selection():
    gui = build_gui_stub(playlists={"No Playlist": None, "Alpha": "pl-a"})
    gui.playlist_var.set("Alpha")

    result = gui._on_playlist_confirmed()

    assert result is None
    assert gui.upload_manager.playlist_calls == ["pl-a"]
    assert ("playlist_title", "Alpha") in gui.state_manager.set_calls


def test_create_playlist_from_folder_passes_prompted_title_to_worker(monkeypatch):
    monkeypatch.setattr(settings_panel_module.threading, "Thread", SynchronousThread)
    gui = build_gui_stub(
        create_results=[(True, "Created playlist 'Game' (pl-game)", "pl-game")],
        fetch_results=[(True, {"No Playlist": None, "Game": "pl-game"})],
    )
    gui.privacy_var = FakeVar("unlisted")
    gui.status_var = FakeVar()
    gui.create_playlist_button = FakeButton()
    gui._prompt_for_new_playlist_title = lambda default_title: "Game"
    finished = []
    gui._finish_create_playlist = lambda *args: finished.append(args)
    gui._ui_call = lambda callback, *args: callback(*args)

    gui._on_create_playlist_from_folder()

    assert gui.upload_manager.create_calls == [("Game", "unlisted")]
    assert finished == [
        (True, "Game", "pl-game", True, "Created playlist 'Game' (pl-game)")
    ]


def test_create_playlist_reuses_existing_title_after_transient_error(monkeypatch):
    monkeypatch.setattr(settings_panel_module.time, "sleep", lambda seconds: None)
    gui = build_gui_stub(
        playlists={"No Playlist": None},
        create_results=[
            (False, "Unexpected error creating playlist 'Game': connection reset by peer", None),
        ],
        fetch_results=[
            (True, {"No Playlist": None, "Game": "pl-game"}),
        ],
    )

    success, title, playlist_id, refreshed, message = gui._create_playlist_with_recovery(
        "Game",
        "unlisted",
    )

    assert success is True
    assert title == "Game"
    assert playlist_id == "pl-game"
    assert refreshed is True
    assert "without creating a duplicate" in message
    assert gui.upload_manager.create_calls == [("Game", "unlisted")]


def test_create_playlist_retries_transient_error_after_successful_absence_check(monkeypatch):
    monkeypatch.setattr(settings_panel_module.time, "sleep", lambda seconds: None)
    gui = build_gui_stub(
        playlists={"No Playlist": None},
        create_results=[
            (False, "Unexpected error creating playlist 'Game': connection reset by peer", None),
            (True, "Created playlist 'Game' (pl-game)", "pl-game"),
        ],
        fetch_results=[
            (True, {"No Playlist": None}),
            (True, {"No Playlist": None, "Game": "pl-game"}),
        ],
    )

    success, title, playlist_id, refreshed, message = gui._create_playlist_with_recovery(
        "Game",
        "unlisted",
    )

    assert success is True
    assert title == "Game"
    assert playlist_id == "pl-game"
    assert refreshed is True
    assert "Created playlist" in message
    assert gui.upload_manager.create_calls == [
        ("Game", "unlisted"),
        ("Game", "unlisted"),
    ]


def test_create_playlist_does_not_retry_when_transient_error_cannot_be_verified(monkeypatch):
    monkeypatch.setattr(settings_panel_module.time, "sleep", lambda seconds: None)
    gui = build_gui_stub(
        create_results=[
            (False, "Unexpected error creating playlist 'Game': connection reset by peer", None),
        ],
        fetch_results=[False],
    )

    success, title, playlist_id, refreshed, message = gui._create_playlist_with_recovery(
        "Game",
        "unlisted",
    )

    assert success is False
    assert title == "Game"
    assert playlist_id is None
    assert refreshed is False
    assert "could not verify" in message
    assert gui.upload_manager.create_calls == [("Game", "unlisted")]


def test_create_playlist_does_not_retry_non_transient_failure(monkeypatch):
    monkeypatch.setattr(settings_panel_module.time, "sleep", lambda seconds: None)
    gui = build_gui_stub(
        create_results=[
            (False, "YouTube API error creating playlist 'Game': quotaExceeded", None),
            (True, "Created playlist 'Game' (pl-game)", "pl-game"),
        ],
        fetch_results=[(True, {"No Playlist": None, "Game": "pl-game"})],
    )

    success, title, playlist_id, refreshed, message = gui._create_playlist_with_recovery(
        "Game",
        "unlisted",
    )

    assert success is False
    assert title == "Game"
    assert playlist_id is None
    assert refreshed is False
    assert "quotaExceeded" in message
    assert gui.upload_manager.create_calls == [("Game", "unlisted")]


def test_create_playlist_refreshes_stale_client_before_create(monkeypatch):
    monkeypatch.setattr(settings_panel_module.time, "sleep", lambda seconds: None)
    gui = build_gui_stub(
        create_results=[(True, "Created playlist 'Game' (pl-game)", "pl-game")],
        fetch_results=[(True, {"No Playlist": None, "Game": "pl-game"})],
        needs_refresh=True,
    )

    success, _, playlist_id, _, _ = gui._create_playlist_with_recovery("Game", "unlisted")

    assert success is True
    assert playlist_id == "pl-game"
    assert gui.auth_manager.refresh_calls == 1
    assert gui.upload_manager.youtube_updates == [gui.auth_manager.youtube]
