"""Encrypted SMTP fallback for administrator alerts."""

import asyncio
import math
import socket
import ssl
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from email.headerregistry import Address
from email.message import EmailMessage, Message
from typing import Literal, Protocol

import aiosmtplib
from aiosmtplib import errors
from aiosmtplib.response import SMTPResponse
from aiosmtplib.typing import SMTPTokenGenerator, SocketPathType

from fwd.domain.masking import mask_text


class SmtpSend(Protocol):
    async def __call__(
        self,
        message: EmailMessage | Message | str | bytes,
        /,
        *,
        sender: str | None = None,
        recipients: str | Sequence[str] | None = None,
        mail_options: Sequence[str] | None = None,
        rcpt_options: Sequence[str] | None = None,
        hostname: str | None = "localhost",
        port: int | None = None,
        username: str | bytes | None = None,
        password: str | bytes | None = None,
        oauth_token_generator: SMTPTokenGenerator | None = None,
        local_hostname: str | None = None,
        source_address: tuple[str, int] | None = None,
        timeout: float | None = 60,
        use_tls: bool = False,
        start_tls: bool | None = None,
        validate_certs: bool = True,
        client_cert: str | None = None,
        client_key: str | None = None,
        tls_context: ssl.SSLContext | None = None,
        cert_bundle: str | None = None,
        socket_path: SocketPathType | None = None,
        sock: socket.socket | None = None,
    ) -> tuple[dict[str, SMTPResponse], str]: ...


class AdminSmtpAlertError(Exception):
    """Safe failure stage and, when available, the numeric SMTP reply code."""


def _mailbox(value: str) -> str:
    if any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("invalid mailbox")
    bare = value.strip()
    try:
        address = Address(addr_spec=bare)
    except Exception:
        address = None
    if (
        not address
        or not address.username
        or not address.domain
        or address.addr_spec != bare
    ):
        raise ValueError("invalid mailbox")
    return bare


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class AdminSmtpConfig:
    host: str
    port: int
    from_addr: str
    to_addr: str
    username: str | None = None
    password: str | None = None
    tls_mode: Literal["implicit", "starttls"] = "starttls"
    subject: str = "消息转发系统管理员告警"
    timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.host or any(
            c.isspace() or unicodedata.category(c) == "Cc" for c in self.host
        ):
            raise ValueError("invalid host")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("invalid port")
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("invalid timeout")
        if self.tls_mode not in ("implicit", "starttls"):
            raise ValueError("invalid TLS mode")
        if "\r" in self.subject or "\n" in self.subject or not self.subject.strip():
            raise ValueError("invalid subject")
        if (
            (self.username is None) != (self.password is None)
            or (self.username is not None and not self.username.strip())
            or self.password == ""
        ):
            raise ValueError("invalid authentication configuration")
        object.__setattr__(self, "from_addr", _mailbox(self.from_addr))
        object.__setattr__(self, "to_addr", _mailbox(self.to_addr))

    def __repr__(self) -> str:
        return (
            f"AdminSmtpConfig(tls_mode={self.tls_mode!r}, timeout_s={self.timeout_s!r})"
        )


def _failure(exc: Exception) -> AdminSmtpAlertError:
    code = exc.code if isinstance(exc, errors.SMTPResponseException) else None
    if isinstance(exc, TimeoutError):
        stage = "timeout"
    elif (
        isinstance(exc, ssl.SSLError)
        or isinstance(exc.__cause__, ssl.SSLError)
        or (
            type(exc) is errors.SMTPException
            and exc.message == "SMTP STARTTLS extension not supported by server."
        )
        or (type(exc) is errors.SMTPResponseException and code == 454)
    ):
        stage = "tls_error"
    elif isinstance(exc, errors.SMTPAuthenticationError):
        stage = "auth_failed"
    elif isinstance(exc, (errors.SMTPRecipientsRefused, errors.SMTPRecipientRefused)):
        stage = "recipients_refused"
        if isinstance(exc, errors.SMTPRecipientsRefused) and len(exc.recipients) == 1:
            code = exc.recipients[0].code
    elif isinstance(exc, errors.SMTPDataError):
        stage = "data_error"
    elif isinstance(exc, OSError):
        stage = "connect_error"
    else:
        stage = "smtp_error"
    return (
        AdminSmtpAlertError(stage, code)
        if type(code) is int
        else AdminSmtpAlertError(stage)
    )


class AdminSmtpAlertAdapter:
    def __init__(
        self, *, config: AdminSmtpConfig, send: SmtpSend = aiosmtplib.send
    ) -> None:
        self._config = config
        self._send = send

    def __repr__(self) -> str:
        return f"AdminSmtpAlertAdapter(config={self._config!r})"

    async def send_alert(self, *, redacted_text: str) -> None:
        config = self._config
        try:
            safe = mask_text(redacted_text)
            if config.password:
                safe = safe.replace(config.password, "****")
            message = EmailMessage()
            message["From"] = config.from_addr
            message["To"] = config.to_addr
            message["Subject"] = config.subject
            # The bytes form also preserves the absence of a final newline.
            message.set_content(
                safe.encode("utf-8"),
                maintype="text",
                subtype="plain",
                params={"charset": "utf-8"},
                cte="base64",
            )
            async with asyncio.timeout(config.timeout_s):
                refused, _ = await self._send(
                    message,
                    sender=config.from_addr,
                    recipients=[config.to_addr],
                    hostname=config.host,
                    port=config.port,
                    username=config.username,
                    password=config.password,
                    timeout=config.timeout_s,
                    validate_certs=True,
                    use_tls=config.tls_mode == "implicit",
                    start_tls=config.tls_mode == "starttls",
                )
        except Exception as exc:
            failure = _failure(exc)
        else:
            if not refused:
                return
            reply = refused.get(config.to_addr)
            if reply is not None and type(reply.code) is int:
                raise AdminSmtpAlertError("recipients_refused", reply.code)
            raise AdminSmtpAlertError("recipients_refused")
        raise failure
