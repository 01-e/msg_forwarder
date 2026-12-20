"""Outbound delivery and mutation contracts (BR-02 and BR-04)."""

import re
from typing import Protocol

from fwd.domain.masking import mask_text
from fwd.domain.models import ForwardTarget, SenderCapabilities, SourceMessage


class SendRetryable(Exception):
    """Confirmed zero delivery. Retry after two seconds, up to three retries."""


class SendRejected(Exception):
    """Permanent rejection before delivery. Dead-letter and send a redacted admin alert."""


class SendAccountOffline(Exception):
    """Confirmed zero delivery due to a disconnected sending account.

    Record an account-only session event and keep the delivery pending without
    consuming a retry. Pause this account's queue until its session recovers.
    """


class SendOutcomeUnknown(Exception):
    """Some or all content may have arrived, including a confirmed partial send.

    Immediately leave SENDING for DEAD_LETTER, retain redacted diagnostics and
    alert the administrator. Never automatically resend, including on recovery.
    """


# These diagnostics are produced by the adapters themselves. Remote response text
# and third-party exception arguments are never part of a delivery diagnostic.
_STATUS_STAGES = frozenset({"business_code", "http_status", "token", "upload", "send"})
_DRAFT_REJECTIONS = {
    "draft: existing_draft": "目标群存在未发送残留草稿，已跳过发送，请人工检查清空",
    "draft: editor_not_ready": "目标群编辑器未就绪",
    "draft: placeholder_missing": "无法确认目标群输入框为空",
    "draft: upload_modal_present": "目标群存在未关闭的上传窗口",
    "draft: chat_not_writable": "目标群当前不可发言",
    "draft: draft_verification_failed": "草稿内容校验失败",
    "draft: send_button_disabled": "发送按钮不可用",
    "draft: identity_changed": "账号、租户或目标会话校验失败",
}
_SEND_STAGES = _STATUS_STAGES | {
    "account", "connect", "connection_timeout", "destination", "empty_message",
    "invalid_asset", "invalid_payload", "invalid_receipt", "legacy_webhook",
    "message_id", "missing_endpoint", "missing whole-delivery receipt",
    "payload_too_large", "read_image", "sender_type", "text_required", "timeout",
    "tls_certificate", "transport", "channel does not support images",
    "source images unavailable", "preflight: route",
} | {
    f"{stage}: {outcome}"
    for stage in ("preflight", "navigation", "draft", "publication")
    for outcome in ("authentication required", "rejected", "unavailable", "unconfirmed")
}
_SINGLE_CREDENTIAL = re.compile(r"(?:token|password|secret)=[A-Za-z0-9._~+/*=-]+", re.IGNORECASE)


def credential_error_summary(error: Exception) -> str | None:
    """Preserve a single labeled value in masked form, without any exception prose."""
    args = error.args
    if len(args) == 1 and type(args[0]) is str and _SINGLE_CREDENTIAL.fullmatch(args[0]):
        return mask_text(args[0])
    return None


def send_error_summary(error: SendRetryable | SendRejected | SendAccountOffline | SendOutcomeUnknown) -> str:
    """Read only recognized stage names and numeric protocol status codes."""
    if error.args:
        stage = error.args[0]
        if isinstance(error, SendRejected) and type(stage) is str and stage in _DRAFT_REJECTIONS:
            return f"{stage} {_DRAFT_REJECTIONS[stage]}"
        if type(stage) is str and stage in _SEND_STAGES:
            if len(error.args) == 2 and stage in _STATUS_STAGES and type(error.args[1]) is int:
                return f"{stage} ({error.args[1]})"
            return stage
    return credential_error_summary(error) or "adapter failure"


class MutationRejected(Exception):
    """The channel definitively rejected or does not support this mutation."""


class MutationOutcomeUnknown(Exception):
    """The remote result is unconfirmed (e.g. timeout, disconnect, server error)."""


class SenderAdapter(Protocol):
    """Edit and recall use the original account and an opaque whole-delivery receipt.

    Return normally when the desired state is confirmed, including an idempotent
    replay. Raise MutationRejected only for a definitive failure. Report an
    indeterminate remote outcome as MutationOutcomeUnknown so it can be retried.
    """

    @property
    def capabilities(self) -> SenderCapabilities:
        """Capabilities used by the dispatcher and mutation service."""
        ...

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str | None:
        """Send one delivery, combining text and images when supported.

        Otherwise send the text first, then the images in source order. On
        confirmed completion return an opaque whole-delivery receipt, or None
        for a channel that supplies no ID and supports neither edit nor recall.
        Raise SendRetryable, SendRejected or SendAccountOffline only when no
        part was delivered. Any partial or uncertain delivery, including a
        missing required receipt, raises SendOutcomeUnknown.

        Use a fixed diagnostic stage and an optional numeric protocol status
        in these exceptions. Do not pass through upstream response text or
        client exception messages.
        """
        ...

    async def edit(
        self, target: ForwardTarget, downstream_msg_id: str, message: SourceMessage
    ) -> None:
        """Replace the delivered content with the latest filtered snapshot, or raise."""
        ...

    async def recall(self, target: ForwardTarget, downstream_msg_id: str) -> None:
        """Withdraw the identified delivery, raising if it cannot be withdrawn."""
        ...
