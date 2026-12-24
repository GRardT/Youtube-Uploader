# =============================================================================
# upload_settings_panel.py - Privacy, playlist, and category controls
# =============================================================================
# Purpose: Handles the privacy, playlist, and category dropdowns, playlist
#          keyboard navigation, folder-to-playlist memory, and the Refresh,
#          Match Folder, Create Playlist, and Sort Playlist actions.
#
# `UploadSettingsPanelMixin` is mixed into `YouTubeUploaderGUI`; its methods
# read and write state on the GUI instance and run on the Tk main thread.
# Background playlist work returns to the UI only through `_ui_call`.
# =============================================================================

import tkinter as tk
import threading
import time
import os

import config
from services.playlist_sort_planner import PlaylistSortStatus
from utils.playlist_pairs import get_remembered_playlist, remember_playlist_for_folder
from utils.playlist_navigation import (
    get_next_title_for_keypress,
    get_sorted_playlist_titles,
)


class UploadSettingsPanelMixin:
    """Privacy, playlist, and category controls, including playlist actions."""

    def _populate_playlist_dropdown(self):
        """
        Populates the playlist dropdown with user's playlists from auth_manager.
        """
        playlist_titles = get_sorted_playlist_titles(self.auth_manager.get_playlist_titles())
        self.playlist_combo.configure(values=playlist_titles)
        self.playlist_var.set("No Playlist")

    def _playlist_name_for_label(self, label):
        """Return the remote title represented by a playlist dropdown label."""
        return self.auth_manager.get_playlist_name_for_label(label) or label

    def _playlist_label_for_id(self, playlist_id):
        """Return the current dropdown label for a playlist ID when available."""
        return self.auth_manager.get_playlist_label_for_id(playlist_id)

    def _remember_current_folder_playlist(self, playlist_title, playlist_id):
        """
        Remembers the selected playlist for the current watch folder.
        """
        watch_folder = self.folder_path_var.get()
        if not watch_folder or not playlist_id:
            return

        folder_pairs = self.state_manager.get_preference('playlist_folder_pairs', {})
        updated_pairs = remember_playlist_for_folder(
            folder_pairs,
            watch_folder,
            playlist_title
        )
        self._save_preference('playlist_folder_pairs', updated_pairs)
        self.log(f"Remembered playlist for folder: {watch_folder} -> {playlist_title}")

    def _apply_remembered_playlist_for_folder(self, folder_path):
        """
        Applies a remembered playlist selection for a folder, if available.
        """
        folder_pairs = self.state_manager.get_preference('playlist_folder_pairs', {})
        remembered_title = get_remembered_playlist(folder_pairs, folder_path)
        if not remembered_title:
            return False

        playlist_id = self.auth_manager.get_playlist_id(remembered_title)
        if playlist_id:
            self.playlist_var.set(remembered_title)
            self.upload_manager.set_playlist(playlist_id)
            self._save_preference('playlist_title', remembered_title)
            self.log(f"Selected remembered playlist: {remembered_title}")
            return True

        self.log(f"Remembered playlist is no longer available: {remembered_title}")
        return False

    # -------------------------------------------------------------------------
    # Event Handlers - Dropdown Changes
    # -------------------------------------------------------------------------
    
    def _on_privacy_changed(self, event=None):
        """
        Handler for privacy dropdown selection change.

        Updates the upload_manager with new privacy setting and saves preference.
        """
        if not getattr(self, '_applying_queue_entry', False):
            if not self._queue_editing_allowed():
                return

        privacy = self.privacy_var.get()
        self.upload_manager.set_privacy(privacy)
        self._save_preference('privacy_setting', privacy)
        self.log(f"Privacy setting changed to: {privacy}")
        self._sync_selected_queue_entry_from_controls(remember_playlist=False)

    def _on_playlist_changed(self, event=None):
        """
        Handler for playlist dropdown selection change.

        Updates the upload_manager with new playlist selection and saves preference.
        """
        if not getattr(self, '_applying_queue_entry', False):
            if not self._queue_editing_allowed():
                return

        playlist_title = self.playlist_var.get()
        playlist_id = self.auth_manager.get_playlist_id(playlist_title)

        self.upload_manager.set_playlist(playlist_id)
        self._save_preference('playlist_title', playlist_title)

        if playlist_id:
            self.log(f"Playlist changed to: {playlist_title}")
            self._remember_current_folder_playlist(playlist_title, playlist_id)
        else:
            self.log("Playlist changed to: No Playlist")
        self._sync_selected_queue_entry_from_controls()

    def _set_visible_playlist_title(self, playlist_title):
        """
        Updates the visible playlist title without committing the selection.
        """
        values = list(self.playlist_combo.cget('values'))
        self.playlist_var.set(playlist_title)

        try:
            self.playlist_combo.current(values.index(playlist_title))
        except (ValueError, tk.TclError, AttributeError):
            pass

    def _playlist_key_event_is_relevant(self, event):
        """
        Returns True when a key event belongs to the playlist combobox/popup.
        """
        widget = getattr(event, 'widget', None)
        if widget == self.playlist_combo:
            return True

        try:
            focused_widget_path = str(self.root.tk.call('focus'))
            combo_path = str(self.playlist_combo)
            popdown_path = str(self.root.tk.call(
                'ttk::combobox::PopdownWindow',
                self.playlist_combo
            ))
        except Exception:
            return False

        return (
            focused_widget_path == combo_path
            or focused_widget_path.startswith(popdown_path)
        )

    def _on_playlist_keypress(self, event):
        """
        Handles single-key playlist navigation without committing selection.
        """
        if not self._queue_editing_allowed(show_message=False):
            return "break"

        next_title = get_next_title_for_keypress(
            list(self.playlist_combo.cget('values')),
            self.playlist_var.get(),
            getattr(event, 'char', '')
        )

        if next_title == self.playlist_var.get():
            return None

        self._set_visible_playlist_title(next_title)
        return "break"

    def _on_global_playlist_keypress(self, event):
        """
        Handles key navigation when focus is in the native combobox popup.
        """
        if not self._playlist_key_event_is_relevant(event):
            return None
        return self._on_playlist_keypress(event)

    def _on_playlist_confirmed(self, event=None):
        """
        Commits the currently visible playlist selection.
        """
        if not self._queue_editing_allowed():
            return "break"

        try:
            self.root.after(0, self._on_playlist_changed)
        except AttributeError:
            self._on_playlist_changed()
        return None

    def _on_global_playlist_confirmed(self, event):
        """
        Commits key-cycled playlist selection from the combobox popup.
        """
        if not self._playlist_key_event_is_relevant(event):
            return None
        return self._on_playlist_confirmed(event)

    def _on_match_folder_playlist(self):
        """
        Selects a playlist whose title matches the watch folder name.
        """
        if not self._queue_editing_allowed():
            return

        try:
            watch_folder = self.folder_path_var.get()
            if not watch_folder:
                self.status_var.set("No watch folder selected")
                self.log("Cannot match playlist: no watch folder selected")
                return

            playlist_titles = get_sorted_playlist_titles(self.auth_manager.get_playlist_titles())
            folder_name = os.path.basename(os.path.normpath(watch_folder))
            folder_key = folder_name.casefold()
            matching_titles = [
                title for title in playlist_titles
                if title != "No Playlist"
                and self._playlist_name_for_label(title).casefold() == folder_key
            ]
            matched_title = matching_titles[0] if len(matching_titles) == 1 else None

            if not matched_title:
                self.status_var.set("No matching playlist found")
                if len(matching_titles) > 1:
                    self.log(
                        f"Multiple playlists match folder name '{folder_name}'; "
                        "select one by its playlist ID"
                    )
                else:
                    self.log(f"No playlist exactly matches folder name: {folder_name}")
                return

            self.playlist_var.set(matched_title)
            self._on_playlist_changed()
            self.status_var.set(f"Matched playlist: {matched_title}")
            self.log(f"Matched folder to playlist: {watch_folder} -> {matched_title}")
        except Exception as e:
            self.status_var.set("Playlist match failed")
            self.log(f"Error matching folder to playlist: {str(e)}")
            self.dialog_manager.show_error(
                "Match Folder Failed",
                f"Could not match the folder to a playlist:\n\n{str(e)}"
            )

    def _find_existing_playlist_title(self, playlist_title):
        """
        Finds an existing real playlist title by exact case-insensitive match.
        """
        for existing_title in self.auth_manager.get_playlist_titles():
            if existing_title == "No Playlist":
                continue
            if self._playlist_name_for_label(existing_title).casefold() == playlist_title.casefold():
                return existing_title
        return None

    def _prompt_for_new_playlist_title(self, default_title):
        """
        Prompts for a unique playlist title.
        """
        current_title = default_title

        while True:
            playlist_title = self.dialog_manager.ask_text(
                "Create Playlist",
                "Playlist title:",
                current_title
            )

            if playlist_title is None:
                return None

            playlist_title = playlist_title.strip()
            if not playlist_title:
                self.status_var.set("Playlist creation cancelled")
                self.log("Playlist creation cancelled: empty title")
                return None

            existing_title = self._find_existing_playlist_title(playlist_title)
            if not existing_title:
                return playlist_title

            choice = self.dialog_manager.ask_yes_no_cancel(
                "Playlist Already Exists",
                f"A playlist named '{existing_title}' already exists.\n\n"
                "Yes: select the existing playlist\n"
                "No: enter a different title\n"
                "Cancel: stop creating a playlist"
            )

            if choice is True:
                self.playlist_var.set(existing_title)
                self._on_playlist_changed()
                self.status_var.set(f"Selected existing playlist: {existing_title}")
                self.log(f"Selected existing playlist instead of creating duplicate: {existing_title}")
                return None

            if choice is None:
                self.status_var.set("Playlist creation cancelled")
                self.log("Playlist creation cancelled")
                return None

            current_title = playlist_title

    def _on_create_playlist_from_folder(self):
        """
        Creates a YouTube playlist from the selected watch folder name.
        """
        if not self._queue_editing_allowed():
            return

        watch_folder = self.folder_path_var.get()
        if not watch_folder:
            self.status_var.set("No watch folder selected")
            self.log("Cannot create playlist: no watch folder selected")
            return

        default_title = os.path.basename(os.path.normpath(watch_folder))
        playlist_title = self._prompt_for_new_playlist_title(default_title)
        if not playlist_title:
            return

        privacy_status = self.privacy_var.get()
        self.create_playlist_button.config(state=tk.DISABLED)
        self.status_var.set("Creating playlist...")
        self.log(f"Creating playlist '{playlist_title}' with privacy: {privacy_status}")

        def create_thread():
            try:
                result = self._create_playlist_with_recovery(playlist_title, privacy_status)
            except Exception as e:
                self.log(f"Error creating playlist: {str(e)}")
                self._ui_call(self._finish_create_playlist, False, playlist_title, None, False, str(e))
                return

            success, result_title, playlist_id, refreshed, message = result
            self._ui_call(self._finish_create_playlist, success, result_title, playlist_id, refreshed, message)

        thread = threading.Thread(target=create_thread, daemon=True)
        thread.start()

    def _refresh_client_before_playlist_create(self):
        """
        Refreshes a stale YouTube client before creating a playlist.
        """
        if not self.upload_manager.needs_client_refresh():
            return

        self.log("Refreshing YouTube API client before playlist creation...")
        try:
            if self.auth_manager.refresh_youtube_client():
                self.upload_manager.set_youtube_client(self.auth_manager.youtube)
                self.log("YouTube API client refreshed before playlist creation")
            else:
                self.log("Warning: YouTube API client refresh failed before playlist creation")
        except Exception as e:
            self.log(f"Warning: Could not refresh YouTube API client before playlist creation: {str(e)}")

    def _fetch_playlists_for_create_recovery(self):
        """
        Refreshes playlists while recovering from a playlist-create failure.
        """
        try:
            return self.auth_manager.fetch_playlists()
        except Exception as e:
            self.log(f"Could not refresh playlists after playlist creation error: {str(e)}")
            return False

    def _create_playlist_with_recovery(self, playlist_title, privacy_status):
        """
        Creates a playlist with conservative transient-network recovery.

        A second create request is only sent after a playlist refresh succeeds
        and confirms the requested title was not created by the first request.
        """
        self._refresh_client_before_playlist_create()
        transient_retry_count = 0

        while True:
            success, message, playlist_id = self.upload_manager.create_playlist(
                playlist_title,
                privacy_status
            )

            if success and playlist_id:
                refreshed = self._fetch_playlists_for_create_recovery()
                return True, playlist_title, playlist_id, refreshed, message

            if not self.upload_manager.is_transient_network_error(message):
                return False, playlist_title, None, False, message

            self.log(f"Transient network error creating playlist: {message}")
            refreshed = self._fetch_playlists_for_create_recovery()
            if not refreshed:
                safe_message = (
                    "Playlist creation hit a transient connection error, and the app "
                    "could not verify whether YouTube created it. Refresh playlists "
                    "before trying again to avoid a duplicate playlist."
                )
                return False, playlist_title, None, False, safe_message

            existing_title = self._find_existing_playlist_title(playlist_title)
            if existing_title:
                existing_id = self.auth_manager.get_playlist_id(existing_title)
                recovered_message = (
                    f"Found playlist '{existing_title}' after a transient creation error; "
                    "using it without creating a duplicate."
                )
                self.log(recovered_message)
                return True, existing_title, existing_id, True, recovered_message

            if transient_retry_count >= config.MAX_UPLOAD_RETRY_ATTEMPTS:
                return False, playlist_title, None, True, message

            transient_retry_count += 1
            delay = config.TRANSIENT_NETWORK_ERROR_RETRY_DELAY_SECONDS
            self.log(
                f"Waiting {delay} seconds before retrying playlist creation "
                f"(attempt {transient_retry_count + 1}/{config.MAX_UPLOAD_RETRY_ATTEMPTS + 1})..."
            )
            time.sleep(delay)

    def _finish_create_playlist(self, success, playlist_title, playlist_id, refreshed, message):
        """
        Applies playlist creation results on the Tkinter thread.
        """
        self._restore_queue_action_control_state(self.create_playlist_button)

        if not success or not playlist_id:
            self.status_var.set("Playlist creation failed")
            self.log(f"Playlist creation failed: {message}")
            self.dialog_manager.show_error(
                "Playlist Creation Failed",
                f"Could not create playlist:\n\n{message}"
            )
            return

        if not refreshed:
            self.auth_manager.add_playlist(playlist_title, playlist_id)
            self.log("Playlist refresh failed after creation; using local cache update")
        elif self.auth_manager.get_playlist_id(playlist_title) != playlist_id:
            self.auth_manager.add_playlist(playlist_title, playlist_id)
            self.log("Created playlist was not present after refresh; using local cache update")

        playlist_titles = get_sorted_playlist_titles(self.auth_manager.get_playlist_titles())
        self.playlist_combo.configure(values=playlist_titles)
        playlist_label = self._playlist_label_for_id(playlist_id) or playlist_title
        self.playlist_var.set(playlist_label)
        self._on_playlist_changed()
        self.status_var.set(f"Created playlist: {playlist_title}")
        self.log(message)
        self.dialog_manager.show_info(
            "Playlist Created",
            f"Created playlist:\n\n{playlist_title}"
        )

    def _on_refresh_playlists(self):
        """
        Handler for Refresh Playlists button.

        Fetches the latest YouTube playlists without rebuilding the client or
        restarting the app. Network work happens on a background thread.
        """
        if not self._queue_editing_allowed():
            return

        previous_selection = self.playlist_var.get() or "No Playlist"
        previous_playlist_id = self.auth_manager.get_playlist_id(previous_selection)
        origin_entry_id = self._selected_queue_entry_id()
        self.refresh_playlists_button.config(state=tk.DISABLED)
        self.status_var.set("Refreshing playlists...")
        self.log("Refreshing playlists from YouTube...")

        def refresh_thread():
            try:
                refreshed = self.auth_manager.fetch_playlists()
            except Exception as e:
                self.log(f"Error refreshing playlists: {str(e)}")
                self._ui_call(
                    self._finish_playlist_refresh,
                    False,
                    previous_selection,
                    str(e),
                    previous_playlist_id,
                    origin_entry_id=origin_entry_id,
                )
                return

            self._ui_call(
                self._finish_playlist_refresh,
                refreshed,
                previous_selection,
                None,
                previous_playlist_id,
                origin_entry_id=origin_entry_id,
            )

        thread = threading.Thread(target=refresh_thread, daemon=True)
        thread.start()

    def _finish_playlist_refresh(
        self,
        refreshed,
        previous_selection,
        error_message=None,
        previous_playlist_id=None,
        origin_entry_id=None,
    ):
        """
        Applies playlist refresh results on the Tkinter thread.

        ``origin_entry_id`` is the queue entry selected when the refresh
        started. If another entry is selected now, the controls already show
        that entry's playlist, so only the dropdown choices are refreshed.
        """
        try:
            self._restore_queue_action_control_state(self.refresh_playlists_button)

            if not refreshed:
                self.status_var.set("Playlist refresh failed")
                details = f"\n\n{error_message}" if error_message else ""
                self.log("Playlist refresh failed")
                self.dialog_manager.show_error(
                    "Playlist Refresh Failed",
                    f"Could not refresh playlists from YouTube.{details}"
                )
                return

            playlist_titles = get_sorted_playlist_titles(self.auth_manager.get_playlist_titles())
            self.log(
                f"Playlist refresh returned {max(0, len(playlist_titles) - 1)} playlist(s); "
                f"previous selection: {previous_selection}"
            )
            self.playlist_combo.configure(values=playlist_titles)
            self._refresh_queue_playlist_labels()

            if self._selected_queue_entry_id() != origin_entry_id:
                self.status_var.set("Playlists refreshed")
                self.log(
                    "Playlists refreshed; queue selection changed during the "
                    "refresh, so the current entry's playlist was kept"
                )
                return

            refreshed_label = (
                self._playlist_label_for_id(previous_playlist_id)
                if previous_playlist_id else None
            )
            if refreshed_label in playlist_titles:
                self.playlist_var.set(refreshed_label)
                self.upload_manager.set_playlist(previous_playlist_id)
                self.status_var.set("Playlists refreshed")
                self.log("Playlists refreshed successfully")
                self._sync_selected_queue_entry_from_controls()
                return

            if not previous_playlist_id and previous_selection in playlist_titles:
                self.playlist_var.set(previous_selection)
                self.upload_manager.set_playlist(self.auth_manager.get_playlist_id(previous_selection))
                self.status_var.set("Playlists refreshed")
                self.log("Playlists refreshed successfully")
                self._sync_selected_queue_entry_from_controls()
                return

            current_folder = self.folder_path_var.get()
            if current_folder and self._apply_remembered_playlist_for_folder(current_folder):
                self.status_var.set("Playlists refreshed")
                self.log("Applied remembered playlist after refresh")
                self._sync_selected_queue_entry_from_controls()
                return

            self.playlist_var.set("No Playlist")
            self.upload_manager.set_playlist(None)
            self._save_preference('playlist_title', "No Playlist")
            self._sync_selected_queue_entry_from_controls()
            self.status_var.set("Playlists refreshed")
            self.log(f"Previously selected playlist no longer exists: {previous_selection}")
            self.dialog_manager.show_warning(
                "Playlist No Longer Available",
                f"The previously selected playlist is no longer available:\n\n"
                f"{previous_selection}\n\n"
                "Playlist selection has been reset to No Playlist."
            )
        except Exception as e:
            self.status_var.set("Playlist refresh error")
            self.log(f"Error applying playlist refresh: {str(e)}")
            self.dialog_manager.show_error(
                "Playlist Refresh Error",
                f"Playlists were fetched, but the app could not apply them:\n\n{str(e)}"
            )

    def _on_category_changed(self, event=None):
        """
        Handler for category dropdown selection change.

        Updates the upload_manager with new category selection and saves preference.
        """
        if not getattr(self, '_applying_queue_entry', False):
            if not self._queue_editing_allowed():
                return

        category = self.category_var.get()
        self.upload_manager.set_category(category)
        self._save_preference('video_category', category)
        self.log(f"Video category changed to: {category}")
        self._sync_selected_queue_entry_from_controls()

    def _on_sort_playlist(self):
        """Starts a fresh minimum-move sort or safely stops the active one."""
        if getattr(self, 'playlist_sort_active', False):
            self._request_playlist_sort_stop()
            return
        if not self._queue_editing_allowed():
            return
        if not self.upload_manager.join_upload_executor(timeout=0):
            self.dialog_manager.show_warning(
                "Upload Work Active",
                "Wait for the active upload or recovery operation to finish "
                "before sorting a playlist.",
            )
            return

        playlist_title = self.playlist_var.get()
        playlist_id = self.auth_manager.get_playlist_id(playlist_title)
        playlist_name = self._playlist_name_for_label(playlist_title)
        if not playlist_id:
            self.dialog_manager.show_warning(
                "No Playlist Selected",
                "Please select a playlist to sort.\n\n"
                "(The 'No Playlist' option cannot be sorted)"
            )
            return

        self.playlist_sort_active = True
        self.playlist_sort_stop_event.clear()
        self._set_queue_edit_controls_enabled(False)
        self.sort_playlist_button.config(text="Stop Sorting", state=tk.NORMAL)
        self.start_button.config(state=tk.DISABLED)
        self.upload_file_button.config(state=tk.DISABLED)
        self.status_var.set("Analyzing playlist order...")
        self.log(f"Starting sort for playlist: {playlist_name}")

        def confirm_analysis(analysis):
            decision = {'confirmed': False}
            completed = threading.Event()

            def show_confirmation():
                if self.playlist_sort_stop_event.is_set():
                    completed.set()
                    return
                duration = max(
                    0,
                    analysis.planned_updates - 1,
                ) * config.PLAYLIST_SORT_UPDATE_INTERVAL_SECONDS
                message = (
                    f"Sort playlist '{playlist_name}' alphabetically?\n\n"
                    f"Playlist items: {analysis.item_count:,}\n"
                    f"Inspection API calls already made: "
                    f"{analysis.scan_request_count:,}\n"
                    f"Minimum required position updates: "
                    f"{analysis.planned_updates:,}\n"
                    f"Minimum pacing time: {duration:,} second(s)\n\n"
                    "Google's remaining quota and rate limits cannot be "
                    "determined reliably. If interrupted, accepted changes "
                    "remain on YouTube and the next attempt will rescan before "
                    "planning any more moves.\n\nContinue?"
                )
                decision['confirmed'] = self.dialog_manager.ask_yes_no(
                    "Confirm Playlist Sort", message
                )
                completed.set()

            if not self._ui_call(show_confirmation):
                return False
            while not completed.wait(0.1):
                if self.playlist_sort_stop_event.is_set():
                    return False
            return decision['confirmed']

        def sort_thread():
            try:
                def progress(current, total, message):
                    if total > 0:
                        self._ui_call(
                            self.status_var.set,
                            f"Sorting playlist: {current}/{total}",
                        )
                        percent = (current / total) * 100
                        self._ui_call(self.progress_var.set, percent)
                    else:
                        self._ui_call(self.status_var.set, message)
                    self.log(message)

                result = self.upload_manager.sort_playlist_with_verification(
                    playlist_id,
                    playlist_title=playlist_name,
                    confirm_callback=confirm_analysis,
                    progress_callback=progress,
                    should_stop=self.playlist_sort_stop_event.is_set,
                )
                self._ui_call(
                    self._finish_playlist_sort,
                    playlist_title,
                    result,
                    None,
                )
            except Exception as error:
                self.log(f"Error during playlist sort: {error}")
                self._ui_call(
                    self._finish_playlist_sort,
                    playlist_title,
                    None,
                    error,
                )

        self.playlist_sort_thread = threading.Thread(
            target=sort_thread,
            name='playlist-sort',
            daemon=True,
        )
        self.playlist_sort_thread.start()

    def _request_playlist_sort_stop(self):
        if not getattr(self, 'playlist_sort_active', False):
            return
        self.playlist_sort_stop_event.set()
        self.sort_playlist_button.config(text="Stopping...", state=tk.DISABLED)
        self.status_var.set("Stopping playlist sort safely...")
        self.log("Playlist sort stop requested")

    def _finish_playlist_sort(self, playlist_title, result, error):
        self.playlist_sort_active = False
        self.playlist_sort_thread = None
        self.progress_var.set(0)
        self._set_queue_edit_controls_enabled(True)
        self.sort_playlist_button.config(text="Sort Playlist", state=tk.NORMAL)
        self.start_button.config(state=tk.NORMAL)
        self.upload_file_button.config(state=tk.NORMAL)

        if error:
            self.status_var.set("Playlist sort error")
            self.dialog_manager.show_error(
                "Sort Error", f"An error occurred during sorting:\n\n{error}"
            )
            return

        detail = (
            f"{result.message}\n\n"
            f"Planned updates: {result.planned_updates:,}\n"
            f"Accepted updates: {result.applied_updates:,}"
        )
        if result.status in {
            PlaylistSortStatus.ALREADY_SORTED,
            PlaylistSortStatus.COMPLETED,
        }:
            self.status_var.set("Playlist order verified")
            self.dialog_manager.show_info("Sort Complete", detail)
        elif result.status == PlaylistSortStatus.CANCELLED:
            self.status_var.set("Playlist sort stopped")
            self.dialog_manager.show_warning("Sort Stopped", detail)
        elif result.status == PlaylistSortStatus.LIMITED:
            self.status_var.set("Playlist sort paused by Google")
            self.dialog_manager.show_warning("Sort Paused", detail)
        else:
            self.status_var.set("Playlist sort not verified")
            self.dialog_manager.show_error("Sort Not Verified", detail)
