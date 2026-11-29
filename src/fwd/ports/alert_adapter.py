"""Administrator notifications on independently configured channels (BR-07)."""

from typing import Protocol


class AlertAdapter(Protocol):
    async def send_alert(self, *, redacted_text: str) -> None:
        """Send to the configured administrator, raising on delivery failure."""
        ...
