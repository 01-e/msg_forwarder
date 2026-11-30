"""Whitelist and conservative line editing for the console's dotenv file."""

import os
import re
from collections.abc import Mapping
from io import StringIO
from urllib.parse import urlsplit

from dotenv import dotenv_values
from dotenv.parser import Binding, parse_stream

from fwd.adapters.feishu_dom import messenger_url
from fwd.application.config_service import ConfigError

ENV_FIELDS = (
    "FWD_DEPLOYMENT",
    "FWD_DB_PATH",
    "FWD_MEDIA_ROOT",
    "FWD_LOG_PATH",
    "FEISHU_WEB_HOME_URL",
    "FEISHU_MEMORY_LIMIT_BYTES",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_SENDER_ACCOUNT_ID",
    "FEISHU_DELIVERY_TARGET_ID",
    "FEISHU_DELIVERY_WEBHOOK_URL",
    "FEISHU_RECEIPT_HMAC_KEY",
    "ADMIN_FEISHU_WEBHOOK_URL",
    "ADMIN_SMTP_HOST",
    "ADMIN_SMTP_PORT",
    "ADMIN_SMTP_TLS_MODE",
    "ADMIN_SMTP_USERNAME",
    "ADMIN_SMTP_PASSWORD",
    "ADMIN_EMAIL_FROM",
    "ADMIN_EMAIL_TO",
)
SECRET_FIELDS = frozenset(
    {
        "FEISHU_APP_SECRET",
        "FEISHU_DELIVERY_WEBHOOK_URL",
        "FEISHU_RECEIPT_HMAC_KEY",
        "ADMIN_FEISHU_WEBHOOK_URL",
        "ADMIN_SMTP_USERNAME",
        "ADMIN_SMTP_PASSWORD",
    }
)
FIXED_FIELDS = frozenset({"FWD_DEPLOYMENT", "FWD_DB_PATH"})
_KEY_PREFIX = re.compile(
    r"\A(?P<key>\s*(?:export[ \t]+)?(?:'[^']+'|[^=\s]+)[ \t]*)(?P<equals>=[ \t]*)?"
)
_QUOTED_VALUE = re.compile(r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")""", re.S)
_EMAIL = re.compile(r"[^@\s<>]+@[^@\s<>]+")
_HOST = re.compile(r"[a-zA-Z0-9.:_-]+")


def _bindings(text: str) -> tuple[Binding, ...]:
    rows = tuple(parse_stream(StringIO(text)))
    if any(row.error for row in rows):
        raise ConfigError("Invalid .env syntax")
    return rows


def effective_env(text: str, overrides: Mapping[str, str]) -> dict[str, str]:
    _bindings(text)
    file_values = dotenv_values(stream=StringIO(text))
    return {
        name: value for name, value in file_values.items() if value is not None
    } | dict(overrides)


def process_env() -> dict[str, str]:
    return dict(os.environ)


def _value(name: str, value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 8192
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or "\u0024{" in value
    ):
        raise ConfigError(f"{name}: expected a single-line literal value")
    try:
        value.encode("utf-8")
        if name in {"FEISHU_MEMORY_LIMIT_BYTES", "ADMIN_SMTP_PORT"}:
            maximum = 65535 if name == "ADMIN_SMTP_PORT" else 2**63 - 1
            if not re.fullmatch(r"[0-9]+", value) or not 1 <= int(value) <= maximum:
                raise ValueError
        elif name == "ADMIN_SMTP_TLS_MODE":
            if value not in {"", "implicit", "starttls"}:
                raise ValueError
        elif (
            name == "FEISHU_RECEIPT_HMAC_KEY"
            and value
            and len(value.encode("utf-8")) < 32
        ):
            raise ValueError
        elif name == "FEISHU_WEB_HOME_URL" and value:
            messenger_url(value)
        elif name.endswith("_WEBHOOK_URL") and value:
            url = urlsplit(value)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or any(char.isspace() for char in value)
                or (url.port is not None and not 1 <= url.port <= 65535)
            ):
                raise ValueError
        elif (
            name in {"ADMIN_EMAIL_FROM", "ADMIN_EMAIL_TO"}
            and value
            and not _EMAIL.fullmatch(value)
        ):
            raise ValueError
        elif name == "ADMIN_SMTP_HOST" and value and not _HOST.fullmatch(value):
            raise ValueError
        elif name in {
            "FEISHU_APP_ID",
            "FEISHU_SENDER_ACCOUNT_ID",
            "FEISHU_DELIVERY_TARGET_ID",
        }:
            if any(char.isspace() for char in value):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ConfigError(f"{name}: invalid value") from None
    return value


def _quoted(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _assignment(original: str, value: str) -> str:
    prefix = _KEY_PREFIX.match(original)
    if prefix is None:
        raise ConfigError("Cannot safely edit the selected .env assignment")
    tail = original[prefix.end() :]
    quoted = _QUOTED_VALUE.match(tail)
    if quoted is not None:
        suffix = tail[quoted.end() :]
    else:
        comment = re.search(r"[ \t]+#|^#", tail)
        suffix = (
            tail[comment.start() :] if comment else tail[len(tail.rstrip(" \t\r\n")) :]
        )
        if suffix.startswith("#"):
            suffix = " " + suffix
    return prefix["key"] + (prefix["equals"] or "=") + _quoted(value) + suffix


def edit_env(
    text: str, requested: Mapping[str, object], overrides: Mapping[str, str]
) -> str:
    rows = _bindings(text)
    updates: dict[str, str] = {}
    for name, value in requested.items():
        if name not in ENV_FIELDS:
            raise ConfigError("Unknown environment field")
        if name in FIXED_FIELDS or name in overrides:
            raise ConfigError(f"{name}: controlled by process startup")
        if name in SECRET_FIELDS and (value is None or value == ""):
            continue
        updates[name] = _value(name, value)
    if not updates:
        return text

    current = {row.key: row.value for row in rows if row.key is not None}
    updates = {
        name: value for name, value in updates.items() if current.get(name) != value
    }
    output = "".join(
        _assignment(row.original.string, updates[row.key])
        if row.key is not None and row.key in updates
        else row.original.string
        for row in rows
    )
    newline = "\r\n" if "\r\n" in text else "\n"
    for name, value in updates.items():
        if name not in current:
            if output and not output.endswith(("\r", "\n")):
                output += newline
            output += f"{name}={_quoted(value)}{newline}"
    parsed = dotenv_values(stream=StringIO(output), interpolate=False)
    if any(parsed.get(name) != value for name, value in updates.items()):
        raise ConfigError("Cannot safely encode the updated .env values")
    return output
