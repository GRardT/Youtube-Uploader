import pytest

from discord_webhook_notifier import DISCORD_CONTENT_LIMIT, DiscordWebhookNotifier


class FakeResponse:
    def __init__(self, error=None):
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error


def test_blank_webhook_url_does_not_post():
    calls = []
    notifier = DiscordWebhookNotifier(
        webhook_url='',
        post_func=lambda *args, **kwargs: calls.append((args, kwargs)),
        async_enabled=False
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert calls == []


def test_posts_formatted_discord_payload():
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    notifier = DiscordWebhookNotifier(
        webhook_url='https://discord.com/api/webhooks/test',
        post_func=fake_post,
        async_enabled=False
    )

    notifier.send_notification("Quota Exceeded", "YouTube API quota exceeded.")

    assert calls == [
        {
            "url": "https://discord.com/api/webhooks/test",
            "json": {"content": "**Quota Exceeded**\nYouTube API quota exceeded."},
            "timeout": 5,
        }
    ]


def test_post_failures_are_logged_and_swallowed(log_messages):
    def fake_post(url, json=None, timeout=None):
        raise RuntimeError("network down")

    notifier = DiscordWebhookNotifier(
        webhook_url='https://discord.com/api/webhooks/test',
        log_callback=log_messages.append,
        post_func=fake_post,
        async_enabled=False
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert any("Discord notification error: network down" in message for message in log_messages)


def test_response_errors_are_logged_and_swallowed(log_messages):
    def fake_post(url, json=None, timeout=None):
        return FakeResponse(error=RuntimeError("bad status"))

    notifier = DiscordWebhookNotifier(
        webhook_url='https://discord.com/api/webhooks/test',
        log_callback=log_messages.append,
        post_func=fake_post,
        async_enabled=False
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert any("Discord notification error: bad status" in message for message in log_messages)


def test_request_error_redacts_webhook_url_and_credentials(log_messages):
    webhook_url = 'https://discord.com/api/webhooks/123456/secret-token'

    def fake_post(url, json=None, timeout=None):
        raise RuntimeError(f"404 response for url: {url}")

    notifier = DiscordWebhookNotifier(
        webhook_url=webhook_url,
        log_callback=log_messages.append,
        post_func=fake_post,
        async_enabled=False
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert log_messages
    assert webhook_url not in log_messages[-1]
    assert '123456' not in log_messages[-1]
    assert 'secret-token' not in log_messages[-1]
    assert '[redacted webhook URL]' in log_messages[-1]


def test_malformed_webhook_url_error_is_swallowed_and_redacted(log_messages):
    webhook_url = 'https://[invalid'
    notifier = DiscordWebhookNotifier(
        webhook_url=webhook_url,
        log_callback=log_messages.append,
        post_func=lambda url, **_kwargs: (_ for _ in ()).throw(
            RuntimeError(f"invalid URL: {url}")
        ),
        async_enabled=False,
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert log_messages
    assert webhook_url not in log_messages[-1]


def test_thread_start_failures_are_logged_and_swallowed(log_messages, monkeypatch):
    class BrokenThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr("discord_webhook_notifier.threading.Thread", BrokenThread)
    notifier = DiscordWebhookNotifier(
        webhook_url='https://discord.com/api/webhooks/test',
        log_callback=log_messages.append,
        async_enabled=True
    )

    notifier.send_notification("Upload Failed", "Failed to upload clip.mp4")

    assert any("Discord notification error: cannot start thread" in message for message in log_messages)


def test_long_content_is_truncated():
    notifier = DiscordWebhookNotifier(webhook_url='https://discord.com/api/webhooks/test')

    content = notifier._format_content("Upload Error", "x" * 3000)

    assert len(content) == DISCORD_CONTENT_LIMIT
    assert content.endswith("...")
