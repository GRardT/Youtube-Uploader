# =============================================================================
# recovery_panel.py - Upload recovery dialog and startup review checks
# =============================================================================
# Purpose: Reports durable jobs that need review at startup, warns about
#          interrupted playlist sorts, and provides the Upload Recovery dialog
#          for reconciling, retrying, or abandoning review-required jobs.
#
# `RecoveryPanelMixin` is mixed into `YouTubeUploaderGUI`; its methods read
# and write state on the GUI instance and run on the Tk main thread.
# =============================================================================

import tkinter as tk
from tkinter import ttk
import os


class RecoveryPanelMixin:
    """Startup review checks and the Upload Recovery dialog."""

    # -------------------------------------------------------------------------
    # Incomplete Upload Check
    # -------------------------------------------------------------------------
    
    def _check_incomplete_uploads(self):
        """
        Reports durable work that will be resumed or needs intervention.
        """
        recoverable = self.state_manager.get_recoverable_upload_jobs()
        review_jobs = self.state_manager.get_upload_recovery_jobs()
        # Persisted reviews are already visible in Recovery; queue scans must
        # not announce them as new failures after every pass or restart.
        self._review_notifications = {
            job['job_id']: job.get('updated_at') for job in review_jobs
        }
        if recoverable:
            self.log(f"Found {len(recoverable)} durable upload(s) to resume")
        if review_jobs:
            self.log(
                f"Found {len(review_jobs)} upload(s) requiring explicit recovery review"
            )

    def _notify_upload_review_once(self, filepath, message):
        """Runs on the UI thread and announces each new review transition once."""
        job = self.state_manager.get_active_upload_job(filepath)
        if not job or job['phase'] != 'review_required':
            return
        revision = job.get('updated_at')
        if self._review_notifications.get(job['job_id']) == revision:
            return
        self._review_notifications[job['job_id']] = revision
        if self._notify_upload_failed_enabled:
            self.notification_manager.show_notification(
                'Upload Needs Review',
                f"{os.path.basename(filepath)}: {message}",
                duration=5,
            )

    def _show_interrupted_playlist_sort_warning(self):
        try:
            markers = self.state_manager.get_playlist_sort_markers()
        except Exception as error:
            self.log(f"Warning: could not read playlist sort diagnostics: {error}")
            return
        if not markers:
            return

        lines = []
        for playlist_id, marker in markers.items():
            label = marker.get('playlist_title') or playlist_id
            lines.append(
                f"- {label}: {marker.get('accepted_updates', 0)}/"
                f"{marker.get('planned_updates', 0)} accepted "
                f"({marker.get('reason', 'interrupted')})"
            )
        message = (
            "A previous playlist sort did not finish with verified remote order:\n\n"
            + "\n".join(lines)
            + "\n\nNo saved positions will be reused. The next Sort Playlist "
              "attempt will rescan YouTube and build a fresh minimum-move plan."
        )
        self.log(message.replace('\n', ' '))
        self.dialog_manager.show_warning("Interrupted Playlist Sort", message)

    def _on_open_recovery(self):
        """Shows intervention-required jobs without deleting or moving files."""
        window = tk.Toplevel(self.root)
        window.title("Upload Recovery")
        window.geometry("1180x440")
        window.transient(self.root)

        columns = ('phase', 'file', 'sha256', 'video_id', 'local_copy', 'error')
        tree = ttk.Treeview(window, columns=columns, show='headings', selectmode='browse')
        tree.heading('phase', text='Phase')
        tree.heading('file', text='Source file')
        tree.heading('sha256', text='SHA-256')
        tree.heading('video_id', text='Video ID')
        tree.heading('local_copy', text='Preserved local copy')
        tree.heading('error', text='Evidence / error')
        tree.column('phase', width=130, stretch=False)
        tree.column('file', width=260)
        tree.column('sha256', width=150, stretch=False)
        tree.column('video_id', width=140, stretch=False)
        tree.column('local_copy', width=260)
        tree.column('error', width=300)
        tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        button_frame = ttk.Frame(window)
        button_frame.pack(fill=tk.X, padx=8, pady=(0, 8))

        def selected_job_id():
            selection = tree.selection()
            if not selection:
                self.dialog_manager.show_warning(
                    "Upload Recovery", "Select an upload job first."
                )
                return None
            return selection[0]

        def refresh():
            for item in tree.get_children():
                tree.delete(item)
            for job in self.upload_manager.get_upload_recovery_jobs():
                tree.insert(
                    '',
                    tk.END,
                    iid=job['job_id'],
                    values=(
                        job['phase'],
                        job['source_path'],
                        job.get('sha256') or '',
                        job.get('video_id') or '',
                        job.get('source_claim_path') or job.get('staging_path') or '',
                        job.get('last_error') or '',
                    ),
                )

        def run_action(action):
            try:
                action()
                refresh()
            except Exception as error:
                self.dialog_manager.show_error("Upload Recovery", str(error))

        def reconcile():
            job_id = selected_job_id()
            if not job_id:
                return
            video_id = self.dialog_manager.ask_text(
                "Reconcile Upload",
                "Enter the confirmed YouTube video ID for this exact source:",
            )
            if video_id:
                run_action(
                    lambda: self.upload_manager.reconcile_upload_with_video(job_id, video_id)
                )

        def retry_upload():
            job_id = selected_job_id()
            if not job_id:
                return
            confirmed = self.dialog_manager.ask_yes_no(
                "Confirm New Upload",
                "Confirm that you checked YouTube Studio and no matching upload exists.\n\n"
                "A new upload session will be created only after this confirmation.",
            )
            if confirmed:
                run_action(
                    lambda: self.upload_manager.retry_upload_after_confirmation(job_id)
                )

        def retry_workflow():
            job_id = selected_job_id()
            if job_id:
                run_action(lambda: self.upload_manager.retry_upload_workflow(job_id))

        def retry_staging():
            job_id = selected_job_id()
            if job_id:
                run_action(lambda: self.upload_manager.retry_upload_staging(job_id))

        def abandon():
            job_id = selected_job_id()
            if not job_id:
                return
            confirmed = self.dialog_manager.ask_yes_no(
                "Abandon Upload Job",
                "Abandon this job while preserving every remaining source and staging file?",
            )
            if confirmed:
                run_action(lambda: self.upload_manager.abandon_upload_job(job_id))

        ttk.Button(button_frame, text="Reconcile Video ID...", command=reconcile).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(button_frame, text="Retry Workflow", command=retry_workflow).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(button_frame, text="Retry Local Staging", command=retry_staging).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(button_frame, text="Confirm New Upload...", command=retry_upload).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(button_frame, text="Abandon", command=abandon).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(button_frame, text="Refresh", command=refresh).pack(
            side=tk.RIGHT, padx=2
        )

        refresh()
