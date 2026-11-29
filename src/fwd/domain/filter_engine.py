"""Per-rule validation and message filtering for BR-03."""

from dataclasses import replace

from fwd.domain.models import (
    ForwardRule,
    MessageType,
    SourceChannel,
    SourceMessage,
    SourceType,
)


def validate_filter_rule(rule: ForwardRule) -> None:
    """Raise ValueError with the conflicting entries before a rule is accepted."""
    for label, allowed, denied in (
        (
            "include_keywords / exclude_keywords",
            rule.include_keywords,
            rule.exclude_keywords,
        ),
        (
            "speaker_whitelist / speaker_blacklist",
            rule.speaker_whitelist,
            rule.speaker_blacklist,
        ),
    ):
        overlap = set(allowed).intersection(denied)
        if overlap:
            raise ValueError(
                f"Rule {rule.rule_id}: {label} conflict: {sorted(overlap)!r}"
            )


def filter_message(
    rule: ForwardRule, message: SourceMessage, source: SourceChannel
) -> SourceMessage | None:
    """Filter one source message for one rule. None means no delivery."""
    sender = message.sender_id
    if sender in source.own_account_ids:
        return None
    if source.source_type == SourceType.FEISHU_CHAT:
        if sender in rule.speaker_blacklist:
            return None
        if rule.speaker_whitelist and sender not in rule.speaker_whitelist:
            return None

    if message.msg_type == MessageType.IMAGE:
        return message if rule.allow_image else None

    text = message.raw_text
    if rule.include_keywords:
        if not any(term in text for term in rule.include_keywords):
            return None
    elif any(term in text for term in rule.exclude_keywords):
        return None

    if message.msg_type == MessageType.MIXED and not rule.allow_image:
        return replace(message, msg_type=MessageType.TEXT, image_assets=())
    return message
