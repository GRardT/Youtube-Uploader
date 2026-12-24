# =============================================================================
# preferences_panel.py - Saved preferences and automation settings
# =============================================================================
# Purpose: Restores saved preferences into the main-window controls, saves
#          individual preference changes, and handles the automation,
#          Windows-startup, toast, and Discord webhook settings.
#
# `PreferencesPanelMixin` is mixed into `YouTubeUploaderGUI`; its methods read
# and write state on the GUI instance and run on the Tk main thread. Worker
# threads read the thread-neutral preference mirrors these handlers update.
# =============================================================================

import config


class PreferencesPanelMixin:
    """Preference load/save and automation and notification setting handlers."""

    # -------------------------------------------------------------------------
    # Preference Management
    # -------------------------------------------------------------------------

    def _load_preferences(self):
        """
        Loads user preferences from state_manager and applies them to GUI.

        This restores the last-used settings including:
        - Watch folder path
        - Privacy setting
        - Playlist selection
        - Video category
        - All automation flags
        """
        prefs = self.state_manager.get_all_preferences()

        # Apply UI preferences
        if prefs.get('last_watch_folder'):
            self.folder_path_var.set(prefs['last_watch_folder'])

        if prefs.get('privacy_setting'):
            self.privacy_var.set(prefs['privacy_setting'])
            self.upload_manager.set_privacy(prefs['privacy_setting'])

        if prefs.get('playlist_title'):
            saved_label = prefs['playlist_title']
            playlist_id = self.auth_manager.get_playlist_id(saved_label)
            label = (
                self._playlist_label_for_id(playlist_id)
                if playlist_id else None
            )
            self.playlist_var.set(label or (saved_label if playlist_id else "No Playlist"))
            self.upload_manager.set_playlist(playlist_id)
            if not playlist_id and saved_label != "No Playlist":
                self.log(
                    f"Saved playlist selection is unavailable or ambiguous: {saved_label}"
                )

        if prefs.get('last_watch_folder'):
            self._apply_remembered_playlist_for_folder(prefs['last_watch_folder'])

        if prefs.get('video_category'):
            self.category_var.set(prefs['video_category'])
            self.upload_manager.set_category(prefs['video_category'])

        # Apply automation preferences
        self.autonomous_mode_var.set(prefs.get('autonomous_mode', config.DEFAULT_AUTONOMOUS_MODE))
        self.auto_start_watching_var.set(prefs.get('auto_start_watching', config.DEFAULT_AUTO_START_WATCHING))
        self.start_minimized_var.set(prefs.get('start_minimized', config.DEFAULT_START_MINIMIZED))
        notify_when_empty = prefs.get(
            'notify_when_empty', config.DEFAULT_NOTIFY_WHEN_EMPTY
        )
        self.notify_when_empty_var.set(notify_when_empty)
        self._notify_when_empty_enabled = bool(notify_when_empty)
        self.start_with_windows_var.set(prefs.get('start_with_windows', False))

        # Apply toast notification preferences
        notify_upload_success = prefs.get(
            'notify_upload_success', config.DEFAULT_NOTIFY_UPLOAD_SUCCESS
        )
        notify_upload_failed = prefs.get(
            'notify_upload_failed', config.DEFAULT_NOTIFY_UPLOAD_FAILED
        )
        notify_quota_exceeded = prefs.get(
            'notify_quota_exceeded', config.DEFAULT_NOTIFY_QUOTA_EXCEEDED
        )
        notify_batch_complete = prefs.get(
            'notify_batch_complete', config.DEFAULT_NOTIFY_BATCH_COMPLETE
        )
        self.notify_upload_success_var.set(notify_upload_success)
        self.notify_upload_failed_var.set(notify_upload_failed)
        self.notify_quota_exceeded_var.set(notify_quota_exceeded)
        self.notify_batch_complete_var.set(notify_batch_complete)
        self._notify_upload_success_enabled = bool(notify_upload_success)
        self._notify_upload_failed_enabled = bool(notify_upload_failed)
        self._notify_quota_exceeded_enabled = bool(notify_quota_exceeded)
        self._notify_batch_complete_enabled = bool(notify_batch_complete)
        discord_webhook_url = prefs.get('discord_webhook_url', config.DEFAULT_DISCORD_WEBHOOK_URL)
        self.discord_webhook_url_var.set(discord_webhook_url)
        self.notification_manager.set_discord_webhook_url(discord_webhook_url)

        self.log("User preferences loaded successfully")
        self._load_queue_preferences(prefs)
        self._refresh_upload_summary()

    def _save_preference(self, key, value):
        """
        Saves a single preference to persistent storage.

        Args:
            key (str): Preference key
            value: Preference value (str, bool, etc.)
        """
        try:
            self.state_manager.set_preference(key, value)
        except Exception as e:
            self.log(f"Warning: Could not save preference '{key}': {str(e)}")

    def _apply_automation_preferences(self):
        """
        Applies automation preferences after GUI is fully loaded.

        This handles:
        - Auto-starting folder watching
        - Minimizing to tray on startup
        - Autonomous mode (combines both above)
        """
        # Autonomous mode overrides individual settings
        if self.autonomous_mode_var.get():
            self.auto_start_watching_var.set(True)
            self.start_minimized_var.set(True)

        # Auto-start watching if enabled
        if self.auto_start_watching_var.get():
            # Need to wait for GUI to be fully rendered
            self.root.after(100, self._auto_start_watching)

        # Minimize to tray if enabled
        if self.start_minimized_var.get():
            self.root.after(200, self.window_manager.minimize_to_tray)

    def _auto_start_watching(self):
        """
        Helper method to auto-start watching after GUI is loaded.
        """
        if self.folder_path_var.get():
            self.log("Auto-starting folder watch (automation preference)")
            self._on_start_watching()
        else:
            self.log("Auto-start disabled: No watch folder configured")

    # -------------------------------------------------------------------------
    # Automation Preference Handlers
    # -------------------------------------------------------------------------

    def _on_autonomous_mode_changed(self):
        """
        Handler for autonomous mode checkbox.

        When enabled, automatically enables auto-start and start-minimized.
        """
        autonomous = self.autonomous_mode_var.get()
        self._save_preference('autonomous_mode', autonomous)

        if autonomous:
            # Enable dependent settings
            self.auto_start_watching_var.set(True)
            self.start_minimized_var.set(True)
            self._save_preference('auto_start_watching', True)
            self._save_preference('start_minimized', True)
            self.log("Autonomous mode enabled (auto-start + minimized startup)")
        else:
            self.log("Autonomous mode disabled")

    def _on_auto_start_watching_changed(self):
        """Handler for auto-start watching checkbox."""
        auto_start = self.auto_start_watching_var.get()
        self._save_preference('auto_start_watching', auto_start)

        if auto_start:
            self.log("Auto-start watching enabled (will start monitoring on app launch)")
        else:
            self.log("Auto-start watching disabled")
            # Disable autonomous mode if auto-start is disabled
            if self.autonomous_mode_var.get():
                self.autonomous_mode_var.set(False)
                self._save_preference('autonomous_mode', False)

    def _on_start_minimized_changed(self):
        """Handler for start minimized checkbox."""
        start_minimized = self.start_minimized_var.get()
        self._save_preference('start_minimized', start_minimized)

        if start_minimized:
            self.log("Start minimized enabled (app will start in system tray)")
        else:
            self.log("Start minimized disabled")
            # Disable autonomous mode if start minimized is disabled
            if self.autonomous_mode_var.get():
                self.autonomous_mode_var.set(False)
                self._save_preference('autonomous_mode', False)

    def _on_notify_when_empty_changed(self):
        """Handler for notify when empty checkbox."""
        notify = self.notify_when_empty_var.get()
        self._notify_when_empty_enabled = bool(notify)
        self._save_preference('notify_when_empty', notify)

        if notify:
            if self.notification_manager.is_available():
                self.log("Empty folder notifications enabled")
            else:
                self.log("Notifications enabled (but win11toast library not available)")
                self.dialog_manager.show_warning(
                    "Feature Unavailable",
                    "Windows notifications require the 'win11toast' package.\n\n"
                    "Install with: pip install win11toast"
                )
        else:
            self.log("Empty folder notifications disabled")

    def _on_start_with_windows_changed(self):
        """
        Handler for start with Windows checkbox.

        Creates or removes a shortcut in the Windows startup folder.
        """
        start_with_windows = self.start_with_windows_var.get()
        self._save_preference('start_with_windows', start_with_windows)

        if not self.windows_integration.is_startup_available():
            self.dialog_manager.show_error(
                "Feature Unavailable",
                "Windows startup integration requires:\n"
                "- pywin32 package\n"
                "- winshell package\n\n"
                "Install with: pip install pywin32 winshell"
            )
            self.start_with_windows_var.set(False)
            return

        try:
            if start_with_windows:
                self.windows_integration.add_to_startup()
                self.log("Added to Windows startup (will launch on boot)")
                self.dialog_manager.show_info(
                    "Startup Configured",
                    f"{config.APP_NAME} will now start automatically when Windows boots.\n\n"
                    "Note: Restart your computer for this to take effect."
                )
            else:
                self.windows_integration.remove_from_startup()
                self.log("Removed from Windows startup")
        except Exception as e:
            self.log(f"Error configuring Windows startup: {str(e)}")
            self.dialog_manager.show_error(
                "Startup Configuration Failed",
                f"Could not configure Windows startup:\n\n{str(e)}"
            )
            # Revert checkbox state
            self.start_with_windows_var.set(not start_with_windows)

    def _on_notify_upload_success_changed(self):
        """Handler for upload success notification checkbox."""
        notify = self.notify_upload_success_var.get()
        self._notify_upload_success_enabled = bool(notify)
        self._save_preference('notify_upload_success', notify)
        self.log(f"Upload success notifications {'enabled' if notify else 'disabled'}")

    def _on_notify_upload_failed_changed(self):
        """Handler for upload failed notification checkbox."""
        notify = self.notify_upload_failed_var.get()
        self._notify_upload_failed_enabled = bool(notify)
        self._save_preference('notify_upload_failed', notify)
        self.log(f"Upload failed notifications {'enabled' if notify else 'disabled'}")

    def _on_notify_quota_exceeded_changed(self):
        """Handler for quota exceeded notification checkbox."""
        notify = self.notify_quota_exceeded_var.get()
        self._notify_quota_exceeded_enabled = bool(notify)
        self._save_preference('notify_quota_exceeded', notify)
        self.log(f"Quota exceeded notifications {'enabled' if notify else 'disabled'}")

    def _on_notify_batch_complete_changed(self):
        """Handler for batch complete notification checkbox."""
        notify = self.notify_batch_complete_var.get()
        self._notify_batch_complete_enabled = bool(notify)
        self._save_preference('notify_batch_complete', notify)
        self.log(f"Batch complete notifications {'enabled' if notify else 'disabled'}")

    def _on_discord_webhook_url_changed(self, event=None):
        """Handler for Discord webhook URL changes."""
        webhook_url = self.discord_webhook_url_var.get().strip()
        if webhook_url != self.discord_webhook_url_var.get():
            self.discord_webhook_url_var.set(webhook_url)

        self._save_preference('discord_webhook_url', webhook_url)
        self.notification_manager.set_discord_webhook_url(webhook_url)

        if webhook_url:
            self.log("Discord webhook notifications enabled")
        else:
            self.log("Discord webhook notifications disabled")
