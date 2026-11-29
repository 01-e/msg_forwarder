from dataclasses import FrozenInstanceError
from enum import StrEnum

import pytest

from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    ImageAsset,
    MessageType,
    SenderCapabilities,
    SenderType,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    SourceState,
    SourceType,
)


@pytest.mark.parametrize(
    ("enum_type", "expected"),
    [
        (
            DeliveryStatus,
            "PENDING SENDING RETRY_WAIT SUCCESS DEGRADED DEAD_LETTER CANCELLED",
        ),
        (SessionStatus, "ONLINE RECONNECTING OFFLINE_ALERTED"),
        (SourceState, "ACTIVE EDITED RECALLED"),
        (DispatchMode, "PARALLEL SERIAL_SAFE"),
        (EnableStatus, "ENABLED DISABLED"),
        (SourceType, "NICHE_WEB_API NICHE_WEB_BROWSER FEISHU_CHAT"),
        (SenderType, "FEISHU_APP_BOT FEISHU_WEBHOOK FEISHU_REAL_ACCOUNT"),
        (MessageType, "TEXT IMAGE MIXED LINK QUOTE_DOWNGRADED CARD_DOWNGRADED"),
    ],
    ids=lambda arg: arg.__name__ if isinstance(arg, type) else "",
)
def test_persisted_enum_values(enum_type: type[StrEnum], expected: str) -> None:
    assert {str(member) for member in enum_type} == set(expected.split())
    for value in expected.split():
        assert enum_type(value).name == value
    with pytest.raises(ValueError):
        enum_type("unknown")


def test_sender_capabilities_are_independent_read_only_flags() -> None:
    capabilities = SenderCapabilities(
        supports_single_bubble_mixed=True,
        supports_image_upload=True,
        supports_recall=False,
        supports_inline_edit=False,
    )
    assert (
        capabilities.supports_single_bubble_mixed and capabilities.supports_image_upload
    )
    assert not capabilities.supports_recall and not capabilities.supports_inline_edit
    with pytest.raises(FrozenInstanceError):
        setattr(capabilities, "supports_recall", True)


def test_source_channel_defaults() -> None:
    source = SourceChannel(
        source_id="source", source_type=SourceType.FEISHU_CHAT, target_endpoint="chat"
    )
    assert source.session_status is SessionStatus.ONLINE
    assert source.status is EnableStatus.ENABLED
    assert source.offline_since_ms is None
    assert source.last_watermark_ms == source.last_msg_at_ms == 0
    assert source.heartbeat_interval_sec == 30
    assert source.silent_alert_hours == 4
    assert source.active_window == "MON-FRI 08:00-23:00"
    assert source.own_account_ids == ()


def test_rule_and_customer_keep_separate_enable_states() -> None:
    customer = Customer(
        customer_id="c1",
        customer_name="Customer",
        status=EnableStatus.DISABLED,
        created_at_ms=100,
        updated_at_ms=200,
    )
    target = ForwardTarget(
        target_id="chat",
        sender_type=SenderType.FEISHU_REAL_ACCOUNT,
        sender_account_id="account",
    )
    rule = ForwardRule(
        rule_id="r1",
        customer_id=customer.customer_id,
        source_id="source",
        targets=(target,),
        dispatch_mode=DispatchMode.SERIAL_SAFE,
        effective_start_time_ms=100,
        rule_updated_at_ms=200,
    )
    assert customer.status is EnableStatus.DISABLED
    assert rule.status is EnableStatus.ENABLED
    assert rule.targets == (target,)
    assert rule.effective_start_time_ms == 100
    assert rule.rule_updated_at_ms == 200
    assert rule.speaker_whitelist == rule.speaker_blacklist == ()
    assert rule.include_keywords == rule.exclude_keywords == ()
    assert rule.allow_image and rule.serial_interval_ms == 1500


def test_source_message_preserves_text_and_image_order() -> None:
    first = ImageAsset(orig_url="image-1", local_path="1.png", status="ok")
    second = ImageAsset(orig_url="image-2", local_path="2.png", status="ok")
    message = SourceMessage(
        msg_uid="source:seq:1",
        source_id="source",
        msg_type=MessageType.MIXED,
        source_created_ms=100,
        ingested_at_ms=101,
        updated_at_ms=101,
        raw_text=" BTC\nbtc ",
        image_assets=(second, first),
    )
    assert message.raw_text == " BTC\nbtc "
    assert message.image_assets == (second, first)
    assert message.source_state is SourceState.ACTIVE
    assert message.native_msg_id is None


def test_new_delivery_has_no_lock_receipt_or_replay_override() -> None:
    task = DeliveryTask(
        msg_uid="source:1",
        rule_id="rule",
        target_id="target",
        customer_id="c1",
        sender_type=SenderType.FEISHU_APP_BOT,
        dispatch_mode=DispatchMode.PARALLEL,
        idempotency_key="source:1:rule:target:0",
        created_at_ms=100,
        updated_at_ms=100,
    )
    assert task.status is DeliveryStatus.PENDING
    assert task.retry_count == task.next_retry_at_ms == 0
    assert task.locked_at_ms is None
    assert task.downstream_msg_id is None
    assert task.delivered_at_ms is None
    assert not task.force_replay_flag
