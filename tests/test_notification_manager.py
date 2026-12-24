from notification_manager import NotificationManager


class FakeDiscordNotifier:
    def __init__(self):
        self.messages = []

    def send_notification(self, title, message):
        self.messages.append((title, message))

    def set_webhook_url(self, webhook_url):
        self.webhook_url = webhook_url


def test_show_notification_uses_default_message_for_discord(log_messages):
    manager = NotificationManager(log_callback=log_messages.append)
    manager.available = False
    manager.discord_notifier = FakeDiscordNotifier()

    manager.show_notification("Upload Failed", "Toast and Discord message", duration=5)

    assert manager.discord_notifier.messages == [
        ("Upload Failed", "Toast and Discord message")
    ]
    assert any(
        "Notification (toast unavailable): Upload Failed - Toast and Discord message" in message
        for message in log_messages
    )


def test_show_notification_can_use_discord_only_message(log_messages):
    manager = NotificationManager(log_callback=log_messages.append)
    manager.available = False
    manager.discord_notifier = FakeDiscordNotifier()

    manager.show_notification(
        "Quota Exceeded",
        "Toast message",
        duration=8,
        discord_message="Discord message\n\nUploaded today: 3 | Pending in watched folder: 2"
    )

    assert manager.discord_notifier.messages == [
        (
            "Quota Exceeded",
            "Discord message\n\nUploaded today: 3 | Pending in watched folder: 2"
        )
    ]
    assert any(
        "Notification (toast unavailable): Quota Exceeded - Toast message" in message
        for message in log_messages
    )
