"""Transactional configuration snapshots, queue maintenance and hot reload."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import MISSING, dataclass, fields, replace
from enum import StrEnum
from typing import Any, Literal, TypeVar, get_args, get_origin, get_type_hints
from unicodedata import normalize

from fwd.domain.cycle_detector import find_cycle
from fwd.domain.filter_engine import validate_filter_rule
from fwd.domain.masking import mask_text
from fwd.domain.models import (
    Customer,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    SenderType,
    SourceChannel,
    SourceType,
)
from fwd.ports.repositories import RepositoryStore


class ConfigError(ValueError):
    """The proposed configuration cannot be applied."""


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    version: int
    customers: tuple[Customer, ...]
    sources: tuple[SourceChannel, ...]
    rules: tuple[ForwardRule, ...]


Record = TypeVar("Record", Customer, SourceChannel, ForwardRule, ForwardTarget)
Entity = TypeVar("Entity", Customer, SourceChannel, ForwardRule)

_MANAGED = {
    Customer: {"created_at_ms", "updated_at_ms"},
    SourceChannel: {"session_status", "offline_since_ms", "last_watermark_ms", "last_msg_at_ms"},
    ForwardRule: {"effective_start_time_ms", "rule_updated_at_ms"},
}
_IDS = {"customer_id", "source_id", "rule_id", "target_id", "target_endpoint"}
_DISPLAY_FIELDS = {SourceChannel: "source_name", ForwardRule: "rule_name", ForwardTarget: "target_name"}
_SAME_CHAT = "源群与目标群不能是同一个群聊"


def _chat_name(value: str) -> str:
    return " ".join(normalize("NFKC", value).split()).lower()


def _native_chat_id(value: str) -> bool:
    return len(value) == 19 and value.isascii() and value.isdigit()


def _webhook_only(targets: tuple[ForwardTarget, ...]) -> bool:
    return bool(targets) and all(target.sender_type == SenderType.FEISHU_WEBHOOK for target in targets)


def _field_value(expected: Any, value: object, path: str) -> Any:
    if get_origin(expected) is tuple:
        if not isinstance(value, list):
            raise ConfigError(f"{path} must be a list")
        item_type = get_args(expected)[0]
        return tuple(
            _field_value(item_type, item, f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    if expected is ForwardTarget:
        return _record(ForwardTarget, value, path)
    if issubclass(expected, StrEnum):
        try:
            return expected(value)
        except (ValueError, TypeError):
            raise ConfigError(f"{path} has an invalid enum value") from None
    if type(value) is not expected:
        raise ConfigError(f"{path} must be {expected.__name__}")
    if isinstance(value, int) and not isinstance(value, bool) and not 0 <= value < 2**63:
        raise ConfigError(f"{path} must be a nonnegative SQLite integer")
    return value


def _record(model: type[Record], raw: object, path: str) -> Record:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a mapping")
    managed = _MANAGED.get(model, set())
    schema = {field.name: field for field in fields(model) if field.name not in managed}
    display = _DISPLAY_FIELDS.get(model)
    extra = raw.keys() - schema.keys()
    if display is not None and display in extra:
        label = raw[display]
        if not isinstance(label, str) or any(ord(char) < 32 or ord(char) == 127 for char in label):
            raise ConfigError(f"{path}.{display} must be a single-line string")
        extra.remove(display)
    if extra:
        raise ConfigError(f"{path} contains an unknown or runtime-managed field")
    types = get_type_hints(model)
    values: dict[str, Any] = {}
    for name, field in schema.items():
        if name not in raw:
            if field.default is MISSING and field.default_factory is MISSING:
                raise ConfigError(f"{path}.{name} is required")
            continue
        value = _field_value(types[name], raw[name], f"{path}.{name}")
        if name in _IDS and not value.strip():
            raise ConfigError(f"{path}.{name} must not be blank")
        values[name] = value
    if model in (Customer, ForwardRule):
        values.update(dict.fromkeys(managed, 0))
    if model is ForwardRule and "allow_image" not in values and _webhook_only(values["targets"]):
        values["allow_image"] = False
    return model(**values)


def _section(
    model: type[Entity], raw: object, name: str, key: Callable[[Entity], str],
) -> dict[str, Entity]:
    if not isinstance(raw, list):
        raise ConfigError(f"{name} must be a list")
    records: dict[str, Entity] = {}
    for index, item in enumerate(raw):
        record = _record(model, item, f"{name}[{index}]")
        identifier = key(record)
        if identifier in records:
            raise ConfigError(f"{name}[{index}] has a duplicate ID")
        records[identifier] = record
    return records


def _disable_omitted(desired: dict[str, Entity], previous: dict[str, Entity]) -> None:
    for identifier in previous.keys() - desired.keys():
        desired[identifier] = replace(previous[identifier], status=EnableStatus.DISABLED)


def _validate(
    customers: dict[str, Customer], sources: dict[str, SourceChannel], rules: dict[str, ForwardRule],
    *,
    identify_source: Callable[[SourceChannel], str],
    identify_target: Callable[[ForwardTarget], str],
    named_pairs: set[tuple[str, str]],
    source_binding: bool,
    target_binding: bool,
) -> None:
    for rule in rules.values():
        customer = customers.get(rule.customer_id)
        source = sources.get(rule.source_id)
        if customer is None or source is None:
            raise ConfigError(mask_text(f"Rule {rule.rule_id} references an unknown customer or source"))
        if rule.status == EnableStatus.ENABLED and EnableStatus.DISABLED in (customer.status, source.status):
            raise ConfigError(mask_text(f"Rule {rule.rule_id} references a disabled customer or source"))
    named_sources = {rule.source_id for rule in rules.values()
                     if any((rule.rule_id, target.target_id) in named_pairs for target in rule.targets)}
    source_ids = {}
    for sid, source in sources.items():
        try:
            source_ids[sid] = identify_source(source)
        except ConfigError:
            if sid in named_sources:
                raise ConfigError(_SAME_CHAT + "，会话 ID 未完整配置且群名相同") from None
            raise
    graph: dict[str, list[str]] = {}
    for rule in rules.values():
        try:
            validate_filter_rule(rule)
        except ValueError as error:
            raise ConfigError(mask_text(str(error))) from None
        source_id = source_ids[rule.source_id]
        edges = graph.setdefault(source_id, [])
        for target in rule.targets:
            same_name = (rule.rule_id, target.target_id) in named_pairs
            try:
                target_id = identify_target(target)
            except ConfigError:
                if same_name:
                    raise ConfigError(_SAME_CHAT + "，会话 ID 未完整配置且群名相同") from None
                raise
            if source_id == target_id:
                raise ConfigError(mask_text(f"Forwarding cycle: {source_id} -> {target_id}（{_SAME_CHAT}）"))
            if same_name and not (
                bool(source_id) and (source_binding or _native_chat_id(source_id))
                and bool(target_id) and (target_binding or _native_chat_id(target_id))
            ):
                raise ConfigError(_SAME_CHAT + "，会话 ID 未完整配置且群名相同")
            edges.append(target_id)
    cycle = find_cycle(graph)
    if cycle:
        raise ConfigError(mask_text("Forwarding cycle: " + " -> ".join(cycle)))


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class ConfigService:
    def __init__(
        self, store: RepositoryStore, parse_yaml: Callable[[str], object],
        *, clock_ms: Callable[[], int] = _now_ms,
        identify_source: Callable[[SourceChannel], str] | None = None,
        identify_target: Callable[[ForwardTarget], str] | None = None,
        validate_snapshot: Callable[[ConfigSnapshot], None] | None = None,
    ) -> None:
        self._store = store
        self._parse_yaml = parse_yaml
        self._clock_ms = clock_ms
        self._identify_source = identify_source if identify_source is not None else lambda source: source.target_endpoint
        self._identify_target = identify_target if identify_target is not None else lambda target: target.target_id
        self._source_binding = identify_source is not None
        self._target_binding = identify_target is not None
        self._validate_snapshot = validate_snapshot

    def parse(self, yaml_text: str) -> ConfigSnapshot:
        """Parse and validate the shape of a complete input snapshot."""
        return self._read(yaml_text)[0]

    def _read(self, yaml_text: str) -> tuple[ConfigSnapshot, set[tuple[str, str]]]:
        try:
            document = self._parse_yaml(yaml_text)
        except Exception:
            raise ConfigError("Invalid YAML syntax") from None
        if not isinstance(document, dict) or document.keys() != {"customers", "sources", "rules"}:
            raise ConfigError("Expected a mapping with customers, sources and rules")
        customers = _section(Customer, document["customers"], "customers", lambda row: row.customer_id)
        sources = _section(SourceChannel, document["sources"], "sources", lambda row: row.source_id)
        rules = _section(ForwardRule, document["rules"], "rules", lambda row: row.rule_id)
        for rule in rules.values():
            target_ids = {target.target_id for target in rule.targets}
            if not target_ids or len(target_ids) != len(rule.targets):
                raise ConfigError("Each rule requires a nonempty list of distinct target IDs")
        names = {row["source_id"]: _chat_name(row.get("source_name", ""))
                 for row in document["sources"] if row["source_type"] == SourceType.FEISHU_CHAT}
        named_pairs = {
            (rule["rule_id"], target["target_id"])
            for rule in document["rules"]
            if (name := names.get(rule["source_id"]))
            for target in rule["targets"]
            if name == _chat_name(target.get("target_name", ""))
        }
        snapshot = ConfigSnapshot(0, tuple(customers.values()), tuple(sources.values()), tuple(rules.values()))
        return snapshot, named_pairs

    def _prepare(
        self, candidate: ConfigSnapshot, previous: ConfigSnapshot, named_pairs: set[tuple[str, str]],
    ) -> tuple[dict[str, Customer], dict[str, SourceChannel], dict[str, ForwardRule]]:
        for index, rule in enumerate(candidate.rules):
            if rule.allow_image and _webhook_only(rule.targets):
                raise ConfigError(
                    f"rules[{index}].allow_image 必须为 false：FEISHU_WEBHOOK 目标仅支持文本"
                )
        if self._validate_snapshot is not None:
            self._validate_snapshot(candidate)
        customers = {row.customer_id: row for row in candidate.customers}
        sources = {row.source_id: row for row in candidate.sources}
        rules = {row.rule_id: row for row in candidate.rules}
        _disable_omitted(customers, {row.customer_id: row for row in previous.customers})
        _disable_omitted(sources, {row.source_id: row for row in previous.sources})
        _disable_omitted(rules, {row.rule_id: row for row in previous.rules})
        if candidate.rules:
            _validate(
                customers, sources, rules,
                identify_source=self._identify_source, identify_target=self._identify_target,
                named_pairs=named_pairs,
                source_binding=self._source_binding, target_binding=self._target_binding,
            )
        else:
            # Retired routes remain in SQLite without requiring their old bindings.
            for source in candidate.sources:
                self._identify_source(source)
        return customers, sources, rules

    def validate(self, yaml_text: str, previous: ConfigSnapshot) -> None:
        """Run the same preflight without opening a writer transaction."""
        candidate, named_pairs = self._read(yaml_text)
        self._prepare(candidate, previous, named_pairs)

    async def apply(self, yaml_text: str) -> int:
        """Apply a complete snapshot, returning its committed configuration version."""
        candidate, named_pairs = self._read(yaml_text)
        async with self._store.transaction() as repo:
            applied = ConfigSnapshot(
                0, tuple(await repo.list_customers()), tuple(await repo.list_sources()),
                tuple(await repo.list_rules()),
            )
            old_customers = {row.customer_id: row for row in applied.customers}
            old_sources = {row.source_id: row for row in applied.sources}
            old_rules = {row.rule_id: row for row in applied.rules}
            customers, sources, rules = self._prepare(candidate, applied, named_pairs)

            now = self._clock_ms()
            reactivated_customers: set[str] = set()
            for identifier, customer in customers.items():
                previous = old_customers.get(identifier)
                if previous and previous.status != customer.status:
                    if customer.status == EnableStatus.ENABLED:
                        reactivated_customers.add(identifier)
                    await repo.cancel_backlog(
                        "customer", identifier, reason=customer.status.value, now_ms=now,
                    )
                if previous is None or (customer.status, customer.customer_name) != (
                    previous.status, previous.customer_name,
                ):
                    await repo.save_customer(replace(
                        customer, created_at_ms=previous.created_at_ms if previous else now,
                        updated_at_ms=now,
                    ))

            reactivated_sources = {
                identifier for identifier, source in sources.items()
                if source.status == EnableStatus.ENABLED and identifier in old_sources
                and old_sources[identifier].status == EnableStatus.DISABLED
            }
            for source in sources.values():
                await repo.save_source_config(source)
            for identifier, rule in rules.items():
                old_rule = old_rules.get(identifier)
                reset = rule.customer_id in reactivated_customers or rule.source_id in reactivated_sources
                changed_status = old_rule is not None and old_rule.status != rule.status
                if changed_status and rule.status == EnableStatus.ENABLED:
                    reset = True
                if changed_status or reset:
                    await repo.cancel_backlog("rule", identifier, reason=rule.status.value, now_ms=now)
                if old_rule is not None:
                    rule = replace(rule, effective_start_time_ms=old_rule.effective_start_time_ms,
                                   rule_updated_at_ms=old_rule.rule_updated_at_ms)
                if old_rule is None or reset:
                    rule = replace(rule, effective_start_time_ms=now)
                if rule != old_rule or reset:
                    await repo.save_rule(replace(rule, rule_updated_at_ms=now))
            return await repo.increment_config_version(now_ms=now)

    async def purge(self, *, customer_id: str | None = None, rule_id: str | None = None) -> int:
        """Cancel queued work and reset the selected rules. Return the cancelled count."""
        if (customer_id is None) == (rule_id is None):
            raise ConfigError("Select exactly one customer or rule")
        async with self._store.transaction() as repo:
            scope: Literal["customer", "rule"]
            if customer_id is not None:
                scope, identifier = "customer", customer_id
                if await repo.get_customer(identifier) is None:
                    raise ConfigError("Unknown customer")
                rules = [rule for rule in await repo.list_rules() if rule.customer_id == identifier]
            else:
                assert rule_id is not None
                scope, identifier = "rule", rule_id
                selected = await repo.get_rule(identifier)
                if selected is None:
                    raise ConfigError("Unknown rule")
                rules = [selected]
            now = self._clock_ms()
            count = await repo.cancel_backlog(scope, identifier, reason="MANUAL_PURGE", now_ms=now)
            for rule in rules:
                await repo.save_rule(replace(rule, effective_start_time_ms=now, rule_updated_at_ms=now))
            await repo.increment_config_version(now_ms=now)
            return count

    async def watch(self, *, poll_interval: float = 2.0) -> AsyncIterator[ConfigSnapshot]:
        """Yield the initial snapshot and a consistent replacement when its version changes."""
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        last_version: int | None = None
        while True:
            snapshot = None
            async with self._store.transaction() as repo:
                version = await repo.config_version()
                if version != last_version:
                    snapshot = ConfigSnapshot(
                        version, tuple(await repo.list_customers()),
                        tuple(await repo.list_sources()), tuple(await repo.list_rules()),
                    )
            if snapshot is not None:
                last_version = version
                yield snapshot
            await asyncio.sleep(poll_interval)
