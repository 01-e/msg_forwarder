"""Domain records and the string values shared with persisted project data."""

from dataclasses import dataclass
from enum import StrEnum


class DeliveryStatus(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    RETRY_WAIT = "RETRY_WAIT"
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    DEAD_LETTER = "DEAD_LETTER"
    CANCELLED = "CANCELLED"


class SendPhase(StrEnum):
    CLAIMED = "CLAIMED"
    STARTED = "STARTED"


class SessionStatus(StrEnum):
    ONLINE = "ONLINE"
    RECONNECTING = "RECONNECTING"
    OFFLINE_ALERTED = "OFFLINE_ALERTED"


class SourceState(StrEnum):
    ACTIVE = "ACTIVE"
    EDITED = "EDITED"
    RECALLED = "RECALLED"


class SyncEvent(StrEnum):
    EDITED = "EDITED"
    RECALLED = "RECALLED"


class DispatchMode(StrEnum):
    PARALLEL = "PARALLEL"
    SERIAL_SAFE = "SERIAL_SAFE"


class EnableStatus(StrEnum):
    ENABLED = "ENABLED"
    DISABLED = "DISABLED"


class SourceType(StrEnum):
    NICHE_WEB_API = "NICHE_WEB_API"
    NICHE_WEB_BROWSER = "NICHE_WEB_BROWSER"
    FEISHU_CHAT = "FEISHU_CHAT"


class SenderType(StrEnum):
    FEISHU_APP_BOT = "FEISHU_APP_BOT"
    FEISHU_WEBHOOK = "FEISHU_WEBHOOK"
    FEISHU_REAL_ACCOUNT = "FEISHU_REAL_ACCOUNT"


class MessageType(StrEnum):
    TEXT = "TEXT"
    IMAGE = "IMAGE"
    MIXED = "MIXED"
    LINK = "LINK"
    QUOTE_DOWNGRADED = "QUOTE_DOWNGRADED"
    CARD_DOWNGRADED = "CARD_DOWNGRADED"


@dataclass(frozen=True, slots=True, kw_only=True)
class SenderCapabilities:
    supports_single_bubble_mixed: bool
    supports_image_upload: bool
    supports_recall: bool
    supports_inline_edit: bool


@dataclass(slots=True, kw_only=True)
class Customer:
    customer_id: str
    customer_name: str
    status: EnableStatus
    created_at_ms: int
    updated_at_ms: int


@dataclass(slots=True, kw_only=True)
class SourceChannel:
    source_id: str
    source_type: SourceType
    target_endpoint: str
    auth_profile_path: str = ""
    own_account_ids: tuple[str, ...] = ()
    heartbeat_interval_sec: int = 30
    silent_alert_hours: int = 4
    active_window: str = "MON-FRI 08:00-23:00"
    session_status: SessionStatus = SessionStatus.ONLINE
    offline_since_ms: int | None = None
    last_watermark_ms: int = 0
    last_msg_at_ms: int = 0
    status: EnableStatus = EnableStatus.ENABLED


@dataclass(frozen=True, slots=True, kw_only=True)
class ForwardTarget:
    target_id: str
    sender_type: SenderType
    sender_account_id: str


@dataclass(slots=True, kw_only=True)
class ForwardRule:
    rule_id: str
    customer_id: str
    source_id: str
    targets: tuple[ForwardTarget, ...]
    dispatch_mode: DispatchMode
    effective_start_time_ms: int
    rule_updated_at_ms: int
    speaker_whitelist: tuple[str, ...] = ()
    speaker_blacklist: tuple[str, ...] = ()
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    allow_image: bool = True
    mark_edit_fallback: bool = False
    serial_interval_ms: int = 1500
    status: EnableStatus = EnableStatus.ENABLED


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageAsset:
    orig_url: str
    local_path: str
    status: str


@dataclass(slots=True, kw_only=True)
class SourceMessage:
    msg_uid: str
    source_id: str
    msg_type: MessageType
    source_created_ms: int
    ingested_at_ms: int
    updated_at_ms: int
    native_msg_id: str | None = None
    sender_id: str = ""
    sender_name: str = ""
    raw_text: str = ""
    image_assets: tuple[ImageAsset, ...] = ()
    source_state: SourceState = SourceState.ACTIVE


@dataclass(slots=True, kw_only=True)
class DeliveryTask:
    msg_uid: str
    rule_id: str
    target_id: str
    customer_id: str
    sender_type: SenderType
    dispatch_mode: DispatchMode
    idempotency_key: str
    created_at_ms: int
    updated_at_ms: int
    task_id: int | None = None
    sender_account_id: str = ""
    status: DeliveryStatus = DeliveryStatus.PENDING
    retry_count: int = 0
    next_retry_at_ms: int = 0
    locked_at_ms: int | None = None
    downstream_msg_id: str | None = None
    force_replay_flag: bool = False
    error_reason: str = ""
    mark_edit_fallback: bool = False
    delivered_at_ms: int | None = None
    # A legacy SENDING row with no phase has an unknown remote outcome.
    send_phase: SendPhase | None = None
    claim_token: str | None = None
    lease_renewed_at_ms: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetSync:
    """The linked delivery owns its original sender and opaque whole-delivery receipt."""

    msg_uid: str
    sender_type: SenderType
    target_id: str
    delivery_task_id: int | None
    winner_rule_id: str | None
    winner_customer_id: str | None
    winner_account_id: str | None
    event: SyncEvent
    event_at_ms: int
    pending: bool = True
    revision: int = 0
