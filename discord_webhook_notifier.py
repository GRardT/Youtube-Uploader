# =============================================================================
# discord_webhook_notifier.py - Discord Webhook Notifications
# =============================================================================
# Purpose: Sends existing app notification messages to a Discord webhook.
# =============================================================================

import threading
from urllib.parse import urlsplit

import requests


DISCORD_CONTENT_LIMIT = 2000
DISCORD_TIMEOUT_SECONDS = 5


class DiscordWebhookNotifier:
    """
    Sends simple Discord webhook messages without affecting app workflows.
    """

    def __init__(self, webhook_url='', log_callback=None, post_func=None, async_enabled=True):
        """
        Initialize the Discord webhook notifier.

        Args:
            webhook_url (str): Discord webhook URL. Blank disables sending.
            log_callback (callable, optional): Function for log messages.
            post_func (callable, optional): Injectable HTTP post function for tests.
            async_enabled (bool): Send in a daemon thread when True.
        """
        self.webhook_url = webhook_url.strip() if isinstance(webhook_url, str) else ''
        self.log_callback = log_callback
        self.post_func = post_func or requests.post
        self.async_enabled = async_enabled

    def set_webhook_url(self, webhook_url):
        """
        Updates the webhook URL used for future sends.
        """
        self.webhook_url = webhook_url.strip() if isinstance(webhook_url, str) else ''

    def log(self, message):
        """
        Logs a message using the callback if provided.
        """
        if self.log_callback:
            self.log_callback(message)

    def send_notification(self, title, message):
        """
        Sends a notification message to Discord when configured.
        """
        webhook_url = self.webhook_url
        if not webhook_url:
            return

        try:
            if self.async_enabled:
                thread = threading.Thread(
                    target=self._send_notification_sync,
                    args=(webhook_url, title, message),
                    daemon=True
                )
                thread.start()
                return

            self._send_notification_sync(webhook_url, title, message)
        except Exception as e:
            self.log(
                f"Discord notification error: {self._redact_webhook_url(str(e), webhook_url)}"
            )

    @staticmethod
    def _redact_webhook_url(message, webhook_url):
        """Remove the configured webhook URL and its credential path parts."""
        if not webhook_url:
            return message
        message = message.replace(webhook_url, '[redacted webhook URL]')
        try:
            path_parts = [
                part for part in urlsplit(webhook_url).path.split('/') if part
            ]
            webhook_index = path_parts.index('webhooks')
        except ValueError:
            return message

        for secret_part in path_parts[webhook_index + 1:]:
            if secret_part:
                message = message.replace(secret_part, '[redacted]')
        return message

    def _send_notification_sync(self, webhook_url, title, message):
        """
        Performs the webhook post and swallows failures.
        """
        try:
            payload = {'content': self._format_content(title, message)}
            response = self.post_func(
                webhook_url,
                json=payload,
                timeout=DISCORD_TIMEOUT_SECONDS
            )

            if hasattr(response, 'raise_for_status'):
                response.raise_for_status()
        except Exception as e:
            self.log(
                f"Discord notification error: {self._redact_webhook_url(str(e), webhook_url)}"
            )

    def _format_content(self, title, message):
        """
        Formats a notification as minimal readable Discord markdown.
        """
        content = f"**{title}**\n{message}"

        if len(content) <= DISCORD_CONTENT_LIMIT:
            return content

        return content[:DISCORD_CONTENT_LIMIT - 3].rstrip() + "..."
