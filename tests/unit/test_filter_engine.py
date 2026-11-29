from dataclasses import replace

import pytest

from fwd.domain.filter_engine import filter_message, validate_filter_rule
from fwd.domain.models import (
    DispatchMode,
    ForwardRule,
    ImageAsset,
    MessageType,
    SourceChannel,
    SourceMessage,
    SourceType,
)

SOURCE = SourceChannel(
    source_id="chat",
    source_type=SourceType.FEISHU_CHAT,
    target_endpoint="chat",
    own_account_ids=("bot", "agent"),
)
RULE = ForwardRule(
    rule_id="r1",
    customer_id="c1",
    source_id="chat",
    targets=(),
    dispatch_mode=DispatchMode.PARALLEL,
    effective_start_time_ms=0,
    rule_updated_at_ms=0,
)
IMAGES = (
    ImageAsset(orig_url="BTC", local_path="广告.png", status="ok"),
    ImageAsset(orig_url="second", local_path="2.png", status="ok"),
)


def make_message(kind: MessageType, text: str, sender: str = "zhang") -> SourceMessage:
    return SourceMessage(
        msg_uid="chat:1",
        source_id=SOURCE.source_id,
        msg_type=kind,
        raw_text=text,
        sender_id=sender,
        sender_name="张三",
        source_created_ms=1,
        ingested_at_ms=2,
        updated_at_ms=2,
        image_assets=IMAGES if kind in (MessageType.IMAGE, MessageType.MIXED) else (),
    )


@pytest.mark.parametrize(
    ("kind", "text", "includes", "allow_image", "expected"),
    [
        (MessageType.TEXT, "BTC广告推广", ("ETH", "BTC"), True, MessageType.TEXT),
        (MessageType.TEXT, "今日btc大涨", ("BTC",), True, None),
        (MessageType.TEXT, "行情更新", (), False, MessageType.TEXT),
        (MessageType.TEXT, "推销广告", (), True, None),
        (MessageType.IMAGE, "", ("BTC",), True, MessageType.IMAGE),
        (MessageType.IMAGE, "", ("BTC",), False, None),
        (MessageType.MIXED, "BTC突破新高", ("BTC",), True, MessageType.MIXED),
        (MessageType.MIXED, "BTC突破新高", ("BTC",), False, MessageType.TEXT),
        (MessageType.MIXED, "未命中", ("BTC",), True, None),
        (MessageType.MIXED, "未命中", ("BTC",), False, None),
        (MessageType.IMAGE, "", (), True, MessageType.IMAGE),
        (MessageType.IMAGE, "", (), False, None),
    ],
)
def test_br03_decision_table(
    kind: MessageType,
    text: str,
    includes: tuple[str, ...],
    allow_image: bool,
    expected: MessageType | None,
) -> None:
    rule = replace(
        RULE,
        speaker_whitelist=("zhang",),
        include_keywords=includes,
        exclude_keywords=("付费", "广告"),
        allow_image=allow_image,
    )
    result = filter_message(rule, make_message(kind, text), SOURCE)
    if expected is None:
        assert result is None
    else:
        assert result is not None
        assert result.msg_type == expected
        assert result.raw_text == text
        assert result.image_assets == (
            IMAGES if expected in (MessageType.IMAGE, MessageType.MIXED) else ()
        )


def test_image_gate_ignores_keywords_and_image_metadata() -> None:
    image = make_message(MessageType.IMAGE, "")
    rule = replace(RULE, include_keywords=("美元",), exclude_keywords=("BTC", "广告"))
    assert filter_message(rule, image, SOURCE) == image
    mixed = replace(image, msg_type=MessageType.MIXED, raw_text="行情")
    assert filter_message(replace(RULE, include_keywords=("BTC",)), mixed, SOURCE) is None


def test_exclusions_alone_match_exact_case() -> None:
    rule = replace(RULE, exclude_keywords=("BTC",))
    message = make_message(MessageType.TEXT, "btc")
    assert filter_message(rule, message, SOURCE) == message
    assert filter_message(rule, replace(message, raw_text="今日BTC"), SOURCE) is None


def test_ac08_stripping_images_is_local_to_one_rule() -> None:
    message = make_message(MessageType.MIXED, " BTC突破新高\r\n第二行 ")
    no_images = replace(RULE, include_keywords=("BTC",), allow_image=False)
    assert filter_message(no_images, message, SOURCE) == replace(
        message, msg_type=MessageType.TEXT, image_assets=()
    )
    assert message.msg_type == MessageType.MIXED and message.image_assets == IMAGES
    assert filter_message(RULE, message, SOURCE) == message


@pytest.mark.parametrize(
    ("white", "black", "sender", "passes"),
    [
        ((), (), "zhao", True),
        ((), ("wang",), "wang", False),
        ((), ("wang",), "zhao", True),
        (("zhang",), (), "li", False),
        (("zhang",), ("li",), "zhang", True),
        (("zhang",), ("zhang",), "zhang", False),
        (("bot",), (), "bot", False),
        ((), (), "agent", False),
        (("张三",), (), "li", False),  # Same display name, different sender ID.
    ],
)
@pytest.mark.parametrize("kind", [MessageType.TEXT, MessageType.IMAGE])
def test_speaker_gate_precedes_content(
    white: tuple[str, ...],
    black: tuple[str, ...],
    sender: str,
    passes: bool,
    kind: MessageType,
) -> None:
    rule = replace(
        RULE,
        speaker_whitelist=white,
        speaker_blacklist=black,
        include_keywords=("BTC",),
    )
    message = make_message(kind, "" if kind == MessageType.IMAGE else "BTC", sender)
    assert filter_message(rule, message, SOURCE) == (message if passes else None)


@pytest.mark.parametrize(
    "source_type", [SourceType.NICHE_WEB_API, SourceType.NICHE_WEB_BROWSER]
)
def test_speakerless_web_sources_still_apply_content_rules(
    source_type: SourceType,
) -> None:
    web = replace(SOURCE, source_type=source_type)
    rule = replace(RULE, speaker_whitelist=("zhang",), include_keywords=("BTC",))
    message = make_message(MessageType.TEXT, "BTC", sender="")
    assert filter_message(rule, message, web) == message
    assert filter_message(rule, replace(message, raw_text="btc"), web) is None


@pytest.mark.parametrize(
    "kind",
    [
        MessageType.TEXT,
        MessageType.LINK,
        MessageType.CARD_DOWNGRADED,
        MessageType.QUOTE_DOWNGRADED,
    ],
)
def test_textlike_messages_use_literal_substrings(kind: MessageType) -> None:
    rule = replace(RULE, include_keywords=("B.C", "美元"))
    for text in ("前B.C后", "美元走势"):
        message = make_message(kind, text)
        assert filter_message(rule, message, SOURCE) == message
    for text in ("BTC", "b.c", "美联储加息"):
        assert filter_message(rule, make_message(kind, text), SOURCE) is None


@pytest.mark.parametrize(
    ("rule", "field", "entry"),
    [
        (
            replace(RULE, include_keywords=("BTC",), exclude_keywords=("BTC",)),
            "include_keywords",
            "BTC",
        ),
        (
            replace(RULE, speaker_whitelist=("zhang",), speaker_blacklist=("zhang",)),
            "speaker_blacklist",
            "zhang",
        ),
    ],
)
def test_conflict_identifies_rule_field_and_entry(
    rule: ForwardRule, field: str, entry: str
) -> None:
    with pytest.raises(ValueError) as error:
        validate_filter_rule(rule)
    for detail in (rule.rule_id, field, entry):
        assert detail in str(error.value)


def test_conflicts_require_exact_equality_and_matching_remains_case_sensitive() -> None:
    rule = replace(
        RULE,
        include_keywords=("BTC",),
        exclude_keywords=("btc", "BT"),
        speaker_whitelist=("Zhang",),
        speaker_blacklist=("zhang",),
    )
    validate_filter_rule(rule)
    message = make_message(MessageType.TEXT, "BTC", sender="Zhang")
    assert filter_message(rule, message, SOURCE) == message
    assert filter_message(rule, replace(message, sender_id="zhang"), SOURCE) is None
