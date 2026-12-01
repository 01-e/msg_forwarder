"""Web configuration preflight with field-level Chinese diagnostics.

The console layers these checks over the shared CLI validators. Messages name the
field path and a static reason only; submitted values are never echoed.
"""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from fwd.adapters.feishu_dom import messenger_url, native_id
from fwd.adapters.senders.feishu_webhook import WebhookEndpoint
from fwd.application.config_service import ConfigError
from fwd.application.maintenance_service import validate_active_window
from fwd.cli.deployment_config import _Document
from fwd.domain.models import (
    DispatchMode,
    EnableStatus,
    SenderType,
    SourceType,
)
from fwd.ports.sender_adapter import SendRejected


class FieldError(ConfigError):
    """A console diagnostic that is already localized."""


_SECTIONS = {
    "webhooks": "Webhook 绑定",
    "app_bot_destinations": "应用机器人目标",
    "real_accounts": "真人发送账号",
    "conversations": "真人目标会话",
    "source_conversations": "源会话映射",
    "target_conversations": "目标会话映射",
    "feishu_home_url": "飞书消息页入口",
    "customers": "客户",
    "sources": "采集源",
    "rules": "转发线路",
    "targets": "投递目标",
}
_FIELDS = {
    "target_id": "目标别名",
    "sender_account_id": "发送账号别名",
    "webhook_url": "Webhook 地址",
    "secret": "签名密钥",
    "receive_id": "OpenAPI chat_id",
    "receive_id_type": "接收 ID 类型",
    "user_data_dir": "浏览器配置目录",
    "expected_account_id": "原生账号 ID",
    "url": "消息页地址",
    "conversation_id": "实际会话 ID",
    "sender_type": "投递通道",
    "customer_id": "客户 ID",
    "customer_name": "客户名称",
    "status": "状态",
    "source_id": "采集源别名",
    "source_type": "来源类型",
    "target_endpoint": "会话 ID 或来源地址",
    "auth_profile_path": "浏览器配置目录",
    "own_account_ids": "自有账号 ID",
    "heartbeat_interval_sec": "心跳间隔（秒）",
    "silent_alert_hours": "断流告警间隔（小时）",
    "active_window": "活跃时间",
    "rule_id": "规则 ID",
    "dispatch_mode": "调度模式",
    "include_keywords": "包含关键词",
    "exclude_keywords": "排除关键词",
    "speaker_whitelist": "发言人白名单",
    "speaker_blacklist": "发言人黑名单",
    "serial_interval_ms": "串行间隔（毫秒）",
    "allow_image": "转发图片",
}
_ENUMS: dict[str, Sequence[str]] = {
    "sender_type": [item.value for item in SenderType],
    "status": [item.value for item in EnableStatus],
    "source_type": [item.value for item in SourceType],
    "dispatch_mode": [item.value for item in DispatchMode],
}
_LISTS = ("include_keywords", "exclude_keywords", "speaker_whitelist", "speaker_blacklist")
_NONEMPTY = {"webhook_url", "secret", "user_data_dir", "url", "feishu_home_url"}
_KEYED = {"app_bot_destinations", "real_accounts", "source_conversations"}
_TYPES = {"str": "文本", "int": "整数", "bool": "布尔值（true 或 false）"}
_PATH = re.compile(
    r"(?P<path>[a-z_]+(?:\[\d+\])?(?:\.[a-z_]+(?:\[\d+\])?)*) "
    r"(?P<reason>must be a list|has an invalid enum value|"
    r"must be a nonnegative SQLite integer|is required|must not be blank|"
    r"contains an unknown or runtime-managed field|must be a mapping|"
    r"has a duplicate ID|must be (?P<type>str|int|bool))"
)
_STATIC = {
    "Invalid .env syntax": ".env 语法错误",
    "Cannot safely edit the selected .env assignment": "无法安全地修改 .env 中的这一行",
    "Invalid administrator alert configuration": "管理员告警配置不完整或无效（需配置飞书告警地址及完整 SMTP 发信参数）",
    "Invalid ADMIN_SMTP_TLS_MODE. Expected implicit or starttls.": "ADMIN_SMTP_TLS_MODE 只能是 implicit、starttls 或留空",
    "Invalid YAML syntax": "YAML 语法错误",
    "Expected a mapping with customers, sources and rules": "规则配置必须且只能包含 customers、sources、rules 三部分",
    "Each rule requires a nonempty list of distinct target IDs": "每条转发线路至少需要一个投递目标，且目标别名不能重复",
    "Missing webhook target binding": "转发线路的 Webhook 投递目标在部署配置中缺少对应绑定",
    "Invalid webhook target binding": "Webhook 投递目标的部署绑定无效",
    "Missing application bot credentials": "缺少应用机器人凭据（FEISHU_APP_ID / FEISHU_APP_SECRET）",
    "Missing application bot account binding": "应用机器人投递目标不能指定发送账号别名",
    "Invalid application bot target binding": "应用机器人投递目标在部署配置中缺少有效绑定",
    "Invalid Feishu Web account or conversation binding": "真人账号或会话绑定无效",
    "Missing real account target binding": "真人账号投递目标在部署配置中缺少会话绑定",
    "Missing or conflicting Feishu source conversation identity": "飞书采集源缺少实际会话身份，或与已有身份冲突",
    "Missing Feishu source browser profile binding": "飞书采集源缺少浏览器配置目录",
    "Invalid FEISHU_WEB_HOME_URL": "FEISHU_WEB_HOME_URL 不是有效的飞书消息页地址",
    "Conflicting real account conversation identities for one target": "同一真人目标别名绑定了不同的实际会话",
    "Use a new target alias when the physical conversation changes": "目标实际会话变更时请使用新的目标别名",
    "Use a new source alias when the physical conversation changes": "采集源实际会话变更时请使用新的源别名",
    "Apply legacy Python settings from the CLI after environment changes": "旧版 Python 部署的环境变更请通过命令行应用",
    "FEISHU_MEMORY_LIMIT_BYTES must be a positive integer": "FEISHU_MEMORY_LIMIT_BYTES 必须是正整数",
    "FEISHU_RECEIPT_HMAC_KEY requires at least 32 UTF-8 bytes": "FEISHU_RECEIPT_HMAC_KEY 至少需要 32 字节",
    "Selected deployment YAML is missing": "所选部署 YAML 文件不存在",
    "rules.yaml is missing": "rules.yaml 不存在，请先保存转发规则",
    "Invalid deployment YAML syntax": "部署 YAML 语法错误",
    "Invalid deployment YAML schema": "部署配置结构不合法",
    "Deployment YAML forbids anchors, aliases and explicit tags": "部署 YAML 不允许锚点、别名或显式标签",
    "Duplicate deployment YAML mapping key": "部署 YAML 存在重复键",
    "Deployment YAML mapping keys must be strings": "部署 YAML 的键必须是字符串",
    "Duplicate webhooks binding": "Webhook 绑定重复",
    "Invalid webhooks endpoint": "Webhook 地址无效",
    "Invalid app_bot_destinations binding": "应用机器人目标无效",
    "Invalid real_accounts profile or account identity": "真人发送账号的配置目录或原生账号 ID 无效",
    "Invalid real_accounts profile path": "真人发送账号的浏览器配置目录无效",
    "Duplicate target_conversations binding": "目标会话映射重复",
    "Duplicate conversations binding": "真人目标会话重复",
    "Invalid conversations account or conversation identity": "真人目标会话的账号或会话 ID 无效",
    "Invalid conversations URL": "真人目标会话的消息页地址无效",
    "Conflicting conversations binding": "真人目标会话绑定互相冲突",
    "Invalid feishu_home_url": "飞书消息页入口地址无效",
}
_REFERENCE = re.compile(
    r"Rule (?P<rule>.+) references (?:an unknown|a (?P<disabled>disabled)) customer or source"
)


def _field(name: str) -> str:
    label = _FIELDS.get(name) or _SECTIONS.get(name)
    return f"{label}（{name}）" if label else name


def _item(section: str, index: int, *, line: bool = False) -> str:
    return f"{_SECTIONS.get(section, _FIELDS.get(section, section))} 第 {index + 1} {'行' if line else '项'}"


def _fail(parts: Sequence[str], reason: str) -> FieldError:
    return FieldError(" · ".join(parts) + "：" + reason)


def _readable_path(path: str) -> list[str]:
    parts: list[str] = []
    for segment in path.split("."):
        match = re.fullmatch(r"([a-z_]+)(?:\[(\d+)\])?", segment)
        if match is None:
            return [path]
        name, index = match.groups()
        if index is None:
            parts.append(_field(name))
        else:
            parts.append(_item(name, int(index), line=name in _LISTS or name == "own_account_ids"))
    return parts


def localize(message: str) -> str:
    """Translate a shared validator message into a field-level Chinese diagnostic."""
    match = _PATH.fullmatch(message)
    if match:
        field = match["path"].rsplit(".", 1)[-1].split("[", 1)[0]
        kind = match["type"]
        reason = {
            "must be a list": "必须是列表",
            "has an invalid enum value": "取值无效"
            + (f"，可选：{' / '.join(_ENUMS[field])}" if field in _ENUMS else ""),
            "must be a nonnegative SQLite integer": "必须是不小于 0 的整数",
            "is required": "为必填项",
            "must not be blank": "不能为空白",
            "contains an unknown or runtime-managed field": "包含未知字段或运行时托管字段",
            "must be a mapping": "必须是映射结构",
            "has a duplicate ID": "ID 与前面的记录重复",
        }.get(match["reason"]) or f"必须是{_TYPES.get(kind or '', kind)}"
        return " · ".join(_readable_path(match["path"])) + "：" + reason
    if message in _STATIC:
        return f"{_STATIC[message]}（{message}）"
    reference = _REFERENCE.fullmatch(message)
    if reference:
        state = "已停用的" if reference["disabled"] else "不存在的"
        return f"转发线路「{reference['rule']}」引用了{state}客户或采集源（{message}）"
    if message.startswith("Forwarding cycle: "):
        return "检测到转发环路：" + message.removeprefix("Forwarding cycle: ")
    if message.startswith("Missing or invalid conversation binding for "):
        return f"投递目标缺少实际会话映射，请在「目标会话映射」中声明（{message}）"
    if message.startswith("Missing source factory for "):
        return f"采集源缺少可用的采集适配器配置（{message}）"
    if message.startswith("Rule ") and " conflict: " in message:
        return f"白名单与黑名单（或包含与排除关键词）存在冲突（{message}）"
    return f"配置校验未通过（{message}）"


def _pydantic_parts(data: object, location: Sequence[int | str]) -> list[str]:
    parts: list[str] = []
    current: Any = data
    section = ""
    for depth, step in enumerate(location):
        if isinstance(current, list) and isinstance(step, int):
            parts.append(_item(section, step))
            current = current[step] if step < len(current) else None
        elif step == "[key]":
            parts.append("别名")
            break
        elif isinstance(current, dict) and isinstance(step, str) and step in current:
            if depth == 1 and section in _KEYED:
                index = list(current).index(step)
                parts.append(_item(section, index))
                if section == "source_conversations" and "[key]" not in location:
                    parts.append(_field("conversation_id"))
            else:
                if depth == 0:
                    section = step
                if depth != 0 or not isinstance(current[step], (list, dict)):
                    parts.append(_field(step))
            current = current[step]
        elif isinstance(step, str) and (step in _FIELDS or step in _SECTIONS):
            parts.append(_field(step))
            current = None
        else:
            break
    return parts or [_field(section) if section else "部署配置"]


def _pydantic_reason(
    error: Mapping[str, Any], field: str, *, optional_id: bool = False
) -> str:
    kind = error["type"]
    if kind == "missing":
        return "为必填项"
    if kind == "extra_forbidden":
        return "是未知字段"
    if kind == "literal_error":
        return "取值无效" + (f"，可选：{' / '.join(_ENUMS[field])}" if field in _ENUMS else "")
    if kind in {"string_type", "string_too_short", "string_pattern_mismatch"}:
        if field in _NONEMPTY:
            return "不能为空白"
        if optional_id:
            return "不能包含空格、换行等空白或控制字符"
        return "不能为空，且不能包含空格、换行等空白或控制字符"
    if kind in {"dict_type", "model_type"}:
        return "必须是映射结构"
    if kind == "list_type":
        return "必须是列表"
    return "格式不合法"


def _schema(data: Mapping[str, Any]) -> _Document:
    try:
        return _Document.model_validate(data)
    except ValidationError as failure:
        errors = failure.errors(include_input=False, include_url=False)
        # Union members report one error each; prefer the first concrete one.
        first = errors[0]
        location = tuple(first["loc"])
        field = next(
            (step for step in reversed(location) if isinstance(step, str) and step in _FIELDS),
            location[0] if location and isinstance(location[0], str) else "",
        )
        if field == "conversation_id" or (
            location and location[0] == "source_conversations"
        ):
            field = "conversation_id"
        optional_id = location[:1] == ("webhooks",) and field == "sender_account_id"
        raise _fail(
            _pydantic_parts(data, location),
            _pydantic_reason(first, str(field), optional_id=optional_id),
        ) from None


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _bad_id(value: str) -> bool:
    return not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def check_deployment(data: Mapping[str, Any]) -> None:
    """Field-level preflight for a Web deployment submission."""
    document = _schema(data)
    seen: set[tuple[str, str]] = set()
    for index, hook in enumerate(document.webhooks):
        place = [_item("webhooks", index)]
        route = hook.target_id, hook.sender_account_id
        if route in seen:
            raise _fail(place, "目标别名与发送账号别名的组合与前面的绑定重复")
        seen.add(route)
        try:
            url_parts = urlsplit(hook.webhook_url)
        except ValueError:
            url_parts = None
        if (
            url_parts is None
            or any(ch.isspace() for ch in hook.webhook_url)
            or _has_control(hook.webhook_url)
            or url_parts.username is not None
        ):
            raise _fail(
                [*place, _field("webhook_url")],
                "必须是以 http:// 或 https:// 开头、包含主机名且不含空白的合法 URL",
            )
        if hook.secret is not None and _has_control(hook.secret):
            raise _fail([*place, _field("secret")], "不能包含换行或控制字符")
        try:
            WebhookEndpoint(webhook_url=hook.webhook_url, secret=hook.secret)
        except SendRejected:
            raise _fail(
                [*place, _field("webhook_url")],
                "不支持旧版 /open-apis/bot/hook/ 地址，请改用 v2 Webhook",
            ) from None
        except ValueError:
            raise _fail(
                [*place, _field("webhook_url")],
                "必须是以 http:// 或 https:// 开头、包含主机名且不含空白的合法 URL",
            ) from None
    for index, (_, account) in enumerate(document.real_accounts.items()):
        place = [_item("real_accounts", index)]
        if Path(account.user_data_dir) == Path("."):
            raise _fail([*place, _field("user_data_dir")], "不能指向当前目录")
        if not native_id(account.expected_account_id):
            raise _fail([*place, _field("expected_account_id")], "必须是 19 位数字的飞书原生账号 ID")
    seen = set()
    for index, conversation in enumerate(document.conversations):
        place = [_item("conversations", index)]
        route = conversation.target_id, conversation.sender_account_id
        if route in seen:
            raise _fail(place, "目标别名与发送账号别名的组合与前面的会话重复")
        seen.add(route)
        if conversation.sender_account_id not in document.real_accounts:
            raise _fail([*place, _field("sender_account_id")], "引用的账号未在「真人发送账号」中声明")
        if not native_id(conversation.conversation_id):
            raise _fail([*place, _field("conversation_id")], "必须是 19 位数字的原生会话 ID")
        try:
            messenger_url(conversation.url)
        except ValueError:
            raise _fail([*place, _field("url")], "必须是飞书 /next/messenger/ 消息页地址") from None
    targets: set[tuple[str, str]] = set()
    for index, target in enumerate(document.target_conversations):
        key = target.sender_type, target.target_id
        if key in targets:
            raise _fail([_item("target_conversations", index)], "通道与目标别名的组合与前面的映射重复")
        targets.add(key)
    if document.feishu_home_url is not None:
        try:
            messenger_url(document.feishu_home_url)
        except ValueError:
            raise _fail([_field("feishu_home_url")], "必须是飞书 /next/messenger/ 消息页地址") from None


def _rows(data: Mapping[str, Any], name: str) -> list[tuple[int, dict[str, Any]]]:
    rows = data.get(name)
    if not isinstance(rows, list):
        return []
    return [(index, row) for index, row in enumerate(rows) if isinstance(row, dict)]


def _positive(value: object) -> bool:
    return not isinstance(value, int) or isinstance(value, bool) or value >= 1


def check_rules(data: Mapping[str, Any]) -> None:
    """Semantic checks the Web editor adds on top of the shared rule schema."""
    for index, row in _rows(data, "customers"):
        place = [_item("customers", index)]
        customer_id = row.get("customer_id")
        if isinstance(customer_id, str) and _bad_id(customer_id):
            raise _fail([*place, _field("customer_id")], "不能为空，且不能包含空白或控制字符")
        name = row.get("customer_name")
        if isinstance(name, str) and (not name.strip() or _has_control(name)):
            raise _fail([*place, _field("customer_name")], "不能为空白或包含控制字符")
    for index, row in _rows(data, "sources"):
        place = [_item("sources", index)]
        for field in ("source_id", "target_endpoint"):
            value = row.get(field)
            if isinstance(value, str) and _bad_id(value):
                raise _fail([*place, _field(field)], "不能为空，且不能包含空白或控制字符")
        profile_path = row.get("auth_profile_path")
        if isinstance(profile_path, str) and profile_path != "" and (
            not profile_path.strip() or _has_control(profile_path)
        ):
            raise _fail([*place, _field("auth_profile_path")], "不能是纯空白或包含控制字符")
        own_accounts = row.get("own_account_ids")
        if isinstance(own_accounts, list):
            for line, item in enumerate(own_accounts):
                if isinstance(item, str) and _bad_id(item):
                    raise _fail(
                        [*place, _item("own_account_ids", line, line=True)],
                        "不能为空，且不能包含空白或控制字符",
                    )
        if not _positive(row.get("heartbeat_interval_sec")):
            raise _fail([*place, _field("heartbeat_interval_sec")], "必须是不小于 1 的整数")
        if not _positive(row.get("silent_alert_hours")):
            raise _fail([*place, _field("silent_alert_hours")], "必须是不小于 1 的整数")
        window = row.get("active_window")
        if isinstance(window, str):
            try:
                validate_active_window(window)
            except ValueError:
                raise _fail(
                    [*place, _field("active_window")],
                    "格式应为「MON-FRI 08:00-23:00」，星期取 MON–SUN，开始时间须早于结束时间",
                ) from None
    for index, row in _rows(data, "rules"):
        place = [_item("rules", index)]
        for field in ("rule_id", "customer_id", "source_id"):
            value = row.get(field)
            if isinstance(value, str) and _bad_id(value):
                raise _fail([*place, _field(field)], "不能为空，且不能包含空白或控制字符")
        targets = row.get("targets")
        if isinstance(targets, list):
            for target_index, target in enumerate(targets):
                if not isinstance(target, dict):
                    continue
                target_place = [*place, _item("targets", target_index)]
                target_id = target.get("target_id")
                if isinstance(target_id, str) and _bad_id(target_id):
                    raise _fail([*target_place, _field("target_id")], "不能为空，且不能包含空白或控制字符")
                account_id = target.get("sender_account_id")
                if isinstance(account_id, str) and account_id != "" and _bad_id(account_id):
                    raise _fail([*target_place, _field("sender_account_id")], "不能包含空白或控制字符")
        for name in _LISTS:
            items = row.get(name)
            if not isinstance(items, list):
                continue
            for line, item in enumerate(items):
                if isinstance(item, str):
                    if not item.strip():
                        raise _fail([*place, _item(name, line, line=True)], "不能是纯空白")
                    if _has_control(item):
                        raise _fail(
                            [*place, _item(name, line, line=True)],
                            "不能包含换行或控制字符",
                        )
