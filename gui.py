# =============================================================================
# gui.py - GUI Module
# =============================================================================
# Purpose: Tkinter-based graphical user interface with system tray support.
#
# `YouTubeUploaderGUI` owns construction, the UI-event queue, logging, the
# upload summary, single-file upload, the system tray, and shutdown. Each
# window section lives in a mixin under `ui/`:
# - ui/layout.py                 widget construction
# - ui/upload_settings_panel.py  privacy/playlist/category and playlist actions
# - ui/queue_panel.py            upload queue, worker control, queue callbacks
# - ui/preferences_panel.py      saved preferences and automation settings
# - ui/recovery_panel.py         startup review checks and the recovery dialog
# The mixins share this instance's state and run on the Tk main thread.
#
# Threading Model:
# - GUI runs on main thread
# - Upload/monitoring runs on background thread
# - Background-originated GUI updates use a Python queue drained by Tk
# =============================================================================

import tkinter as tk
import queue
import threading
import sys
import os
import traceback
from datetime import datetime

import config
from notification_manager import NotificationManager
from dialog_manager import DialogManager
from window_manager import WindowManager
from system_tray_manager import SystemTrayManager
from windows_integration import WindowsIntegration
from services.upload_queue import UploadQueueDispatcher
from services.upload_queue_runtime import UploadQueueRuntime
from utils.runtime_log import RuntimeLogWriter
from ui.layout import MainWindowLayoutMixin
from ui.preferences_panel import PreferencesPanelMixin
from ui.queue_panel import QueuePanelMixin
from ui.recovery_panel import RecoveryPanelMixin
from ui.upload_settings_panel import UploadSettingsPanelMixin


class YouTubeUploaderGUI(
    MainWindowLayoutMixin,
    UploadSettingsPanelMixin,
    QueuePanelMixin,
    PreferencesPanelMixin,
    RecoveryPanelMixin,
):
    """
    Main GUI application for YouTube Uploader.
    
    This class manages:
    - Tkinter window and widgets
    - System tray icon
    - Background worker thread
    - Event handlers for user actions
    
    Attributes:
        root (tk.Tk): Main Tkinter window
        auth_manager: AuthManager instance
        file_handler: FileHandler instance
        state_manager: StateManager instance
        upload_manager: UploadManager instance
    """

    _UI_EVENT_PUMP_INTERVAL_MS = 50
    _UI_EVENT_PUMP_BATCH_SIZE = 100
    
    def __init__(self, auth_manager, file_handler, state_manager, upload_manager):
        """
        Initialize the GUI application.

        Args:
            auth_manager: Authenticated AuthManager instance
            file_handler: FileHandler instance
            state_manager: StateManager instance
            upload_manager: UploadManager instance
        """
        # Store references to managers
        self.auth_manager = auth_manager
        self.file_handler = file_handler
        self.state_manager = state_manager
        self.upload_manager = upload_manager

        # Tk owns the thread that constructs the root window. Background work
        # hands UI callbacks to this queue; only the Tk event pump drains it.
        self._ui_thread_id = threading.get_ident()
        self._ui_event_queue = queue.Queue()
        self._ui_event_pump_running = True

        # Workers read these plain values instead of crossing into Tk variables.
        # Main-thread preference handlers keep them current while work is active.
        self._notify_when_empty_enabled = config.DEFAULT_NOTIFY_WHEN_EMPTY
        self._notify_upload_success_enabled = config.DEFAULT_NOTIFY_UPLOAD_SUCCESS
        self._notify_upload_failed_enabled = config.DEFAULT_NOTIFY_UPLOAD_FAILED
        self._notify_quota_exceeded_enabled = config.DEFAULT_NOTIFY_QUOTA_EXCEEDED
        self._notify_batch_complete_enabled = config.DEFAULT_NOTIFY_BATCH_COMPLETE
        # Problems the queue worker already announced and is still waiting out.
        self._announced_upload_waits = set()

        # Update managers to use GUI logging (they were using startup logging)
        self.file_handler.set_logger(self.log)
        self.upload_manager.set_logger(self.log)
        self.queue_entries = []
        self.current_queue_entry_id = None
        queue_dispatcher = UploadQueueDispatcher(
            upload_manager=self.upload_manager,
            file_handler=self.file_handler,
            auth_manager=self.auth_manager,
            logger=self.log,
        )
        self.queue_runtime = UploadQueueRuntime(
            dispatcher=queue_dispatcher,
            upload_manager=self.upload_manager,
            entries_provider=self._get_queue_snapshot,
            callbacks_provider=self._build_queue_callbacks,
            activity_callback=self._set_queue_activity,
            ui_call=self._ui_call,
            stopped_callback=self._on_queue_runtime_stopped,
            logger=self.log,
        )
        self.queue_lock = threading.RLock()
        self._applying_queue_entry = False
        self.playlist_sort_thread = None
        self.playlist_sort_stop_event = threading.Event()
        self.playlist_sort_active = False

        # Create main window
        self.root = tk.Tk()
        self.root.title(f"{config.APP_NAME} v{config.APP_VERSION}")
        self.root.geometry(f"{config.GUI_WINDOW_WIDTH}x{config.GUI_WINDOW_HEIGHT}")
        self.root.report_callback_exception = self._handle_tk_exception

        # Set window icon if available
        self._set_window_icon()

        # Initialize component managers
        self.notification_manager = NotificationManager(log_callback=self.log)
        self.dialog_manager = DialogManager()
        self.windows_integration = WindowsIntegration(log_callback=self.log)

        # System tray manager needs callbacks
        self.system_tray_manager = SystemTrayManager(
            on_show_callback=self._on_show_window,
            on_quit_callback=self._on_quit_app,
            log_callback=self.log
        )

        # Window manager needs tray manager reference
        self.window_manager = WindowManager(
            root=self.root,
            tray_manager=self.system_tray_manager,
            log_callback=self.log
        )

        # Handle window close (minimize to tray instead of exiting)
        self.root.protocol("WM_DELETE_WINDOW", self.window_manager.minimize_to_tray)

        # Build GUI components
        self._setup_gui_components()
        self.root.after(self._UI_EVENT_PUMP_INTERVAL_MS, self._drain_ui_calls)

        # Setup system tray icon
        self.system_tray_manager.setup()

        # Configure process ordering; GUI cleanup still owns actual shutdown.
        self.windows_integration.configure_shutdown_ordering()

        # Check for incomplete uploads from previous session
        self._check_incomplete_uploads()

        # Populate playlist dropdown from auth_manager
        self._populate_playlist_dropdown()

        # Load user preferences and apply them
        self._load_preferences()
        self._show_interrupted_playlist_sort_warning()

        # Apply automation settings from preferences
        self._apply_automation_preferences()

        # Resume durable jobs independently of watched-folder marker discovery.
        self.upload_manager.start_upload_recovery()
    
    # -------------------------------------------------------------------------
    # Icon Setup
    # -------------------------------------------------------------------------

    def _set_window_icon(self):
        """
        Sets the window icon if icon file exists.

        Uses icon.png from assets/ folder for window title bar and taskbar.
        Falls back gracefully if icon file doesn't exist.
        """
        try:
            icon_path = config.ICON_PATH
            if os.path.exists(icon_path):
                # Load icon as PhotoImage for tkinter
                icon_image = tk.PhotoImage(file=icon_path)
                self.root.iconphoto(True, icon_image)
                # Keep a reference to prevent garbage collection
                self.root.icon_image = icon_image
                self.log(f"Loaded window icon from {icon_path}")
            else:
                self.log(f"Icon file not found at {icon_path}, using default")
        except Exception as e:
            self.log(f"Could not load window icon: {str(e)}")

    def _refresh_upload_summary(self, watch_folder=None):
        """
        Updates the persistent upload count summary.
        """
        uploaded_today = self.state_manager.get_upload_count_for_date()
        uploaded_since_resume = self.state_manager.get_upload_count_since_resume()
        watch_folder = watch_folder if watch_folder is not None else self.folder_path_var.get()
        remaining_count = 0

        if watch_folder:
            remaining_count = self.file_handler.count_video_files(watch_folder)

        resumed_display = (
            str(uploaded_since_resume)
            if uploaded_since_resume is not None
            else '—'
        )
        summary = (
            f"Uploaded today (since midnight): {uploaded_today} | "
            f"Since uploads resumed: {resumed_display} | "
            f"Remaining in folder: {remaining_count}"
        )
        self._ui_call(self.upload_summary_var.set, summary)

    def _get_notification_count_line(self, watch_folder=None):
        """
        Builds the Discord-only upload count line for summary notifications.
        """
        uploaded_today = 0
        pending_count = 0

        try:
            uploaded_today = self.state_manager.get_upload_count_for_date()
        except Exception as e:
            self.log(f"Warning: Could not get today's upload count: {str(e)}")

        try:
            watch_folder = watch_folder if watch_folder is not None else self.folder_path_var.get()
            if watch_folder:
                pending_count = self.file_handler.count_video_files(watch_folder)
        except Exception as e:
            self.log(f"Warning: Could not count pending videos: {str(e)}")

        return f"Uploaded today: {uploaded_today} | Pending in watched folder: {pending_count}"

    def _with_discord_notification_counts(self, message, watch_folder=None):
        """
        Appends upload counts to Discord messages without changing toast text.
        """
        return f"{message}\n\n{self._get_notification_count_line(watch_folder)}"
    
    # -------------------------------------------------------------------------
    # Logging (Thread-Safe)
    # -------------------------------------------------------------------------

    def _is_ui_thread(self):
        """Returns whether the caller owns the Tk root."""
        ui_thread_id = getattr(self, '_ui_thread_id', threading.main_thread().ident)
        return threading.get_ident() == ui_thread_id
    
    def _ui_call(self, func, *args, **kwargs):
        """
        Queues a callback for the main Tkinter thread.

        Workers only touch the Python queue. They never call ``root.after()``,
        because even scheduling through Tk crosses the interpreter boundary.
        """
        event_queue = getattr(self, '_ui_event_queue', None)
        if event_queue is None or not getattr(self, '_ui_event_pump_running', False):
            return False
        event_queue.put((func, args, kwargs))
        return True

    def _drain_ui_calls(self):
        """Runs a bounded batch of queued callbacks and schedules the next tick."""
        if not self._is_ui_thread():
            raise RuntimeError("UI event queue must be drained by the Tk thread")

        event_queue = self._ui_event_queue
        pending_count = min(
            event_queue.qsize(),
            self._UI_EVENT_PUMP_BATCH_SIZE,
        )
        for _ in range(pending_count):
            try:
                func, args, kwargs = event_queue.get_nowait()
            except queue.Empty:
                break
            try:
                func(*args, **kwargs)
            except Exception:
                exc_type, exc_value, exc_traceback = sys.exc_info()
                reporter = getattr(self.root, 'report_callback_exception', None)
                if reporter:
                    reporter(exc_type, exc_value, exc_traceback)
                else:
                    traceback.print_exception(
                        exc_type, exc_value, exc_traceback, file=sys.stderr
                    )

        if getattr(self, '_ui_event_pump_running', False):
            try:
                self.root.after(
                    self._UI_EVENT_PUMP_INTERVAL_MS,
                    self._drain_ui_calls,
                )
            except Exception:
                self._ui_event_pump_running = False

    def log(self, message):
        """
        Adds a timestamped message to the log window.
        
        This is thread-safe - can be called from background thread.
        
        Args:
            message (str): Message to log
        """
        timestamp = datetime.now().strftime(config.LOG_TIMESTAMP_FORMAT)
        log_line = f"{timestamp}: {message}\n"
        self._append_to_runtime_log(log_line)
        
        self._ui_call(self._append_to_log, log_line)

    def _append_to_runtime_log(self, log_line):
        """
        Persists runtime diagnostics with daily rotation and bounded retention.
        """
        try:
            writer = getattr(self, '_runtime_log_writer', None)
            if writer is None:
                writer = RuntimeLogWriter(
                    config.RUNTIME_LOG_FILE,
                    config.RUNTIME_LOG_RETENTION_DAYS,
                )
                self._runtime_log_writer = writer
            writer.write(log_line)
        except Exception as e:
            print(f"Error writing runtime log: {e}", file=sys.stderr)

    def _handle_tk_exception(self, exc_type, exc_value, exc_traceback):
        """
        Logs otherwise-unhandled Tk callback exceptions with traceback details.
        """
        details = ''.join(traceback.format_exception(exc_type, exc_value, exc_traceback))
        self.log(f"Unhandled GUI callback error:\n{details}")
        try:
            self.dialog_manager.show_error(
                "Application Error",
                f"An unexpected UI error occurred:\n\n{exc_value}\n\n"
                f"Details were written to {config.RUNTIME_LOG_FILE}."
            )
        except Exception:
            pass
    
    def _append_to_log(self, text):
        """
        Internal method to append text to log widget (must run on main thread).
        
        Args:
            text (str): Text to append
        """
        try:
            self.log_text.insert(tk.END, text)
            self.log_text.see(tk.END)  # Auto-scroll to bottom
        except Exception as e:
            # If GUI is being destroyed, this might fail - ignore
            print(f"Error appending to log: {e}", file=sys.stderr)
    
    # -------------------------------------------------------------------------
    # Event Handlers - Folder Selection
    # -------------------------------------------------------------------------
    
    def _on_browse_folder(self):
        """
        Handler for Browse button - opens folder selection dialog and saves preference.
        """
        if not self._queue_editing_allowed():
            return

        folder = self.dialog_manager.ask_directory(title="Select Watch Folder")

        if folder:
            self.folder_path_var.set(folder)
            self._save_preference('last_watch_folder', folder)
            self.log(f"Watch folder selected: {folder}")
            self._apply_remembered_playlist_for_folder(folder)
            self._sync_selected_queue_entry_from_controls()
            self._refresh_upload_summary()

    def _on_upload_single_file(self):
        """
        Handler for Upload File button - allows uploading a single video without watching folder.

        This is useful for one-off uploads without setting up folder monitoring.
        """
        if getattr(self, 'playlist_sort_active', False):
            self.dialog_manager.show_warning(
                "Playlist Sort Active",
                "Stop the playlist sort before starting a manual upload.",
            )
            return

        # Open file dialog to select video file
        filepath = self.dialog_manager.ask_video_file(title="Select Video to Upload")

        if not filepath:
            # User cancelled
            return

        self.log(f"Single file upload selected: {os.path.basename(filepath)}")

        # Disable upload button during upload
        self.upload_file_button.config(state=tk.DISABLED)
        watch_folder = self.folder_path_var.get()

        # Run upload in background thread to avoid freezing GUI
        def upload_thread():
            try:
                # Update status
                self._ui_call(self.status_var.set, f"Uploading: {os.path.basename(filepath)}")

                # Create progress callback that updates the progress bar
                def upload_progress_callback(percent):
                    self._ui_call(self.progress_var.set, percent)

                # Perform upload
                success, message, video_id = self.upload_manager.upload_video(
                    filepath,
                    progress_callback=upload_progress_callback
                )

                # Reset progress
                self._ui_call(self.progress_var.set, 0)

                # Re-enable button
                self._ui_call(self.upload_file_button.config, state=tk.NORMAL)

                # Show result to user
                if success:
                    self._ui_call(self.status_var.set, "Upload complete")
                    self.log(message)
                    self._refresh_upload_summary(watch_folder)

                    # Notify upload success if enabled
                    if self._notify_upload_success_enabled:
                        self.notification_manager.show_notification(
                            "Upload Succeeded",
                            f"Successfully uploaded: {os.path.basename(filepath)}",
                            duration=3
                        )

                    self._ui_call(
                        self.dialog_manager.show_info,
                        "Upload Successful",
                        f"Video uploaded successfully!\n\n"
                        f"File: {os.path.basename(filepath)}\n"
                        f"Video ID: {video_id}"
                    )
                else:
                    self._ui_call(self.status_var.set, "Upload failed")
                    self.log(f"Upload failed: {message}")
                    self._refresh_upload_summary(watch_folder)

                    # Notify upload failed if enabled
                    if self._notify_upload_failed_enabled:
                        self.notification_manager.show_notification(
                            "Upload Failed",
                            f"Failed to upload {os.path.basename(filepath)}: {message}",
                            duration=5
                        )

                    self._ui_call(
                        self.dialog_manager.show_error,
                        "Upload Failed",
                        f"Failed to upload video:\n\n{message}"
                    )

            except Exception as e:
                self.log(f"Error during single file upload: {str(e)}")
                self._ui_call(self.upload_file_button.config, state=tk.NORMAL)
                self._ui_call(self.status_var.set, "Upload error")
                self._refresh_upload_summary(watch_folder)

                # Check if it was a quota error
                if "QuotaExceededError" in str(type(e)) or "quotaExceeded" in str(e):
                    # Notify quota exceeded if enabled
                    if self._notify_quota_exceeded_enabled:
                        message = "YouTube API quota exceeded. Try again in 24 hours."
                        self.notification_manager.show_notification(
                            "Quota Exceeded",
                            message,
                            duration=8,
                            discord_message=self._with_discord_notification_counts(message, watch_folder)
                        )
                else:
                    # Notify upload failed if enabled
                    if self._notify_upload_failed_enabled:
                        self.notification_manager.show_notification(
                            "Upload Error",
                            f"Error uploading {os.path.basename(filepath)}: {str(e)}",
                            duration=5
                        )

                self._ui_call(
                    self.dialog_manager.show_error,
                    "Upload Error",
                    f"An error occurred during upload:\n\n{str(e)}"
                )

        # Start the upload thread
        thread = threading.Thread(target=upload_thread, daemon=True)
        thread.start()

    def _on_exit_button(self):
        """
        Handler for Exit button - cleanly exits the application.
        """
        # Ask for confirmation only when queue work or a playlist sort is active.
        if (
            self._queue_is_running()
            or getattr(self, 'playlist_sort_active', False)
        ):
            confirm = self.dialog_manager.ask_yes_no(
                "Confirm Exit",
                "A folder check or upload, or a playlist sort, is currently in progress.\n\n"
                "Exit now? The app will wait briefly for the current operation to stop."
            )
            if not confirm:
                return

        self.log("Exiting application...")
        self._quit_application()
    
    # -------------------------------------------------------------------------
    # Window Management
    # -------------------------------------------------------------------------

    def _on_show_window(self, icon=None):
        """
        Restores window from system tray.

        Args:
            icon: System tray icon (unused, required by pystray callback signature)
        """
        self._ui_call(self.window_manager.restore_from_tray)
    
    def _quit_application(self):
        """
        Internal method to cleanly exit the application.

        Can be called from any thread. Cleanup is handed to the Python UI
        queue so tray callbacks never call Tk directly.
        """
        def stop_background_work():
            self._request_playlist_sort_stop()
            sort_thread = getattr(self, 'playlist_sort_thread', None)
            if (
                sort_thread
                and sort_thread.is_alive()
                and sort_thread != threading.current_thread()
            ):
                sort_thread.join(timeout=config.CLEANUP_TIMEOUT_SECONDS)

            self._request_queue_stop()
            queue_stopped = self.queue_runtime.join(
                timeout=config.CLEANUP_TIMEOUT_SECONDS
            )

            upload_manager = getattr(self, 'upload_manager', None)
            if upload_manager:
                upload_manager.stop_upload_executor()
                upload_executor_idle = upload_manager.join_upload_executor(
                    timeout=config.CLEANUP_TIMEOUT_SECONDS
                )
                return queue_stopped and upload_executor_idle
            return queue_stopped

        def do_quit():
            try:
                self._ui_event_pump_running = False

                # Signal worker thread to stop and wait briefly for active work.
                upload_executor_idle = stop_background_work()

                state_manager = getattr(self, 'state_manager', None)
                if (
                    upload_executor_idle
                    and state_manager
                    and hasattr(state_manager, 'close')
                ):
                    state_manager.close()

                # Hide and stop tray icon
                self.system_tray_manager.stop()

                runtime_log_writer = getattr(self, '_runtime_log_writer', None)
                if runtime_log_writer:
                    try:
                        runtime_log_writer.close()
                    except Exception as e:
                        print(f"Error closing runtime log: {e}", file=sys.stderr)

                # Destroy GUI (must be on main thread)
                self.root.quit()
                self.root.destroy()

                # Force process exit (ensures clean termination)
                sys.exit(0)

            except Exception as e:
                print(f"Error during quit: {str(e)}", file=sys.stderr)
                # Force exit if clean exit fails
                sys.exit(1)

        if not self._ui_call(do_quit):
            if self._is_ui_thread():
                do_quit()
            # A non-UI caller cannot safely recover a stopped Tk pump. This
            # only occurs after cleanup has begun or the root is unavailable.
            return

    def _on_quit_app(self, icon=None):
        """
        Handler for tray icon "Exit" menu item.

        Args:
            icon: System tray icon (unused, required by pystray callback signature)
        """
        self._quit_application()
    
    # -------------------------------------------------------------------------
    # Main Loop
    # -------------------------------------------------------------------------
    
    def run(self):
        """
        Starts the GUI main loop.
        
        This blocks until the window is closed.
        """
        try:
            self.root.mainloop()
        except Exception as e:
            self.log(f"Error in main loop: {str(e)}")
            raise
