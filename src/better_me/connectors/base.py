"""Minimal SourceConnector protocol decoupling Better Me's core from specific platforms (Feishu, WeChat, Recorder, etc.)."""

from __future__ import annotations

from typing import Any, Callable, Protocol

from better_me.workspace import OutboxItem


class SourceConnector(Protocol):
    """Plugin contract for an external information source / interactive channel."""

    name: str

    def is_configured(self) -> bool: ...

    def is_ready(self) -> bool: ...

    def self_identity_fact(self) -> str:
        """Return a deterministic ground-truth self identity fact (empty string if unknown)."""
        ...

    def sync_background(self) -> dict[str, Any]:
        """Incrementally pull new external events into workspace/inbox/."""
        ...

    def deliver_outbox_item(self, item: OutboxItem) -> bool:
        """Optionally deliver a due outbox item to the user via this channel. Returns True if sent."""
        ...

    def supports_realtime_listener(self) -> bool:
        """Whether a push/WebSocket realtime listener is available in the current environment."""
        ...

    def start_realtime_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        """Blocking push/WebSocket listener loop (run inside a daemon thread)."""
        ...

    def poll_realtime_messages(self) -> list[dict[str, Any]]:
        """Lightweight fallback poll for brand-new interactive chat messages from the user."""
        ...

    def send_realtime_reply(self, text: str) -> dict[str, Any]:
        """Send an immediate conversational reply back to the user on this channel."""
        ...
