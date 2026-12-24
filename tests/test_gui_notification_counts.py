import types

from gui import YouTubeUploaderGUI


class FakeStateManager:
    def __init__(self, uploaded_today, uploaded_since_resume=None):
        self.uploaded_today = uploaded_today
        self.uploaded_since_resume = uploaded_since_resume

    def get_upload_count_for_date(self):
        return self.uploaded_today

    def get_upload_count_since_resume(self):
        return self.uploaded_since_resume


class FakeFileHandler:
    def __init__(self, pending_count):
        self.pending_count = pending_count
        self.counted_folder = None

    def count_video_files(self, watch_folder):
        self.counted_folder = watch_folder
        return self.pending_count


def make_gui(
    uploaded_today=4,
    uploaded_since_resume=None,
    pending_count=7,
    watch_folder="/watch",
):
    gui = YouTubeUploaderGUI.__new__(YouTubeUploaderGUI)
    gui.state_manager = FakeStateManager(uploaded_today, uploaded_since_resume)
    gui.file_handler = FakeFileHandler(pending_count)
    gui.folder_path_var = types.SimpleNamespace(get=lambda: watch_folder)
    gui.upload_summary_var = types.SimpleNamespace(value=None)
    gui.upload_summary_var.set = lambda value: setattr(
        gui.upload_summary_var, "value", value
    )
    gui._ui_call = lambda callback, *args: callback(*args)
    gui.log = lambda message: None
    return gui


def test_upload_summary_separates_today_from_observed_window():
    gui = make_gui(uploaded_today=4, uploaded_since_resume=10, pending_count=291)

    gui._refresh_upload_summary()

    assert gui.upload_summary_var.value == (
        "Uploaded today (since midnight): 4 | "
        "Since uploads resumed: 10 | Remaining in folder: 291"
    )


def test_upload_summary_marks_unobserved_window_unavailable():
    gui = make_gui(uploaded_today=4, uploaded_since_resume=None)

    gui._refresh_upload_summary()

    assert "Since uploads resumed: —" in gui.upload_summary_var.value


def test_notification_count_line_uses_existing_summary_sources():
    gui = make_gui(uploaded_today=4, pending_count=7)

    line = gui._get_notification_count_line()

    assert line == "Uploaded today: 4 | Pending in watched folder: 7"
    assert gui.file_handler.counted_folder == "/watch"


def test_notification_count_line_accepts_explicit_watch_folder():
    gui = make_gui(uploaded_today=2, pending_count=3)

    line = gui._get_notification_count_line("C:/Videos")

    assert line == "Uploaded today: 2 | Pending in watched folder: 3"
    assert gui.file_handler.counted_folder == "C:/Videos"


def test_with_discord_notification_counts_appends_count_line():
    gui = make_gui(uploaded_today=1, pending_count=0)

    message = gui._with_discord_notification_counts("Batch complete")

    assert message == (
        "Batch complete\n\n"
        "Uploaded today: 1 | Pending in watched folder: 0"
    )
