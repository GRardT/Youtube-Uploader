# =============================================================================
# layout.py - Main-window widget construction
# =============================================================================
# Purpose: Creates the main window's frames, controls, tooltips, log view,
#          and status bar, and binds each control to its GUI handler.
#
# `MainWindowLayoutMixin` is mixed into `YouTubeUploaderGUI`; it stores
# widgets and Tk variables on the GUI instance and runs on the Tk main thread.
# =============================================================================

import tkinter as tk
from tkinter import ttk

import config
from gui_components import TooltipHelper


create_tooltip = TooltipHelper.create_tooltip


class MainWindowLayoutMixin:
    """Builds the main-window widgets and binds them to GUI handlers."""

    # -------------------------------------------------------------------------
    # GUI Component Setup
    # -------------------------------------------------------------------------
    
    def _setup_gui_components(self):
        """
        Creates all GUI widgets and layouts.

        Layout structure:
        - Watch folder selection (top)
        - Privacy, playlist, and category dropdowns
        - Upload queue table and entry buttons
        - Automation Settings panel (collapsible)
        - Next check time, upload summary, and progress bar
        - Control buttons (start/stop/force check/upload file/recovery/exit)
        - Log text area (main body)
        - Status bar (bottom)

        All controls include tooltips for user guidance.
        """
        self._build_watch_folder_row()
        self._build_privacy_row()
        self._build_playlist_row()
        self._build_category_row()
        self._build_upload_queue_panel()
        self._build_automation_settings()
        self._build_next_check_row()
        self._build_upload_summary_row()
        self._build_progress_row()
        self._build_control_buttons()
        self._build_log_view()
        self._build_status_bar()

    def _build_watch_folder_row(self):
        """Watch folder entry and Browse button."""
        folder_frame = ttk.Frame(self.root)
        folder_frame.pack(fill=tk.X, padx=5, pady=5)

        folder_label = ttk.Label(folder_frame, text="Watch Folder:")
        folder_label.pack(side=tk.LEFT)
        create_tooltip(folder_label, "The folder to monitor for new videos to upload")

        self.folder_path_var = tk.StringVar()
        self.folder_entry = ttk.Entry(
            folder_frame,
            textvariable=self.folder_path_var
        )
        self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        create_tooltip(self.folder_entry, "Path to the folder being monitored\nNew videos added here will be uploaded automatically")

        self.browse_button = ttk.Button(
            folder_frame,
            text="Browse",
            command=self._on_browse_folder
        )
        self.browse_button.pack(side=tk.LEFT)
        create_tooltip(self.browse_button, "Click to select a folder to watch for new videos")

    def _build_privacy_row(self):
        """Privacy dropdown."""
        privacy_frame = ttk.Frame(self.root)
        privacy_frame.pack(fill=tk.X, padx=5, pady=5)

        privacy_label = ttk.Label(privacy_frame, text="Privacy Setting:")
        privacy_label.pack(side=tk.LEFT)
        create_tooltip(privacy_label, "Who can see your uploaded videos")

        self.privacy_var = tk.StringVar(value=config.DEFAULT_PRIVACY_SETTING)
        self.privacy_combo = ttk.Combobox(
            privacy_frame,
            textvariable=self.privacy_var,
            values=config.PRIVACY_SETTINGS,
            state="readonly",
            width=15
        )
        self.privacy_combo.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.privacy_combo,
            "Private: Only you can see\n"
            "Unlisted: Anyone with the link can see\n"
            "Public: Anyone can find and watch"
        )

        # Bind to update upload_manager when changed
        self.privacy_combo.bind('<<ComboboxSelected>>', self._on_privacy_changed)

    def _build_playlist_row(self):
        """Playlist dropdown and playlist action buttons."""
        playlist_frame = ttk.Frame(self.root)
        playlist_frame.pack(fill=tk.X, padx=5, pady=5)

        playlist_label = ttk.Label(playlist_frame, text="Playlist:")
        playlist_label.pack(side=tk.LEFT)
        create_tooltip(playlist_label, "Automatically add uploaded videos to this playlist")

        self.playlist_var = tk.StringVar(value="No Playlist")
        self.playlist_combo = ttk.Combobox(
            playlist_frame,
            textvariable=self.playlist_var,
            values=["No Playlist"],  # Will be populated after auth
            state="readonly",
            width=25
        )
        self.playlist_combo.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.playlist_combo,
            "Select a playlist to automatically add videos after upload\n"
            "Choose 'No Playlist' to skip playlist addition"
        )

        # Bind to update upload_manager when changed
        self.playlist_combo.bind('<<ComboboxSelected>>', self._on_playlist_changed)
        self.playlist_combo.bind('<KeyPress>', self._on_playlist_keypress)
        self.playlist_combo.bind('<Return>', self._on_playlist_confirmed)
        self.root.bind_all('<KeyPress>', self._on_global_playlist_keypress, add='+')
        self.root.bind_all('<Return>', self._on_global_playlist_confirmed, add='+')

        # Refresh Playlists button
        self.refresh_playlists_button = ttk.Button(
            playlist_frame,
            text="Refresh Playlists",
            command=self._on_refresh_playlists
        )
        self.refresh_playlists_button.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.refresh_playlists_button,
            "Fetch the latest YouTube playlists without restarting the app"
        )

        # Match Folder button
        self.match_folder_button = ttk.Button(
            playlist_frame,
            text="Match Folder",
            command=self._on_match_folder_playlist
        )
        self.match_folder_button.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.match_folder_button,
            "Select a playlist whose title exactly matches the watch folder name"
        )

        # Create Playlist button
        self.create_playlist_button = ttk.Button(
            playlist_frame,
            text="Create Playlist",
            command=self._on_create_playlist_from_folder
        )
        self.create_playlist_button.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.create_playlist_button,
            "Create a YouTube playlist using the watch folder name"
        )

        # Sort Playlist button
        self.sort_playlist_button = ttk.Button(
            playlist_frame,
            text="Sort Playlist",
            command=self._on_sort_playlist
        )
        self.sort_playlist_button.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.sort_playlist_button,
            "Sort the selected playlist alphabetically by video title\n"
            "Useful for date-based filenames (e.g., 2025-01-15_clip.mp4)\n"
            "Note: Uses YouTube API quota"
        )

    def _build_category_row(self):
        """Category dropdown."""
        category_frame = ttk.Frame(self.root)
        category_frame.pack(fill=tk.X, padx=5, pady=5)

        category_label = ttk.Label(category_frame, text="Video Category:")
        category_label.pack(side=tk.LEFT)
        create_tooltip(category_label, "YouTube category for uploaded videos")

        self.category_var = tk.StringVar(value=config.DEFAULT_VIDEO_CATEGORY)
        self.category_combo = ttk.Combobox(
            category_frame,
            textvariable=self.category_var,
            values=list(config.VIDEO_CATEGORIES.keys()),
            state="readonly",
            width=20
        )
        self.category_combo.pack(side=tk.LEFT, padx=5)
        create_tooltip(
            self.category_combo,
            "Choose the YouTube category that best fits your videos\n"
            "This helps YouTube recommend your videos to the right audience"
        )

        # Bind to update upload_manager when changed
        self.category_combo.bind('<<ComboboxSelected>>', self._on_category_changed)

    def _build_upload_queue_panel(self):
        """Upload queue table and queue entry buttons."""
        queue_frame = ttk.LabelFrame(self.root, text="Upload Queue")
        queue_frame.pack(fill=tk.X, padx=5, pady=5)
        create_tooltip(
            queue_frame,
            "Optional sequential queue of watch folders and target upload settings"
        )

        queue_columns = ('enabled', 'folder', 'playlist', 'privacy', 'category', 'status')
        self.queue_tree = ttk.Treeview(
            queue_frame,
            columns=queue_columns,
            show='headings',
            height=4,
            selectmode='browse'
        )
        self.queue_tree.heading('enabled', text='On')
        self.queue_tree.heading('folder', text='Folder')
        self.queue_tree.heading('playlist', text='Playlist')
        self.queue_tree.heading('privacy', text='Privacy')
        self.queue_tree.heading('category', text='Category')
        self.queue_tree.heading('status', text='Status')
        self.queue_tree.column('enabled', width=38, stretch=False)
        self.queue_tree.column('folder', width=285)
        self.queue_tree.column('playlist', width=155)
        self.queue_tree.column('privacy', width=70, stretch=False)
        self.queue_tree.column('category', width=100, stretch=False)
        self.queue_tree.column('status', width=160)
        self.queue_tree.pack(fill=tk.X, padx=5, pady=(5, 2))
        self.queue_tree.bind('<<TreeviewSelect>>', self._on_queue_selection_changed)
        create_tooltip(
            self.queue_tree,
            "Select a row to edit it with the folder, playlist, privacy, and category controls above"
        )

        queue_buttons_frame = ttk.Frame(queue_frame)
        queue_buttons_frame.pack(fill=tk.X, padx=5, pady=(0, 5))

        self.queue_add_button = ttk.Button(
            queue_buttons_frame,
            text="Add Entry",
            command=self._on_add_queue_entry
        )
        self.queue_add_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.queue_add_button,
            "Add the current folder/settings as a new queue entry"
        )

        self.queue_save_button = ttk.Button(
            queue_buttons_frame,
            text="Save Selected",
            command=self._on_save_selected_queue_entry
        )
        self.queue_save_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.queue_save_button,
            "Save the current folder/settings to the selected queue entry"
        )

        self.queue_toggle_button = ttk.Button(
            queue_buttons_frame,
            text="Enable / Disable",
            command=self._on_toggle_queue_entry
        )
        self.queue_toggle_button.pack(side=tk.LEFT, padx=2)

        self.queue_up_button = ttk.Button(
            queue_buttons_frame,
            text="Move Up",
            command=lambda: self._move_selected_queue_entry(-1)
        )
        self.queue_up_button.pack(side=tk.LEFT, padx=2)

        self.queue_down_button = ttk.Button(
            queue_buttons_frame,
            text="Move Down",
            command=lambda: self._move_selected_queue_entry(1)
        )
        self.queue_down_button.pack(side=tk.LEFT, padx=2)

        self.queue_delete_button = ttk.Button(
            queue_buttons_frame,
            text="Delete Entry",
            command=self._on_delete_queue_entry
        )
        self.queue_delete_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.queue_delete_button,
            "Remove only this queue entry. Upload jobs, files, staging, and recovery evidence are preserved."
        )

        self.queue_clear_button = ttk.Button(
            queue_buttons_frame,
            text="Clear Queue",
            command=self._on_clear_queue
        )
        self.queue_clear_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.queue_clear_button,
            "Remove only queue configuration. This does not delete video files or recovery state."
        )

    def _build_automation_settings(self):
        """Automation, Windows integration, and notification settings."""
        automation_frame = ttk.LabelFrame(self.root, text="⚙ Automation Settings")
        automation_frame.pack(fill=tk.X, padx=5, pady=5)
        create_tooltip(automation_frame, "Configure automatic behavior and Windows integration")

        # Use grid layout with 3 columns for better organization
        # Column 0: Automation controls
        # Column 1: Windows integration
        # Column 2: Toast notifications

        # Autonomous mode checkbox
        self.autonomous_mode_var = tk.BooleanVar(value=config.DEFAULT_AUTONOMOUS_MODE)
        autonomous_check = ttk.Checkbutton(
            automation_frame,
            text="Autonomous Mode (set and forget)",
            variable=self.autonomous_mode_var,
            command=self._on_autonomous_mode_changed
        )
        autonomous_check.grid(row=0, column=0, sticky=tk.W, padx=5, pady=2)
        create_tooltip(
            autonomous_check,
            "Enable fully autonomous operation:\n"
            "- Auto-start watching on app launch\n"
            "- Start minimized to tray\n"
            "- No manual intervention required"
        )

        # Auto-start watching checkbox
        self.auto_start_watching_var = tk.BooleanVar(value=config.DEFAULT_AUTO_START_WATCHING)
        auto_start_check = ttk.Checkbutton(
            automation_frame,
            text="Auto-start watching on launch",
            variable=self.auto_start_watching_var,
            command=self._on_auto_start_watching_changed
        )
        auto_start_check.grid(row=1, column=0, sticky=tk.W, padx=5, pady=2)
        create_tooltip(
            auto_start_check,
            "Automatically begin monitoring the watch folder when app starts\n"
            "No need to click 'Start Watching' button manually"
        )

        # Start minimized checkbox
        self.start_minimized_var = tk.BooleanVar(value=config.DEFAULT_START_MINIMIZED)
        start_minimized_check = ttk.Checkbutton(
            automation_frame,
            text="Start minimized to tray",
            variable=self.start_minimized_var,
            command=self._on_start_minimized_changed
        )
        start_minimized_check.grid(row=2, column=0, sticky=tk.W, padx=5, pady=2)
        create_tooltip(
            start_minimized_check,
            "Start the app minimized to system tray instead of showing window\n"
            "Useful for running silently in the background"
        )

        # Notify when empty checkbox
        self.notify_when_empty_var = tk.BooleanVar(value=config.DEFAULT_NOTIFY_WHEN_EMPTY)
        notify_empty_check = ttk.Checkbutton(
            automation_frame,
            text="Notify when folder is empty",
            variable=self.notify_when_empty_var,
            command=self._on_notify_when_empty_changed
        )
        notify_empty_check.grid(row=0, column=1, sticky=tk.W, padx=5, pady=2)
        create_tooltip(
            notify_empty_check,
            "Show Windows notification when all videos have been uploaded\n"
            "Lets you know when you can add more videos"
        )

        # Start with Windows checkbox
        self.start_with_windows_var = tk.BooleanVar(value=False)
        start_with_windows_check = ttk.Checkbutton(
            automation_frame,
            text="Start with Windows",
            variable=self.start_with_windows_var,
            command=self._on_start_with_windows_changed
        )
        start_with_windows_check.grid(row=1, column=1, sticky=tk.W, padx=5, pady=2)
        create_tooltip(
            start_with_windows_check,
            "Add YouTube Uploader to Windows startup folder\n"
            "App will launch automatically when Windows starts\n"
            "(Requires restart to take effect)"
        )

        if not self.windows_integration.is_startup_available():
            start_with_windows_check.config(state=tk.DISABLED)
            create_tooltip(
                start_with_windows_check,
                "Windows startup integration not available\n"
                "(Requires pywin32 and winshell packages)"
            )

        # ===================
        # Toast Notifications Column
        # ===================
        # Add a separator label for clarity
        toast_label = ttk.Label(automation_frame, text="📢 Toast Notifications:", font=("Arial", 9, "bold"))
        toast_label.grid(row=0, column=2, sticky=tk.W, padx=(15, 5), pady=(2, 0))
        create_tooltip(toast_label, "Configure which events trigger Windows notifications")

        # Notify upload success
        self.notify_upload_success_var = tk.BooleanVar(value=config.DEFAULT_NOTIFY_UPLOAD_SUCCESS)
        notify_success_check = ttk.Checkbutton(
            automation_frame,
            text="Upload succeeded",
            variable=self.notify_upload_success_var,
            command=self._on_notify_upload_success_changed
        )
        notify_success_check.grid(row=1, column=2, sticky=tk.W, padx=(15, 5), pady=2)
        create_tooltip(
            notify_success_check,
            "Show notification when a video uploads successfully\n"
            "Good for monitoring progress when minimized"
        )

        # Notify upload failed
        self.notify_upload_failed_var = tk.BooleanVar(value=config.DEFAULT_NOTIFY_UPLOAD_FAILED)
        notify_failed_check = ttk.Checkbutton(
            automation_frame,
            text="Upload failed",
            variable=self.notify_upload_failed_var,
            command=self._on_notify_upload_failed_changed
        )
        notify_failed_check.grid(row=2, column=2, sticky=tk.W, padx=(15, 5), pady=2)
        create_tooltip(
            notify_failed_check,
            "Show notification when a video upload fails\n"
            "Alerts you to errors that need attention"
        )

        # Notify quota exceeded
        self.notify_quota_exceeded_var = tk.BooleanVar(value=config.DEFAULT_NOTIFY_QUOTA_EXCEEDED)
        notify_quota_check = ttk.Checkbutton(
            automation_frame,
            text="Quota exceeded",
            variable=self.notify_quota_exceeded_var,
            command=self._on_notify_quota_exceeded_changed
        )
        notify_quota_check.grid(row=3, column=2, sticky=tk.W, padx=(15, 5), pady=2)
        create_tooltip(
            notify_quota_check,
            "Show notification when YouTube API quota is exceeded\n"
            "Lets you know uploads will resume in 24 hours"
        )

        # Notify batch complete
        self.notify_batch_complete_var = tk.BooleanVar(value=config.DEFAULT_NOTIFY_BATCH_COMPLETE)
        notify_batch_check = ttk.Checkbutton(
            automation_frame,
            text="Batch complete",
            variable=self.notify_batch_complete_var,
            command=self._on_notify_batch_complete_changed
        )
        notify_batch_check.grid(row=4, column=2, sticky=tk.W, padx=(15, 5), pady=2)
        create_tooltip(
            notify_batch_check,
            "Show notification when all videos in batch are uploaded\n"
            "Useful for knowing when a large batch finishes"
        )

        # Discord webhook URL
        discord_webhook_label = ttk.Label(
            automation_frame,
            text="Discord webhook URL:"
        )
        discord_webhook_label.grid(row=5, column=2, sticky=tk.W, padx=(15, 5), pady=(8, 2))
        create_tooltip(
            discord_webhook_label,
            "Optional Discord webhook URL\n"
            "Enabled desktop notifications will also be sent to this webhook"
        )

        self.discord_webhook_url_var = tk.StringVar(value=config.DEFAULT_DISCORD_WEBHOOK_URL)
        discord_webhook_entry = ttk.Entry(
            automation_frame,
            textvariable=self.discord_webhook_url_var,
            width=42
        )
        discord_webhook_entry.grid(row=6, column=2, sticky=tk.W, padx=(15, 5), pady=2)
        discord_webhook_entry.bind('<FocusOut>', self._on_discord_webhook_url_changed)
        discord_webhook_entry.bind('<Return>', self._on_discord_webhook_url_changed)
        create_tooltip(
            discord_webhook_entry,
            "Paste a Discord channel webhook URL here\n"
            "Leave blank to disable Discord notifications"
        )

        # Disable toast checkboxes if win11toast not available
        if not self.notification_manager.is_available():
            for checkbox in [notify_success_check, notify_failed_check, notify_quota_check, notify_batch_check]:
                checkbox.config(state=tk.DISABLED)

    def _build_next_check_row(self):
        """Next-check status line."""
        next_check_frame = ttk.Frame(self.root)
        next_check_frame.pack(fill=tk.X, padx=5, pady=5)

        self.next_check_var = tk.StringVar(value="Next check: Not scheduled")
        next_check_label = ttk.Label(
            next_check_frame,
            textvariable=self.next_check_var
        )
        next_check_label.pack(side=tk.LEFT)
        create_tooltip(next_check_label, "When the app will next check the watch folder for new videos")

    def _build_upload_summary_row(self):
        """Upload count summary line."""
        upload_summary_frame = ttk.Frame(self.root)
        upload_summary_frame.pack(fill=tk.X, padx=5, pady=(0, 5))

        self.upload_summary_var = tk.StringVar(
            value=(
                "Uploaded today (since midnight): 0 | "
                "Since uploads resumed: — | Remaining in folder: 0"
            )
        )
        upload_summary_label = ttk.Label(
            upload_summary_frame,
            textvariable=self.upload_summary_var
        )
        upload_summary_label.pack(side=tk.LEFT)
        create_tooltip(
            upload_summary_label,
            "Today uses local midnight. Since uploads resumed starts with the "
            "first successful upload after a confirmed YouTube upload-limit stop."
        )

    def _build_progress_row(self):
        """Upload progress bar."""
        progress_frame = ttk.Frame(self.root)
        progress_frame.pack(fill=tk.X, padx=5, pady=5)

        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(
            progress_frame,
            variable=self.progress_var,
            maximum=100
        )
        self.progress_bar.pack(fill=tk.X)
        create_tooltip(self.progress_bar, "Upload progress for current video or batch")

    def _build_control_buttons(self):
        """Start/stop, Force Check, upload, recovery, and exit buttons."""
        button_frame = ttk.Frame(self.root)
        button_frame.pack(fill=tk.X, padx=5, pady=5)

        self.start_button = ttk.Button(
            button_frame,
            text="Start Watching",
            command=self._on_start_watching
        )
        self.start_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.start_button,
            "Begin monitoring the watch folder for new videos\n"
            "App will automatically upload any videos found"
        )

        self.stop_button = ttk.Button(
            button_frame,
            text="Stop",
            command=self._on_stop_watching,
            state=tk.DISABLED
        )
        self.stop_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.stop_button,
            "Stop monitoring the watch folder\n"
            "The active upload or processing check will pause safely and resume on a later queue run"
        )

        self.force_check_button = ttk.Button(
            button_frame,
            text="Force Check Now",
            command=self._on_force_check,
            state=tk.DISABLED
        )
        self.force_check_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.force_check_button,
            "Immediately check all enabled queue entries\n"
            "Deliberately bypasses the app's local quota cooldown and may start an upload"
        )

        self.upload_file_button = ttk.Button(
            button_frame,
            text="Upload File...",
            command=self._on_upload_single_file
        )
        self.upload_file_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.upload_file_button,
            "Upload a single video file without watching a folder\n"
            "Useful for one-off uploads"
        )

        self.recovery_button = ttk.Button(
            button_frame,
            text="Recovery...",
            command=self._on_open_recovery,
        )
        self.recovery_button.pack(side=tk.LEFT, padx=2)
        create_tooltip(
            self.recovery_button,
            "Review uploads that were stopped because their remote or local state could not be proven",
        )

        # Add some spacing before Exit button
        ttk.Frame(button_frame, width=20).pack(side=tk.LEFT)

        self.exit_button = ttk.Button(
            button_frame,
            text="Exit",
            command=self._on_exit_button
        )
        self.exit_button.pack(side=tk.RIGHT, padx=2)
        create_tooltip(
            self.exit_button,
            "Exit the application completely\n"
            "All uploads will stop and app will close"
        )

    def _build_log_view(self):
        """Scrolling log view."""
        log_frame = ttk.Frame(self.root)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        # Create scrollbar
        scrollbar = ttk.Scrollbar(log_frame)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Create text widget
        self.log_text = tk.Text(
            log_frame,
            height=config.GUI_LOG_HEIGHT,
            yscrollcommand=scrollbar.set
        )
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        create_tooltip(self.log_text, "Activity log showing all app operations and status messages")

        scrollbar.config(command=self.log_text.yview)

    def _build_status_bar(self):
        """Bottom status bar."""
        self.status_var = tk.StringVar(value="Ready")
        self.status_bar = ttk.Label(
            self.root,
            textvariable=self.status_var,
            relief=tk.SUNKEN
        )
        self.status_bar.pack(fill=tk.X, side=tk.BOTTOM)
        create_tooltip(self.status_bar, "Current app status")

        # Initial log message
        self.log("YouTube Uploader initialized successfully")
        self.log(f"Version: {config.APP_VERSION}")
