# =============================================================================
# queue_panel.py - Upload queue panel for the main window
# =============================================================================
# Purpose: Queue entry editing and persistence, the queue table, queue worker
#          start/stop/Force Check, progress/activity display, and the callback
#          map consumed by `UploadQueueDispatcher`.
#
# `QueuePanelMixin` is mixed into `YouTubeUploaderGUI`; its methods read and
# write state on the GUI instance and run on the Tk main thread. Worker
# callbacks reach it only through the GUI's UI-event queue (`_ui_call`).
# =============================================================================

import tkinter as tk
import os
import uuid
from datetime import datetime

import config
from services.upload_queue import (
    PLAYLIST_UNAVAILABLE_REASON,
    QueueEntry,
    UploadQueueConfig,
)


class QueuePanelMixin:
    """Queue table, entry editing, worker control, and activity display."""

    def _load_queue_preferences(self, prefs):
        """
        Loads queue entries while preserving old single-folder preferences.
        """
        queue_config = prefs.get('upload_queue') or {}
        raw_entries = queue_config.get('entries') or []
        current_entry_id = queue_config.get('current_entry_id')

        entries = []
        for raw_entry in raw_entries:
            entry = QueueEntry.from_dict(raw_entry)
            if entry.playlist_title != "No Playlist":
                playlist_id = entry.playlist_id
                label = self._playlist_label_for_id(playlist_id)
                if not label and not playlist_id:
                    playlist_id = self.auth_manager.get_playlist_id(entry.playlist_title)
                    label = self._playlist_label_for_id(playlist_id)
                label = label or entry.playlist_title
                entry = QueueEntry(
                    **{
                        **entry.to_dict(),
                        'playlist_id': playlist_id,
                        'playlist_title': label,
                        'paused_reason': (
                            None if self._playlist_label_for_id(playlist_id)
                            else entry.paused_reason or (
                                PLAYLIST_UNAVAILABLE_REASON if playlist_id else None
                            )
                        ),
                    }
                )
            entries.append(entry)

        try:
            self.queue_entries = UploadQueueConfig.normalize_entries(entries)
        except ValueError as e:
            self.log(f"Queue preferences require review: {str(e)}")
            self.queue_entries = entries

        if self.queue_entries:
            if not current_entry_id or not self._find_queue_entry(current_entry_id):
                current_entry_id = self.queue_entries[0].entry_id
            self.current_queue_entry_id = current_entry_id
            self._apply_queue_entry_to_controls(self._find_queue_entry(current_entry_id))
        else:
            self.current_queue_entry_id = None

        self._persist_queue_entries()
        self._refresh_queue_table()
        self._log_queue_snapshot("loading preferences")

    def _find_queue_entry(self, entry_id):
        for entry in self.queue_entries:
            if entry.entry_id == entry_id:
                return entry
        return None

    def _selected_queue_entry(self):
        if not hasattr(self, 'queue_tree'):
            return self._find_queue_entry(getattr(self, 'current_queue_entry_id', None))
        selection = self.queue_tree.selection()
        if selection:
            return self._find_queue_entry(selection[0])
        return self._find_queue_entry(self.current_queue_entry_id)

    def _selected_queue_entry_id(self):
        if not hasattr(self, 'queue_entries'):
            return None
        entry = self._selected_queue_entry()
        return entry.entry_id if entry else None

    def _queue_entry_from_current_controls(self, entry_id=None, enabled=True):
        playlist_title = self.playlist_var.get() or "No Playlist"
        playlist_id = self.auth_manager.get_playlist_id(playlist_title)
        if playlist_title == "No Playlist":
            playlist_id = None

        return QueueEntry(
            entry_id=entry_id or str(uuid.uuid4()),
            folder_path=self.folder_path_var.get(),
            playlist_title=playlist_title,
            playlist_id=playlist_id,
            privacy_status=self.privacy_var.get(),
            category=self.category_var.get(),
            enabled=enabled,
        )

    def _apply_queue_entry_to_controls(self, entry):
        if not entry:
            return

        self._applying_queue_entry = True
        try:
            self.folder_path_var.set(entry.folder_path)
            self.privacy_var.set(entry.privacy_status)
            self.playlist_var.set(entry.playlist_title or "No Playlist")
            self.category_var.set(entry.category)
            self.upload_manager.set_privacy(entry.privacy_status)
            self.upload_manager.set_playlist(entry.playlist_id)
            self.upload_manager.set_category(entry.category)
            self._save_preference('last_watch_folder', entry.folder_path)
            self._save_preference('privacy_setting', entry.privacy_status)
            self._save_preference('playlist_title', entry.playlist_title or "No Playlist")
            self._save_preference('video_category', entry.category)
            self._refresh_upload_summary(entry.folder_path)
        finally:
            self._applying_queue_entry = False

    def _persist_queue_entries(self):
        try:
            queue_config = UploadQueueConfig.to_preferences(
                self.queue_entries,
                self.current_queue_entry_id,
            )
            self.state_manager.save_upload_queue(queue_config)
        except ValueError as e:
            self.log(f"Queue not saved: {str(e)}")
        except Exception as e:
            self.log(f"Warning: Could not save upload queue: {str(e)}")

    def _refresh_queue_table(self):
        if not hasattr(self, 'queue_tree'):
            return
        for item in self.queue_tree.get_children():
            self.queue_tree.delete(item)

        for entry in self.queue_entries:
            status = entry.paused_reason or entry.last_status or ""
            self.queue_tree.insert(
                '',
                tk.END,
                iid=entry.entry_id,
                values=(
                    "Yes" if entry.enabled else "No",
                    entry.folder_path,
                    entry.playlist_title,
                    entry.privacy_status,
                    entry.category,
                    status,
                )
            )

        if self.current_queue_entry_id and self._find_queue_entry(self.current_queue_entry_id):
            self.queue_tree.selection_set(self.current_queue_entry_id)
            self.queue_tree.focus(self.current_queue_entry_id)

    def _sync_selected_queue_entry_from_controls(self, remember_playlist=True):
        if getattr(self, '_applying_queue_entry', False):
            return False
        if not hasattr(self, 'queue_entries'):
            return False
        if not self._queue_editing_allowed(show_message=False):
            return False
        selected = self._selected_queue_entry()
        if not selected:
            return False
        updated = self._queue_entry_from_current_controls(
            entry_id=selected.entry_id,
            enabled=selected.enabled,
        )
        updated = QueueEntry(
            **{
                **updated.to_dict(),
                'paused_reason': None,
                'last_status': selected.last_status,
                'last_checked_at': selected.last_checked_at,
            }
        )
        changed_fields = self._queue_entry_changed_fields(selected, updated)
        if not changed_fields:
            return False
        with self.queue_lock:
            candidate = [
                updated if entry.entry_id == selected.entry_id else entry
                for entry in self.queue_entries
            ]
            try:
                self.queue_entries = UploadQueueConfig.normalize_entries(candidate)
            except ValueError as e:
                self.dialog_manager.show_error("Queue Entry", str(e))
                return False
            self.current_queue_entry_id = updated.entry_id
        self._save_queue_preferences_from_entry(updated)
        should_remember_playlist = (
            remember_playlist
            and updated.playlist_id
            and any(label in ('folder', 'playlist') for label, *_ in changed_fields)
        )
        if should_remember_playlist:
            self._remember_current_folder_playlist(updated.playlist_title, updated.playlist_id)
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.status_var.set("Queue entry updated")
        self.log(
            f"Updated queue entry: {updated.folder_path}; "
            f"{self._format_queue_entry_changes(changed_fields)}"
        )
        return True

    def _queue_entry_changed_fields(self, old_entry, new_entry):
        fields = (
            ('folder', old_entry.folder_path, new_entry.folder_path),
            ('playlist', old_entry.playlist_title, new_entry.playlist_title),
            ('privacy', old_entry.privacy_status, new_entry.privacy_status),
            ('category', old_entry.category, new_entry.category),
        )
        return [
            (label, old_value, new_value)
            for label, old_value, new_value in fields
            if old_value != new_value
        ]

    def _format_queue_entry_changes(self, changed_fields):
        return ", ".join(
            f"{label}: {old_value or '(blank)'} -> {new_value or '(blank)'}"
            for label, old_value, new_value in changed_fields
        )

    def _queue_editing_allowed(self, show_message=True):
        if not self._queue_is_running():
            return True
        if show_message:
            message = "Stop watching before editing the upload queue."
            self.status_var.set(message)
            self.log(message)
        return False

    def _set_queue_edit_controls_enabled(self, enabled):
        button_state = tk.NORMAL if enabled else tk.DISABLED
        for button_name in (
            'queue_add_button',
            'queue_save_button',
            'queue_toggle_button',
            'queue_up_button',
            'queue_down_button',
            'queue_delete_button',
            'queue_clear_button',
            'browse_button',
            'refresh_playlists_button',
            'match_folder_button',
            'create_playlist_button',
            'sort_playlist_button',
        ):
            button = getattr(self, button_name, None)
            if button:
                button.config(state=button_state)

        for combo_name in (
            'privacy_combo',
            'playlist_combo',
            'category_combo',
        ):
            combo = getattr(self, combo_name, None)
            if combo:
                combo.config(state='readonly' if enabled else tk.DISABLED)

        folder_entry = getattr(self, 'folder_entry', None)
        if folder_entry:
            folder_entry.config(state=tk.NORMAL if enabled else 'readonly')

    def _restore_queue_action_control_state(self, control):
        control.config(state=tk.DISABLED if self._queue_is_running() else tk.NORMAL)

    def _set_queue_entry_status(self, entry_id, status, paused_reason=None):
        with self.queue_lock:
            updated_entries = []
            for entry in self.queue_entries:
                if entry.entry_id != entry_id:
                    updated_entries.append(entry)
                    continue
                updated_entries.append(QueueEntry(
                    **{
                        **entry.to_dict(),
                        'last_status': status,
                        'paused_reason': paused_reason,
                        'last_checked_at': datetime.now().isoformat(timespec='seconds'),
                    }
                ))
            self.queue_entries = updated_entries
        self._persist_queue_entries()
        self._ui_call(self._refresh_queue_table)

    def _get_queue_snapshot(self):
        with self.queue_lock:
            return list(self.queue_entries)

    def _format_queue_entry_for_log(self, entry, index=None):
        prefix = f"#{index + 1} " if index is not None else ""
        return (
            f"{prefix}id={entry.entry_id}, enabled={entry.enabled}, "
            f"folder='{entry.folder_path}', playlist='{entry.playlist_title}', "
            f"privacy='{entry.privacy_status}', category='{entry.category}', "
            f"status='{entry.paused_reason or entry.last_status or ''}'"
        )

    def _log_queue_snapshot(self, context):
        entries = self._get_queue_snapshot()
        enabled_count = sum(1 for entry in entries if entry.enabled)
        self.log(
            f"Queue snapshot after {context}: {enabled_count} enabled / "
            f"{len(entries)} total entr{'y' if len(entries) == 1 else 'ies'}"
        )
        for index, entry in enumerate(entries):
            self.log(f"Queue snapshot entry: {self._format_queue_entry_for_log(entry, index)}")

    def _refresh_queue_playlist_labels(self):
        """Keep saved queue labels paired with their stable playlist IDs."""
        entries = getattr(self, 'queue_entries', None)
        if not entries:
            return

        updated_entries = []
        for entry in entries:
            label = self._playlist_label_for_id(entry.playlist_id)
            if label and label != entry.playlist_title:
                entry = QueueEntry(
                    **{
                        **entry.to_dict(),
                        'playlist_title': label,
                    }
                )
            updated_entries.append(entry)

        if updated_entries != entries:
            self.queue_entries = updated_entries
            self._persist_queue_entries()
            self._refresh_queue_table()

    # -------------------------------------------------------------------------
    # Queue Entry Handlers
    # -------------------------------------------------------------------------

    def _on_queue_selection_changed(self, event=None):
        """
        Applies the selected queue row to the existing upload-setting controls.
        """
        entry = self._selected_queue_entry()
        if not entry:
            return
        self.current_queue_entry_id = entry.entry_id
        self._apply_queue_entry_to_controls(entry)
        self._persist_queue_entries()

    def _save_queue_preferences_from_entry(self, entry):
        self._save_preference('last_watch_folder', entry.folder_path)
        self._save_preference('privacy_setting', entry.privacy_status)
        self._save_preference('playlist_title', entry.playlist_title)
        self._save_preference('video_category', entry.category)

    def _on_add_queue_entry(self):
        """
        Adds a new queue entry, then selects it for reactive editing.
        """
        if not self._queue_editing_allowed():
            return

        folder = self.dialog_manager.ask_directory(title="Select Queue Folder")
        if not folder:
            return

        probe_entry = QueueEntry(
            **{
                **self._queue_entry_from_current_controls().to_dict(),
                'folder_path': folder,
            }
        )
        try:
            UploadQueueConfig.normalize_entries(self.queue_entries + [probe_entry])
        except ValueError as e:
            self.dialog_manager.show_error("Queue Entry", str(e))
            return

        self.folder_path_var.set(folder)
        self._save_preference('last_watch_folder', folder)
        self.log(f"Queue folder selected for new entry: {folder}")
        self._apply_remembered_playlist_for_folder(folder)
        entry = self._queue_entry_from_current_controls()

        with self.queue_lock:
            candidate = self.queue_entries + [entry]
            try:
                self.queue_entries = UploadQueueConfig.normalize_entries(candidate)
            except ValueError as e:
                self.dialog_manager.show_error("Queue Entry", str(e))
                return
            self.current_queue_entry_id = entry.entry_id

        self._save_queue_preferences_from_entry(entry)
        if entry.playlist_id:
            self._remember_current_folder_playlist(entry.playlist_title, entry.playlist_id)
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.log(f"Added queue entry: {entry.folder_path} -> {entry.playlist_title}")
        self._log_queue_snapshot("adding entry")

    def _on_save_selected_queue_entry(self):
        """
        Saves the visible folder/settings to the selected queue entry.
        """
        if not self._queue_editing_allowed():
            return
        if not self.folder_path_var.get():
            self.dialog_manager.show_error("Queue Entry", config.ERROR_NO_WATCH_FOLDER)
            return

        selected = self._selected_queue_entry()
        if not selected:
            self.dialog_manager.show_error("Queue Entry", "Select a queue entry to save.")
            return

        entry = self._queue_entry_from_current_controls(
            entry_id=selected.entry_id,
            enabled=selected.enabled,
        )
        entry = QueueEntry(
            **{
                **entry.to_dict(),
                'paused_reason': None,
                'last_status': selected.last_status,
                'last_checked_at': selected.last_checked_at,
            }
        )

        with self.queue_lock:
            candidate = [
                entry if existing.entry_id == selected.entry_id else existing
                for existing in self.queue_entries
            ]
            try:
                self.queue_entries = UploadQueueConfig.normalize_entries(candidate)
            except ValueError as e:
                self.dialog_manager.show_error("Queue Entry", str(e))
                return
            self.current_queue_entry_id = entry.entry_id

        self._save_queue_preferences_from_entry(entry)
        if entry.playlist_id:
            self._remember_current_folder_playlist(entry.playlist_title, entry.playlist_id)
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.log(f"Saved selected queue entry: {entry.folder_path} -> {entry.playlist_title}")
        self._log_queue_snapshot("saving selected entry")

    def _on_toggle_queue_entry(self):
        if not self._queue_editing_allowed():
            return
        entry = self._selected_queue_entry()
        if not entry:
            return
        updated = QueueEntry(**{**entry.to_dict(), 'enabled': not entry.enabled})
        with self.queue_lock:
            candidate = [
                updated if existing.entry_id == entry.entry_id else existing
                for existing in self.queue_entries
            ]
            try:
                self.queue_entries = UploadQueueConfig.normalize_entries(candidate)
            except ValueError as e:
                self.dialog_manager.show_error("Queue Entry", str(e))
                return
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.log(
            f"Queue entry {'enabled' if updated.enabled else 'disabled'}: "
            f"{self._format_queue_entry_for_log(updated)}"
        )
        self._log_queue_snapshot("toggling entry")

    def _move_selected_queue_entry(self, direction):
        if not self._queue_editing_allowed():
            return
        entry = self._selected_queue_entry()
        if not entry:
            return
        with self.queue_lock:
            index = next(
                (i for i, existing in enumerate(self.queue_entries) if existing.entry_id == entry.entry_id),
                None
            )
            if index is None:
                return
            new_index = index + direction
            if new_index < 0 or new_index >= len(self.queue_entries):
                return
            self.queue_entries[index], self.queue_entries[new_index] = (
                self.queue_entries[new_index],
                self.queue_entries[index],
            )
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.log(
            f"Moved queue entry {'up' if direction < 0 else 'down'}: "
            f"id={entry.entry_id}"
        )
        self._log_queue_snapshot("moving entry")

    def _on_delete_queue_entry(self):
        if not self._queue_editing_allowed():
            return
        entry = self._selected_queue_entry()
        if not entry:
            return
        confirmed = self.dialog_manager.ask_yes_no(
            "Delete Queue Entry",
            "Remove this queue entry only?\n\n"
            "This does not delete video files, upload jobs, staging files, or recovery evidence."
        )
        if not confirmed:
            return
        with self.queue_lock:
            self.queue_entries = [
                existing for existing in self.queue_entries
                if existing.entry_id != entry.entry_id
            ]
            self.current_queue_entry_id = (
                self.queue_entries[0].entry_id if self.queue_entries else None
            )
        self._persist_queue_entries()
        self._refresh_queue_table()
        if self.current_queue_entry_id:
            self._apply_queue_entry_to_controls(self._find_queue_entry(self.current_queue_entry_id))
        self.log(f"Deleted queue entry: {entry.folder_path}")
        self._log_queue_snapshot("deleting entry")

    def _on_clear_queue(self):
        if not self._queue_editing_allowed():
            return
        confirmed = self.dialog_manager.ask_yes_no(
            "Clear Queue",
            "Clear all queue entries only?\n\n"
            "This does not delete video files, upload jobs, staging files, fingerprints, or recovery evidence."
        )
        if not confirmed:
            return
        with self.queue_lock:
            self.queue_entries = []
            self.current_queue_entry_id = None
        self._persist_queue_entries()
        self._refresh_queue_table()
        self.log("Cleared upload queue configuration")
        self._log_queue_snapshot("clearing queue")

    # -------------------------------------------------------------------------
    # Event Handlers - Control Buttons
    # -------------------------------------------------------------------------

    def _set_watch_controls_stopped(self):
        self.start_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)
        self.force_check_button.config(state=tk.DISABLED)
        self._set_queue_edit_controls_enabled(True)

    def _set_queue_activity(
        self,
        activity,
        status=None,
        next_check=None,
        progress=None,
        progress_mode=None,
        entry_id=None,
        row_status=None,
        force_check_enabled=None,
        activity_file=None,
    ):
        if progress_mode is None and progress is not None:
            progress_mode = "percent"
        if status is not None:
            self.queue_activity_message = status
            if progress_mode == "active":
                self.queue_activity_base_status = status
            self._ui_call(self.status_var.set, status)
        if next_check is not None:
            self._ui_call(self.next_check_var.set, next_check)
        if progress_mode is not None:
            self._ui_call(self._apply_queue_progress_mode, progress_mode, progress)
        if entry_id and row_status:
            self._set_queue_entry_status(entry_id, row_status)
        if force_check_enabled is not None:
            state = tk.NORMAL if force_check_enabled else tk.DISABLED
            self._ui_call(self.force_check_button.config, state=state)

        if progress_mode == "active":
            normalized_activity_file = (
                os.path.normcase(os.path.abspath(activity_file))
                if activity_file
                else None
            )
            activity_key = (activity, entry_id, normalized_activity_file)
            self._ui_call(self._start_queue_activity_elapsed, activity_key)
        elif progress_mode in {"percent", "idle"}:
            self._ui_call(self._stop_queue_activity_elapsed, progress_mode == "percent")

    def _apply_queue_progress_mode(self, mode, progress=None):
        progress_bar = getattr(self, 'progress_bar', None)
        if mode == "active":
            if progress is not None:
                self.progress_var.set(progress)
            if progress_bar:
                progress_bar.config(mode="indeterminate")
                progress_bar.start(80)
            return

        if progress_bar:
            progress_bar.stop()
            progress_bar.config(mode="determinate")
        if progress is not None:
            self.progress_var.set(progress)
        elif mode == "idle":
            self.progress_var.set(0)

    @staticmethod
    def _format_queue_elapsed(seconds):
        seconds = max(0, int(seconds))
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def _start_queue_activity_elapsed(self, activity_key):
        if (
            getattr(self, 'queue_activity_elapsed_enabled', False)
            and getattr(self, 'queue_activity_elapsed_key', None) == activity_key
        ):
            return

        self.queue_activity_elapsed_key = activity_key
        self.queue_activity_started_at = datetime.now()
        self.queue_activity_elapsed_enabled = True
        self.queue_activity_token = getattr(self, 'queue_activity_token', 0) + 1
        self._schedule_queue_activity_elapsed_tick(self.queue_activity_token)

    def _stop_queue_activity_elapsed(self, restore_base_status=False):
        self.queue_activity_elapsed_enabled = False
        self.queue_activity_token = getattr(self, 'queue_activity_token', 0) + 1
        if restore_base_status and getattr(self, 'queue_activity_base_status', None):
            self.status_var.set(self.queue_activity_base_status)

    def _schedule_queue_activity_elapsed_tick(self, token):
        root = getattr(self, 'root', None)
        if not root:
            return

        def tick():
            if (
                token != getattr(self, 'queue_activity_token', None)
                or not getattr(self, 'queue_activity_elapsed_enabled', False)
            ):
                return
            started_at = getattr(self, 'queue_activity_started_at', None)
            base_status = getattr(self, 'queue_activity_base_status', None)
            if started_at and base_status:
                elapsed = (datetime.now() - started_at).total_seconds()
                self.status_var.set(
                    f"{base_status} (waiting {self._format_queue_elapsed(elapsed)})"
                )
            root.after(1000, tick)

        root.after(1000, tick)

    def _queue_is_running(self):
        return self.queue_runtime.is_running()

    def _ensure_queue_entry_for_current_controls(self):
        """
        Keeps one-folder operation working as a one-entry queue.
        """
        if not self.folder_path_var.get():
            return False

        with self.queue_lock:
            selected = self._selected_queue_entry()
            if selected:
                self._sync_selected_queue_entry_from_controls()
                return True

            if not self.queue_entries:
                entry = self._queue_entry_from_current_controls()
                self.queue_entries = [entry]
                self.current_queue_entry_id = entry.entry_id
                self._persist_queue_entries()
                self._refresh_queue_table()
                return True

            self.current_queue_entry_id = self.queue_entries[0].entry_id
            self._apply_queue_entry_to_controls(self.queue_entries[0])
            return True

    def _request_queue_stop(self):
        self.queue_runtime.request_stop()

    def _start_queue_worker(self):
        if self.queue_runtime.is_running():
            return False

        self._set_queue_edit_controls_enabled(False)
        try:
            return self.queue_runtime.start()
        except BaseException:
            if self.queue_runtime.is_running():
                self.start_button.config(state=tk.DISABLED)
                self.stop_button.config(state=tk.DISABLED)
                self.force_check_button.config(state=tk.DISABLED)
                self._set_queue_edit_controls_enabled(False)
            else:
                self._set_watch_controls_stopped()
            self._set_queue_activity(
                "start_failed",
                status="Could not start upload queue",
                next_check="Next check: Not scheduled",
                progress_mode="idle",
                force_check_enabled=False,
            )
            raise

    def _on_queue_runtime_stopped(self):
        """Restore stopped presentation after the matching worker is dead."""
        self._set_queue_activity(
            "stopped",
            status="Stopped",
            next_check="Next check: Not scheduled",
            progress_mode="idle",
            force_check_enabled=False,
        )
        self._set_watch_controls_stopped()
        self.log("Upload queue worker stopped")

    def _build_queue_callbacks(self):
        """
        Builds callback map consumed by `UploadQueueDispatcher`.
        """
        batch_counts = {'success': 0, 'fail': 0, 'skip': 0, 'size': 0}

        def refresh_client():
            self.log("Refreshing YouTube API client (periodic maintenance)...")
            try:
                if self.auth_manager.refresh_youtube_client():
                    self.upload_manager.set_youtube_client(self.auth_manager.youtube)
                    self.log("YouTube API client refreshed successfully")
                else:
                    self.log("Warning: YouTube API client refresh failed")
                    self.log("Continuing with existing connection...")
            except Exception as e:
                self.log(f"Warning: Could not refresh YouTube API client: {str(e)}")
                self.log("Continuing with existing connection...")

        def on_entry_start(entry):
            self.current_queue_entry_id = entry.entry_id
            self._set_queue_activity(
                "checking",
                status=f"Checking queue folder: {entry.folder_path}",
                next_check=f"Queue active: checking {os.path.basename(os.path.normpath(entry.folder_path))}",
                progress_mode="active",
                entry_id=entry.entry_id,
                row_status="Checking",
                force_check_enabled=False,
            )
            self._refresh_upload_summary(entry.folder_path)

        def on_entry_paused(entry, reason):
            self._set_queue_entry_status(entry.entry_id, "Paused", reason)
            self.log(f"Queue entry paused: {entry.folder_path}: {reason}")

        def on_entry_empty(entry):
            self._set_queue_entry_status(entry.entry_id, "Empty")
            self.log(f"No new videos found in queue folder: {entry.folder_path}")
            self._refresh_upload_summary(entry.folder_path)
            if self._notify_when_empty_enabled:
                message = f"Queue folder is empty: {os.path.basename(os.path.normpath(entry.folder_path))}"
                self.notification_manager.show_notification(
                    "YouTube Uploader",
                    message,
                    duration=3,
                    discord_message=self._with_discord_notification_counts(message, entry.folder_path)
                )

        def on_entry_no_ready(entry):
            self._set_queue_entry_status(entry.entry_id, "Waiting for stable files")
            self.log(
                f"Video files are present but none is ready yet in queue folder: {entry.folder_path}"
            )
            self._refresh_upload_summary(entry.folder_path)

        def on_entry_batch_found(entry, total_files):
            batch_counts['size'] = total_files
            self._set_queue_activity(
                "batch_found",
                next_check=f"Queue active: {total_files} file(s) queued",
                progress_mode="active",
                entry_id=entry.entry_id,
                row_status=f"{total_files} file(s)",
                force_check_enabled=False,
            )
            self.log(f"Found {total_files} video(s) to upload in {entry.folder_path}")

        def on_entry_batch_cancelled(entry):
            self._set_queue_entry_status(entry.entry_id, "Stopped")
            self.log("Stop requested - cancelling upload batch")
            self._refresh_upload_summary(entry.folder_path)

        def on_entry_batch_stopped(entry, success_count, total_files):
            self._set_queue_entry_status(entry.entry_id, "Stopped")
            self.log(f"Stop requested - stopped after {success_count} of {total_files} video(s)")
            self._refresh_upload_summary(entry.folder_path)

        def on_file_start(entry, filepath, index, total_files):
            filename = os.path.basename(filepath)
            percent = (index / total_files) * 100 if total_files else 0
            file_number = index + 1
            self._set_queue_activity(
                "uploading",
                status=f"Starting upload {file_number} of {total_files}: {filename}",
                next_check=f"Queue active: uploading {file_number}/{total_files}",
                progress=percent,
                progress_mode="active",
                entry_id=entry.entry_id,
                row_status=f"Uploading {file_number}/{total_files}",
                force_check_enabled=False,
                activity_file=filepath,
            )
            self.log(f"Starting upload {index + 1}/{total_files}: {filename}")

        def on_progress(entry, current_index, total_files, percent):
            self._set_queue_activity("uploading", progress=percent, progress_mode="percent")

        def on_upload_phase(entry, filepath, index, total_files, phase, message=None, job=None):
            filename = os.path.basename(filepath)
            file_number = index + 1
            phase_labels = {
                'staging': ("preparing", "Preparing"),
                'staged': ("verifying", "Verifying snapshot"),
                'uploading': ("uploading media", "Uploading media"),
                'remote_accepted': ("processing", "Processing on YouTube"),
                'processing': ("processing", "Processing on YouTube"),
                'playlist_pending': ("playlist", "Verifying playlist"),
                'archive_pending': ("archiving", "Archiving"),
                'cleanup_pending': ("cleanup", "Cleaning up"),
                'retry_wait': ("paused", "Quota/retry paused"),
                'completed': ("completed", "Uploaded"),
            }
            activity_label, display_label = phase_labels.get(
                phase, (phase.replace('_', ' '), phase.replace('_', ' ').title())
            )
            row_status = (
                f"{display_label} {file_number}/{total_files}"
                if phase != 'completed'
                else "Uploaded"
            )
            self._set_queue_activity(
                activity_label,
                status=f"{display_label} {file_number} of {total_files}: {filename}",
                next_check=f"Queue active: {activity_label} {file_number}/{total_files}",
                progress_mode="idle" if phase == "completed" else "active",
                entry_id=entry.entry_id,
                row_status=row_status,
                force_check_enabled=False,
                activity_file=filepath,
            )

        def on_file_result(entry, success, message, filepath, video_id, outcome):
            from utils.upload_utils import STOP_QUEUE, UploadOutcome, is_skip_outcome

            filename = os.path.basename(filepath)
            is_skip = is_skip_outcome(outcome)

            if success:
                self.log(message)
                self._announced_upload_waits -= {STOP_QUEUE, entry.entry_id}
                batch_counts['success'] += 1
                self._set_queue_entry_status(entry.entry_id, "Uploaded")
                if self._notify_upload_success_enabled:
                    self.notification_manager.show_notification(
                        "Upload Succeeded",
                        f"Successfully uploaded: {filename}",
                        duration=3
                    )
            else:
                if outcome == UploadOutcome.REVIEW_REQUIRED:
                    self.log(f"Needs review: {message}")
                    batch_counts['fail'] += 1
                    self._set_queue_entry_status(entry.entry_id, "Recovery review")
                    self._set_queue_activity(
                        "review_required",
                        status=f"Upload needs review: {filename}",
                        progress_mode="idle",
                    )
                    self._ui_call(self._notify_upload_review_once, filepath, message)
                elif is_skip:
                    self.log(f"Skipped: {message}")
                    batch_counts['skip'] += 1
                    self._set_queue_entry_status(entry.entry_id, "Skipped")
                    self._set_queue_activity("skipped", progress_mode="idle")
                else:
                    self.log(f"Failed: {message}")
                    batch_counts['fail'] += 1
                    self._set_queue_entry_status(entry.entry_id, "Failed")
                    self._set_queue_activity("failed", progress_mode="idle")
                    if self._notify_upload_failed_enabled:
                        self.notification_manager.show_notification(
                            "Upload Failed",
                            f"Failed to upload {filename}: {message}",
                            duration=5
                        )
            self._refresh_upload_summary(entry.folder_path)

        def on_file_error(entry, filepath, error):
            filename = os.path.basename(filepath)
            self.log(f"Error uploading {filename}: {str(error)}")
            batch_counts['fail'] += 1
            self._set_queue_entry_status(entry.entry_id, "Error")
            self._refresh_upload_summary(entry.folder_path)
            if self._notify_upload_failed_enabled:
                self.notification_manager.show_notification(
                    "Upload Error",
                    f"Error uploading {filename}: {str(error)}",
                    duration=5
                )

        def on_quota_exceeded(entry):
            self._set_queue_entry_status(entry.entry_id, "Quota paused")
            self.log("Quota exceeded, stopping queue cycle")
            self._set_queue_activity(
                "quota_paused",
                status="Upload paused until quota/upload limit resets",
                next_check="Queue active: quota/upload limit pause",
                progress_mode="idle",
                force_check_enabled=False,
            )
            self._refresh_upload_summary(entry.folder_path)
            if self._notify_quota_exceeded_enabled:
                message = "YouTube API quota exceeded. Uploads will resume in 24 hours."
                self.notification_manager.show_notification(
                    "Quota Exceeded",
                    message,
                    duration=8,
                    discord_message=self._with_discord_notification_counts(message, entry.folder_path)
                )

        def on_uploads_waiting(entry, stop_scope):
            from utils.upload_utils import STOP_QUEUE

            if stop_scope == STOP_QUEUE:
                wait_key = STOP_QUEUE
                row_status = "Waiting for YouTube"
                reason = "YouTube cannot be reached or the Google sign-in failed"
            else:
                wait_key = entry.entry_id
                row_status = "Waiting for folder"
                reason = f"Folder is unavailable or its drive is full: {entry.folder_path}"
            self._set_queue_entry_status(entry.entry_id, row_status)
            self._set_queue_activity(
                "waiting",
                status=f"{reason}. Uploads will retry automatically.",
                progress_mode="idle",
                force_check_enabled=False,
            )
            # One notice per problem: passes repeat about twice a minute.
            if wait_key not in self._announced_upload_waits:
                self._announced_upload_waits.add(wait_key)
                if self._notify_upload_failed_enabled:
                    self.notification_manager.show_notification(
                        "Uploads Waiting",
                        f"{reason}. Uploads will retry automatically.",
                        duration=5,
                    )

        def on_entry_review(entry, filepath, message):
            self._set_queue_entry_status(entry.entry_id, "Recovery review")
            self.log(f"Upload requires recovery review and was skipped: {os.path.basename(filepath)}")

        def on_entry_complete(entry, result):
            if result.get('success_count', 0) > 0:
                summary = f"Uploaded {result['success_count']} of {result['total_files']} video(s)"
                if result.get('skip_count', 0) > 0 and result.get('fail_count', 0) > 0:
                    summary += f" ({result['skip_count']} skipped, {result['fail_count']} failed)"
                elif result.get('skip_count', 0) > 0:
                    summary += f" ({result['skip_count']} skipped)"
                elif result.get('fail_count', 0) > 0:
                    summary += f" ({result['fail_count']} failed)"
                if self._notify_batch_complete_enabled:
                    self.notification_manager.show_notification(
                        "Batch Complete",
                        summary,
                        duration=5,
                        discord_message=self._with_discord_notification_counts(summary, entry.folder_path)
                    )
            self._set_queue_activity(
                "entry_complete",
                status="Queue cycle complete",
                progress_mode="idle",
                force_check_enabled=False,
            )
            self._refresh_upload_summary(entry.folder_path)

        return {
            'refresh_client': refresh_client,
            'on_entry_start': on_entry_start,
            'on_entry_paused': on_entry_paused,
            'on_entry_empty': on_entry_empty,
            'on_entry_no_ready': on_entry_no_ready,
            'on_entry_batch_found': on_entry_batch_found,
            'on_entry_batch_cancelled': on_entry_batch_cancelled,
            'on_entry_batch_stopped': on_entry_batch_stopped,
            'on_file_start': on_file_start,
            'on_progress': on_progress,
            'on_upload_phase': on_upload_phase,
            'on_file_result': on_file_result,
            'on_file_error': on_file_error,
            'on_quota_exceeded': on_quota_exceeded,
            'on_uploads_waiting': on_uploads_waiting,
            'on_entry_review': on_entry_review,
            'on_entry_complete': on_entry_complete,
        }

    def _on_start_watching(self):
        """
        Handler for Start Watching button.

        Starts the background worker thread that monitors the watch folder.
        """
        if self._queue_is_running():
            self.log("Start ignored; upload queue worker is still active or stopping")
            return

        if getattr(self, 'playlist_sort_active', False):
            self.dialog_manager.show_warning(
                "Playlist Sort Active",
                "Stop the playlist sort before starting the upload queue.",
            )
            return

        # Validate folder is selected
        if not self.folder_path_var.get():
            self.dialog_manager.show_error("Error", config.ERROR_NO_WATCH_FOLDER)
            return
        if not self._ensure_queue_entry_for_current_controls():
            self.dialog_manager.show_error("Error", config.ERROR_NO_WATCH_FOLDER)
            return

        # Update button states
        self.start_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.NORMAL)
        self.force_check_button.config(state=tk.NORMAL)

        self._set_queue_activity("starting", status="Watching queue...")
        if not self._start_queue_worker():
            return

        self.log("Started watching upload queue")
        self._log_queue_snapshot("starting queue watch")
        self._refresh_upload_summary()

    def _on_stop_watching(self):
        """
        Handler for Stop button.

        Signals the worker thread to stop. Completion restores stopped controls.
        """
        self._request_queue_stop()
        self.start_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.DISABLED)
        self.force_check_button.config(state=tk.DISABLED)
        self._set_queue_edit_controls_enabled(False)
        self._set_queue_activity(
            "stopping",
            status="Stopping upload queue safely...",
            next_check="Next check: stopping",
            progress_mode="idle",
            force_check_enabled=False,
        )
        self.log("Upload queue stop requested; waiting for worker completion")

    def _on_force_check(self):
        """
        Wakes the queue and deliberately overrides the app's local cooldown.

        This is an explicit user action for cases where the conservative local
        cooldown may outlast YouTube's actual quota or transient limit window.
        It may start a real upload attempt from any enabled queue entry. A force
        check is ignored while a queue pass is already active.
        """
        if not self.queue_runtime.request_force_check():
            message = getattr(
                self,
                'queue_activity_message',
                'Queue is already active.',
            )
            self.status_var.set(message)
            self.log(f"Force check ignored; {message}")
            return

        self.log("Force check triggered by user")
        self._log_queue_snapshot("force check")
        self._refresh_upload_summary()
