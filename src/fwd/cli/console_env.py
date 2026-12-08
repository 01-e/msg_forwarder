"""Whitelist and conservative line editing for the console's dotenv file."""

import ipaddress
import os
import re
import secrets
from collections.abc import Mapping
from email.headerregistry import Address
from io import StringIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from dotenv.parser import Binding, parse_stream

from fwd.adapters.alerts.admin_smtp import AdminSmtpConfig
from fwd.adapters.config_files import file_lock, private_bytes, replace_config
from fwd.adapters.feishu_dom import messenger_url
from fwd.application.config_service import ConfigError
from fwd.cli.console_validation import FieldError

RECEIPT_KEY = "FEISHU_RECEIPT_HMAC_KEY"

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
    RECEIPT_KEY,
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
        RECEIPT_KEY,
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
_EMAIL = re.compile(r"[^@\s<>]+@[^@\s<>.]+(?:\.[^@\s<>.]+)+")
_HOSTNAME = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.?"
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
_ID_FIELDS = frozenset(
    {"FEISHU_APP_ID", "FEISHU_SENDER_ACCOUNT_ID", "FEISHU_DELIVERY_TARGET_ID"}
)
_PATH_FIELDS = frozenset({"FWD_MEDIA_ROOT", "FWD_LOG_PATH"})
_SMTP_REQUIRED = ("ADMIN_SMTP_HOST", "ADMIN_SMTP_PORT", "ADMIN_EMAIL_FROM", "ADMIN_EMAIL_TO")
_SMTP_AUTH = ("ADMIN_SMTP_USERNAME", "ADMIN_SMTP_PASSWORD")
_INTEGER_RANGES = {
    "ADMIN_SMTP_PORT": (1, 65535, "端口必须是 1–65535 之间的整数，或留空清除"),
    "FEISHU_MEMORY_LIMIT_BYTES": (
        64 * 1024**2,
        64 * 1024**3,
        "必须是 67108864–68719476736（64 MiB–64 GiB）之间的整数字节数，或留空清除",
    ),
}
# Clearing these removes the assignment so startup falls back to the default.
CLEARABLE_FIELDS = frozenset(_INTEGER_RANGES)


def _bindings(text: str) -> tuple[Binding, ...]:
    rows = tuple(parse_stream(StringIO(text)))
    if any(row.error for row in rows):
        raise ConfigError("Invalid .env syntax")
    return rows


def effective_env(text: str, overrides: Mapping[str, str]) -> dict[str, str]:
    _bindings(text)
    file_values = dotenv_values(stream=StringIO(text))
    return merge_env({
        name: value for name, value in file_values.items() if value is not None
    }, overrides)


def merge_env(file_values: Mapping[str, str], overrides: Mapping[str, str]) -> dict[str, str]:
    env = dict(file_values) | dict(overrides)
    if not env.get(RECEIPT_KEY, "").strip() and RECEIPT_KEY in file_values:
        env[RECEIPT_KEY] = file_values[RECEIPT_KEY]
    return env


def process_env() -> dict[str, str]:
    return dict(os.environ)


def _value(name: str, value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 8192
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or "\u0024{" in value
    ):
        raise FieldError(f"{name}：必须是单行文本，且不能包含变量插值")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise FieldError(f"{name}：包含无法编码的字符") from None
    reason = _invalid(name, value) if value else None
    if reason is not None:
        raise FieldError(f"{name}：{reason}")
    return value


def _https_url(value: str) -> bool:
    try:
        httpx.URL(value)
        url = urlsplit(value)
        port = url.port
    except (ValueError, httpx.InvalidURL):
        return False
    return (
        url.scheme == "https"
        and bool(url.hostname)
        and url.username is None
        and not any(char.isspace() for char in value)
        and (port is None or 1 <= port <= 65535)
    )


def _host(value: str) -> bool:
    try:
        ipaddress.ip_address(value.removeprefix("[").removesuffix("]"))
    except ValueError:
        pass
    else:
        return True
    return (
        len(value) <= 253
        and _HOSTNAME.fullmatch(value) is not None
        and not re.fullmatch(r"[0-9.]+", value)
    )


def _valid_email(value: str) -> bool:
    if not _EMAIL.fullmatch(value):
        return False
    try:
        address = Address(addr_spec=value)
    except Exception:
        return False
    return bool(address.username and address.domain and address.addr_spec == value)


def _invalid(name: str, value: str) -> str | None:
    """Return a static reason when a nonempty whitelisted value is unusable."""
    if name in SECRET_FIELDS and not value.strip():
        return "不能是纯空白（不修改请留空）"
    if name in _INTEGER_RANGES:
        low, high, reason = _INTEGER_RANGES[name]
        digits = value.lstrip("0") or "0"
        if not re.fullmatch(r"[0-9]+", value) or len(digits) > len(str(high)) or not low <= int(digits) <= high:
            return reason
    elif name == "ADMIN_SMTP_TLS_MODE":
        if value not in {"implicit", "starttls"}:
            return "只能是 implicit、starttls 或留空"
    elif name == RECEIPT_KEY:
        if len(value.encode("utf-8")) < 32:
            return "至少需要 32 字节"
    elif name == "FEISHU_WEB_HOME_URL":
        try:
            messenger_url(value)
        except ValueError:
            return "必须是飞书 /next/messenger/ 消息页地址"
    elif name.endswith("_WEBHOOK_URL"):
        if not _https_url(value):
            return "必须是以 https:// 开头、包含主机名的合法 URL"
        if (
            name == "FEISHU_DELIVERY_WEBHOOK_URL"
            and "/open-apis/bot/hook/" in urlsplit(value).path
        ):
            return "不支持旧版 /open-apis/bot/hook/ 地址，请改用 v2 Webhook"
    elif name in {"ADMIN_EMAIL_FROM", "ADMIN_EMAIL_TO"}:
        if not _valid_email(value):
            return "必须是合法邮箱地址（如 ops@example.com）"
    elif name == "ADMIN_SMTP_HOST":
        if not _host(value):
            return "必须是合法主机名、IPv4 或 IPv6 地址"
    elif name in _ID_FIELDS:
        if not _IDENTIFIER.fullmatch(value):
            return "只能包含字母、数字、下划线和连字符"
    elif name in _PATH_FIELDS:
        if not value.strip() or value != value.strip():
            return "路径不能是纯空白，也不能有首尾空格"
    return None


def admin_alert_config(env: Mapping[str, str]) -> tuple[str | None, AdminSmtpConfig | None]:
    """Parse the effective administrator channels for startup and Web preflight."""
    webhook = env.get("ADMIN_FEISHU_WEBHOOK_URL") or None
    if webhook and (not _https_url(webhook) or not _host(urlsplit(webhook).hostname or "")):
        raise FieldError("ADMIN_FEISHU_WEBHOOK_URL：必须是包含合法主机名的 HTTPS 地址")
    mode = env.get("ADMIN_SMTP_TLS_MODE", "").strip().lower()
    if mode not in ("", "implicit", "starttls"):
        raise ConfigError("Invalid ADMIN_SMTP_TLS_MODE. Expected implicit or starttls.")
    if not mode and not any(env.get(name) for name in (*_SMTP_REQUIRED, *_SMTP_AUTH)):
        return webhook, None
    for name in (*_SMTP_REQUIRED, *_SMTP_AUTH):
        value = env.get(name)
        if value and (reason := _invalid(name, value)):
            raise FieldError(f"{name}：{reason}")
    missing = [name for name in _SMTP_REQUIRED if not env.get(name)]
    if missing:
        raise FieldError("SMTP 可整组留空。启用时缺少 " + "、".join(missing))
    username, password = (env.get(name) or None for name in _SMTP_AUTH)
    if (username is None) != (password is None):
        raise FieldError("ADMIN_SMTP_USERNAME 和 ADMIN_SMTP_PASSWORD 须同时填写或同时留空")
    port = int(env["ADMIN_SMTP_PORT"].lstrip("0"))
    return webhook, AdminSmtpConfig(
        host=env["ADMIN_SMTP_HOST"], port=port,
        from_addr=env["ADMIN_EMAIL_FROM"], to_addr=env["ADMIN_EMAIL_TO"],
        username=username, password=password,
        tls_mode="implicit" if mode == "implicit" or (not mode and port == 465) else "starttls",
    )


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
    cleared: set[str] = set()
    for name, value in requested.items():
        if name not in ENV_FIELDS:
            raise FieldError("存在不在可编辑白名单内的环境变量")
        if name == RECEIPT_KEY and (value is None or value == ""):
            continue
        if name in FIXED_FIELDS or name in overrides:
            raise FieldError(f"{name}：由进程启动参数或环境变量控制，不能在网页中修改")
        if name in SECRET_FIELDS and (value is None or value == ""):
            continue
        if name in CLEARABLE_FIELDS and value == "":
            cleared.add(name)
            continue
        updates[name] = _value(name, value)
    current = {row.key: row.value for row in rows if row.key is not None}
    current_key = current.get(RECEIPT_KEY) or ""
    if "${" in current_key:
        current_key = dotenv_values(stream=StringIO(text)).get(RECEIPT_KEY) or ""
    if RECEIPT_KEY not in updates and not current_key.strip():
        updates[RECEIPT_KEY] = secrets.token_hex(32)
    cleared &= current.keys()
    if not updates and not cleared:
        return text

    updates = {
        name: value for name, value in updates.items() if current.get(name) != value
    }
    output = "".join(
        ""
        if row.key is not None and row.key in cleared
        else _assignment(row.original.string, updates[row.key])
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
    if any(parsed.get(name) != value for name, value in updates.items()) or any(
        name in parsed for name in cleared
    ):
        raise FieldError("无法安全地写入更新后的 .env 内容")
    return output


def initialize_receipt_key(path: Path) -> str:
    original = private_bytes(path)
    text = (original or b"").decode("utf-8")
    key = effective_env(text, {}).get(RECEIPT_KEY, "")
    if key.strip():
        return key
    with file_lock(path.parent / ".fwd-console.lock"):
        original = private_bytes(path)
        text = (original or b"").decode("utf-8")
        updated = edit_env(text, {}, {})
        key = effective_env(updated, {}).get(RECEIPT_KEY, "")
        if not key.strip():
            raise ConfigError("Cannot initialize receipt signing key")
        replace_config(path, updated.encode("utf-8"), expected=(original,))
        return key
