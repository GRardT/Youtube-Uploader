from gui import YouTubeUploaderGUI
from utils.playlist_pairs import remember_playlist_for_folder


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeStateManager:
    def __init__(self, preferences=None):
        self.preferences = dict(preferences or {})
        self.set_calls = []

    def get_preference(self, key, default=None):
        return self.preferences.get(key, default)

    def set_preference(self, key, value):
        self.preferences[key] = value
        self.set_calls.append((key, value))


class FakeAuthManager:
    def __init__(self, playlists):
        self.playlists = playlists

    def get_playlist_id(self, title):
        return self.playlists.get(title)

    def get_playlist_titles(self):
        return list(self.playlists.keys())

    def get_playlist_label_for_id(self, playlist_id):
        return next(
            (title for title, candidate_id in self.playlists.items() if candidate_id == playlist_id),
            None,
        )


class BrokenAuthManager(FakeAuthManager):
    def get_playlist_titles(self):
        raise RuntimeError("playlist cache unavailable")


class FakeUploadManager:
    def __init__(self):
        self.playlist_calls = []

    def set_playlist(self, playlist_id):
        self.playlist_calls.append(playlist_id)


class FakeCombo:
    def __init__(self):
        self.values = []

    def configure(self, values):
        self.values = list(values)


class FakeButton:
    def __init__(self):
        self.state = None

    def config(self, state):
        self.state = state


class FakeDialogManager:
    def __init__(self):
        self.warning_calls = []
        self.error_calls = []

    def show_warning(self, title, message):
        self.warning_calls.append((title, message))

    def show_error(self, title, message):
        self.error_calls.append((title, message))


def build_gui_stub(folder_path, playlists, preferences):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.queue_runtime = type(
        "QueueRuntime",
        (),
        {"is_running": lambda self: False},
    )()
    gui.folder_path_var = FakeVar(folder_path)
    gui.playlist_var = FakeVar("Existing")
    gui.status_var = FakeVar("")
    gui.state_manager = FakeStateManager(preferences)
    gui.auth_manager = FakeAuthManager(playlists)
    gui.upload_manager = FakeUploadManager()
    gui.playlist_combo = FakeCombo()
    gui.refresh_playlists_button = FakeButton()
    gui.dialog_manager = FakeDialogManager()
    gui.logs = []
    gui.log = gui.logs.append
    return gui


def test_missing_remembered_playlist_does_not_reset_selection_or_preference():
    folder_path = "C:\\Videos\\Game"
    preferences = {
        "playlist_folder_pairs": remember_playlist_for_folder({}, folder_path, "Game Clips")
    }
    gui = build_gui_stub(folder_path, {"No Playlist": None}, preferences)

    applied = gui._apply_remembered_playlist_for_folder(folder_path)

    assert applied is False
    assert gui.playlist_var.get() == "Existing"
    assert gui.upload_manager.playlist_calls == []
    assert ("playlist_title", "No Playlist") not in gui.state_manager.set_calls
    assert any("no longer available" in message for message in gui.logs)


def test_refresh_reapplies_remembered_playlist_before_resetting_to_no_playlist():
    folder_path = "C:\\Videos\\Game"
    preferences = {
        "playlist_folder_pairs": remember_playlist_for_folder({}, folder_path, "Game Clips")
    }
    gui = build_gui_stub(
        folder_path,
        {"No Playlist": None, "Game Clips": "playlist-1"},
        preferences,
    )

    gui._finish_playlist_refresh(True, "Deleted Playlist")

    assert gui.playlist_var.get() == "Game Clips"
    assert gui.upload_manager.playlist_calls == ["playlist-1"]
    assert ("playlist_title", "Game Clips") in gui.state_manager.set_calls
    assert gui.status_var.get() == "Playlists refreshed"
    assert gui.dialog_manager.warning_calls == []


def test_refresh_does_not_retarget_deleted_playlist_to_same_title():
    gui = build_gui_stub(
        "C:\\Videos\\Game",
        {"No Playlist": None, "Game Clips": "replacement-id"},
        {},
    )
    gui._finish_playlist_refresh(
        True,
        "Game Clips",
        previous_playlist_id="deleted-id",
    )

    assert gui.playlist_var.get() == "No Playlist"
    assert gui.upload_manager.playlist_calls == [None]
    assert gui.dialog_manager.warning_calls


def test_playlist_refresh_apply_error_is_reported_without_crashing():
    folder_path = "C:\\Videos\\Game"
    gui = build_gui_stub(
        folder_path,
        {"No Playlist": None, "Game Clips": "playlist-1"},
        {},
    )

    def fail_configure(values):
        raise RuntimeError("combobox destroyed")

    gui.playlist_combo.configure = fail_configure

    gui._finish_playlist_refresh(True, "Game Clips")

    assert gui.status_var.get() == "Playlist refresh error"
    assert gui.dialog_manager.error_calls == [
        (
            "Playlist Refresh Error",
            "Playlists were fetched, but the app could not apply them:\n\ncombobox destroyed",
        )
    ]
    assert any("Error applying playlist refresh: combobox destroyed" in message for message in gui.logs)


def test_match_folder_error_is_reported_without_crashing():
    gui = build_gui_stub(
        "C:\\Videos\\Game",
        {"No Playlist": None},
        {},
    )
    gui.auth_manager = BrokenAuthManager({"No Playlist": None})

    gui._on_match_folder_playlist()

    assert gui.status_var.get() == "Playlist match failed"
    assert gui.dialog_manager.error_calls == [
        (
            "Match Folder Failed",
            "Could not match the folder to a playlist:\n\nplaylist cache unavailable",
        )
    ]
    assert any("Error matching folder to playlist: playlist cache unavailable" in message for message in gui.logs)
