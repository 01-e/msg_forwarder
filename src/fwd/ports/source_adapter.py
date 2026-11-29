"""Inbound source contracts (BR-01, BR-02 and BR-04)."""

from dataclasses import dataclass
from typing import Literal, Protocol

from fwd.domain.models import ImageAsset, MessageType, SourceChannel


@dataclass(frozen=True, slots=True, kw_only=True)
class IncomingMessage:
    """Source data before ingestion formats quotes/cards or skips attachments."""

    source_id: str
    msg_uid: str
    source_created_ms: int
    msg_type: MessageType | Literal["QUOTE", "CARD", "FILE"]
    native_msg_id: str | None = None
    sender_id: str = ""
    sender_name: str = ""
    raw_text: str = ""
    image_assets: tuple[ImageAsset, ...] = ()
    quoted_text: str | None = None
    card_title: str | None = None
    card_summary: str | None = None
    card_link: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class EditedMessage:
    """Full, filter-ready snapshot of the message identified by the native ID.

    The source adapter resolves partial upstream events before this callback.
    A text-only change carries every retained image in source order. An empty
    tuple means the edited message currently has no images.
    """

    source_id: str
    native_msg_id: str
    updated_at_ms: int
    sender_id: str
    sender_name: str
    msg_type: MessageType
    raw_text: str
    image_assets: tuple[ImageAsset, ...]


class SourceCallbacks(Protocol):
    async def on_message(self, message: IncomingMessage) -> None: ...

    async def on_edit(self, message: EditedMessage) -> None: ...

    async def on_recall(
        self, *, source_id: str, native_msg_id: str, updated_at_ms: int
    ) -> None: ...


class SourceAdapter(Protocol):
    async def start(self, channel: SourceChannel, callbacks: SourceCallbacks) -> None:
        """Start listening for this channel and return once the listener is ready."""
        ...

    async def stop(self) -> None:
        """Stop the listener and finish outstanding callbacks before returning."""
        ...


class HistorySourceAdapter(SourceAdapter, Protocol):
    """Feishu sources can backfill. Live-only web sources use SourceAdapter."""

    async def backfill(self, *, last_watermark_ms: int, recovered_at_ms: int) -> None:
        """Await on_message in source order, using the same IDs as live events.

        Include the watermark millisecond so that a distinct message with an
        equal timestamp is recoverable by ID. Include the recovery instant.
        Call only for an offline interval of at most one hour (BR-01).
        """
        ...
