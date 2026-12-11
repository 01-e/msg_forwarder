"""Composition root and local operations for a single forwarder database."""

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from concurrent.futures import Future
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    aclosing,
    asynccontextmanager,
    redirect_stderr,
    redirect_stdout,
)
from dataclasses import dataclass, field, replace
from functools import lru_cache
from importlib import import_module
from logging.handlers import RotatingFileHandler
from pathlib import Path
from runpy import run_path
from threading import Thread
from types import FrameType
from typing import Annotated, Any, Literal, TextIO, TypeVar, cast
from urllib.parse import unquote_plus

import httpx
import structlog
import typer
from pydantic_settings import BaseSettings, DotEnvSettingsSource
from structlog.stdlib import ProcessorFormatter
from structlog.typing import EventDict, Processor

from fwd.adapters.alerts.admin_feishu import AdminFeishuAlertAdapter
from fwd.adapters.alerts.admin_smtp import AdminSmtpAlertAdapter
from fwd.adapters.config_files import (
    LockUnavailable,
    engine_lock,
    file_lock,
    private_bytes,
)
from fwd.adapters.console_snapshot import ConsoleInputs, ConsoleSnapshot
from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteMaintenanceStore, SQLiteRepositoryStore
from fwd.adapters.feishu_dom import (
    GENERIC_ORIGINS,
    feishu_origin,
    messenger_url,
    native_id,
)
from fwd.adapters.local_console import (
    HOST,
    PORT,
    WILDCARD_HOST,
    start_console,
    validate_address,
)
from fwd.adapters.maintenance_io import LocalMaintenanceIO
from fwd.adapters.media.media_manager import MediaManager
from fwd.adapters.senders.feishu_app_bot import (
    AppBotDestination,
    AppCredentials,
    FeishuAppBotSender,
)
from fwd.adapters.senders.feishu_real_acct import (
    AccountProfile,
    ConversationTarget,
    FeishuRealAccountSender,
    FeishuWebUI,
)
from fwd.adapters.senders.feishu_real_ui import PlaywrightFeishuWebUI
from fwd.adapters.senders.feishu_webhook import FeishuWebhookSender, WebhookEndpoint
from fwd.adapters.sources.feishu_web_protocol import PlaywrightFeishuPageProtocol
from fwd.adapters.sources.feishu_web_source import (
    DEFAULT_FEISHU_MEMORY_LIMIT_BYTES,
    FeishuPageProtocol,
    FeishuWebSource,
    RecoveryState,
    SessionChange,
    SourceError,
    wait_for_profile,
)
from fwd.adapters.sources.niche_web_api import (
    CredentialProvider,
    NicheWebApiSource,
    SiteProtocol,
)
from fwd.adapters.sources.niche_web_api import SessionChange as ApiChange
from fwd.adapters.sources.niche_web_browser import NicheWebBrowserSource, SiteDOM
from fwd.adapters.sources.niche_web_browser import SessionChange as BrowserChange
from fwd.application.alert_service import AlertCategory, AlertEvent, AlertService
from fwd.application.config_service import ConfigError, ConfigService, ConfigSnapshot
from fwd.application.dispatcher import Dispatcher
from fwd.application.ingestion_service import IngestionService, route_identity
from fwd.application.maintenance_service import MaintenanceService
from fwd.application.mutation_service import MutationService
from fwd.application.recovery_scanner import RecoveryScanner
from fwd.cli import console_profiles, feishu_chats, feishu_login, runtime_reset
from fwd.cli.console_configuration import Candidate, ConsoleConfiguration, RestartPlan
from fwd.cli.console_env import (
    RECEIPT_KEY,
    admin_alert_config,
    initialize_receipt_key,
    merge_env,
)
from fwd.cli.deployment_config import (
    YAML_SUFFIXES,
    DeploymentValues,
    deployment_yaml,
    load_deployment_yaml,
    parse_config_yaml,
    save_deployment_yaml,
)
from fwd.domain.masking import mask_secret, mask_text
from fwd.domain.models import (
    DeliveryStatus,
    DeliveryTask,
    EnableStatus,
    ForwardTarget,
    SenderType,
    SessionStatus,
    SourceChannel,
    SourceType,
)
from fwd.ports.repositories import Repositories
from fwd.ports.sender_adapter import SenderAdapter, SendRejected
from fwd.ports.source_adapter import (
    EditedMessage,
    HistorySourceAdapter,
    IncomingMessage,
    SourceAdapter,
)

app = typer.Typer(pretty_exceptions_enable=False, add_completion=False)
dlq = typer.Typer()
app.add_typer(dlq, name="dlq")
auth = typer.Typer(help="管理飞书网页采集源的扫码登录。")
app.add_typer(auth, name="auth")
_T = TypeVar("_T")
_SECRET = re.compile(
    r"cookie|token|secret|password|passwd|authoriz|credential|signature|webhook|expires|api.?key|(?:^|[_-])(?:sig|sign|key|policy|auth|se|sp|sv)(?:$|[_-])",
    re.I,
)
_QUERY = re.compile(r"([?&])([^=&\s]+)=([^&#\s\"'<>]*)")


def _safe_text(value: str, credentials: re.Pattern[str] | None = None) -> str:
    def query(match: re.Match[str]) -> str:
        if _SECRET.search(unquote_plus(match[2])):
            return match[1] + match[2] + "=" + mask_secret(match[3])
        return match[0]

    masked = mask_text(_QUERY.sub(query, value))
    if credentials is not None:
        masked = credentials.sub(lambda match: mask_secret(match[0]), masked)
    return masked


def _safe(value: object, credentials: re.Pattern[str] | None = None) -> object:
    if isinstance(value, Mapping):
        return {
            _safe_text(str(key), credentials): (
                mask_secret(item) if isinstance(item, str) else "****"
            )
            if _SECRET.search(str(key))
            else _safe(item, credentials)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_safe(item, credentials) for item in value]
    if isinstance(value, str):
        return _safe_text(value, credentials)
    if value is None or isinstance(value, (bool, float, int)):
        return value
    return f"<{type(value).__name__}>"


_MAX_LOG_BYTES = 20 * 1024 * 1024
_LOG_BACKUPS = 6
_DEFAULT_LOG_PATH = Path("runtime/logs/fwd.log")
_RUNTIME_SECRET_NAMES = (
    "FEISHU_APP_SECRET",
    "FEISHU_RECEIPT_HMAC_KEY",
    "FEISHU_DELIVERY_WEBHOOK_URL",
    "ADMIN_FEISHU_WEBHOOK_URL",
    "ADMIN_SMTP_PASSWORD",
)


class _RollingLogFile(RotatingFileHandler):
    _reported_failure = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # Standard rollover counts characters. Count UTF-8 bytes, including
            # the platform newline, and reuse the formatted record for writing.
            line = self.format(record) + self.terminator
            size = len(line.replace("\n", os.linesep).encode("utf-8", "backslashreplace"))
            if size > self.maxBytes:
                line = (
                    '{"level":"warning","event":"Runtime log record exceeds the file size limit"}'
                    + self.terminator
                )
                size = len(line.replace("\n", os.linesep))
            if self.stream is None:
                self.stream = self._open()
            assert self.stream is not None
            self.stream.seek(0, os.SEEK_END)
            if self.stream.tell() + size > self.maxBytes:
                self.doRollover()
            assert self.stream is not None
            self.stream.write(line)
            self.flush()
            self._reported_failure = False
        except Exception:
            # The standard error handler can dump the original unredacted record.
            if not self._reported_failure:
                self._reported_failure = True
                try:
                    sys.stderr.write("Cannot write the runtime log file.\n")
                except (OSError, ValueError):
                    pass


def configure_logging(
    stream: TextIO | None = None,
    *,
    log_path: Path | None = None,
    secrets: Sequence[str] | Callable[[], tuple[str, ...]] = (),
) -> Callable[[], None]:
    @lru_cache(maxsize=8)
    def credentials(values: tuple[str, ...]) -> re.Pattern[str] | None:
        literals = sorted({value for value in values if value}, key=len, reverse=True)
        return re.compile("|".join(map(re.escape, literals))) if literals else None

    def redact(logger: object, method: str, event: EventDict) -> EventDict:
        return cast(EventDict, _safe(event, credentials(secrets() if callable(secrets) else tuple(secrets))))

    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    previous, configured = structlog.get_config().copy(), structlog.is_configured()
    metadata: list[Processor] = [
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    formatter = ProcessorFormatter(
        foreign_pre_chain=[*metadata, structlog.stdlib.ExtraAdder()],
        processors=[
            ProcessorFormatter.remove_processors_meta,
            redact,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
    )
    handlers: list[logging.Handler] = [logging.StreamHandler(stream)]
    file_setup_failed = False
    if log_path is not None:
        try:
            log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handlers.append(
                _RollingLogFile(
                    log_path,
                    maxBytes=_MAX_LOG_BYTES,
                    backupCount=_LOG_BACKUPS,
                    encoding="utf-8",
                    errors="backslashreplace",
                )
            )
        except (OSError, ValueError):
            file_setup_failed = True
    for handler in handlers:
        handler.setFormatter(formatter)
    root.handlers[:] = handlers
    root.setLevel(logging.INFO)
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *metadata,
            ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    if file_setup_failed:
        structlog.get_logger().warning("Cannot initialize the runtime log file")

    def restore() -> None:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
        for handler in handlers:
            handler.close()
        if configured:
            structlog.configure(**previous)
        else:
            structlog.reset_defaults()

    return restore


def _now() -> int:
    return time.time_ns() // 1_000_000


def _sample(path: Path) -> tuple[float, float]:
    psutil = import_module("psutil")
    return psutil.virtual_memory().percent, psutil.disk_usage(str(path)).percent


@dataclass
class SourceBindings:
    store: SQLiteRepositoryStore
    checkpoints: SQLiteMaintenanceStore
    alerts: AlertService
    media: MediaManager
    client: httpx.AsyncClient

    async def state(
        self,
        source_id: str,
        to_status: SessionStatus,
        reason: str,
        occurred_at_ms: int,
        offline_since_ms: int | None = None,
    ) -> None:
        entity = f"source:{source_id}"
        key = None
        async with self.store.transaction() as repo:
            source = await repo.get_source(source_id)
            if source is None:
                raise ConfigError("Unknown source")
            since = (
                source.offline_since_ms
                if source.offline_since_ms is not None
                else offline_since_ms
            )
            await repo.record_session_change(
                source_id=source_id,
                account_id="",
                from_status=source.session_status,
                to_status=to_status,
                offline_since_ms=None
                if to_status == SessionStatus.ONLINE
                else (since if since is not None else occurred_at_ms),
                reason=reason,
                created_at_ms=occurred_at_ms,
            )
            if to_status == SessionStatus.OFFLINE_ALERTED:
                key = await self.alerts.record(
                    repo,
                    AlertEvent(
                        category=AlertCategory.OFFLINE,
                        entity_key=entity,
                        text=reason,
                        occurred_at_ms=occurred_at_ms,
                    ),
                )
        if key is not None:
            await self.alerts.after_commit(key)
        if to_status == SessionStatus.ONLINE:
            await self.alerts.clear_offline(entity)

    async def read(self, source_id: str) -> RecoveryState:
        async with self.checkpoints.transaction() as repo:
            source = await repo.get_source(source_id)
            if source is None:
                raise ConfigError("Unknown source")
            windows = []
            count = await repo.get_checkpoint("skip_count", source_id) or 0
            for index in range(count):
                begin = await repo.get_checkpoint(f"skip_start/{index}", source_id)
                end = await repo.get_checkpoint(f"skip_end/{index}", source_id)
                if begin is None or end is None:
                    raise RuntimeError("Incomplete recovery checkpoint")
                windows.append((begin, end))
            return RecoveryState(
                source.last_watermark_ms, source.offline_since_ms, tuple(windows)
            )

    async def backfill_skipped(
        self, source_id: str, start_ms: int, end_ms: int
    ) -> None:
        async with self.checkpoints.transaction() as repo:
            count = await repo.get_checkpoint("skip_count", source_id) or 0
            if (
                count
                and await repo.get_checkpoint(f"skip_start/{count - 1}", source_id)
                == start_ms
            ):
                old_end = await repo.get_checkpoint(f"skip_end/{count - 1}", source_id)
                await repo.set_checkpoint(
                    f"skip_end/{count - 1}", source_id, max(end_ms, old_end or 0)
                )
                return
            await repo.set_checkpoint(f"skip_start/{count}", source_id, start_ms)
            await repo.set_checkpoint(f"skip_end/{count}", source_id, end_ms)
            await repo.set_checkpoint("skip_count", source_id, count + 1)
            key = await self.alerts.record(
                repo,
                AlertEvent(
                    category=AlertCategory.BACKFILL_SKIPPED,
                    entity_key=f"source:{source_id}",
                    text=f"离线超时未自动补发（Unix 毫秒）：离线开始时间={start_ms}，恢复时间={end_ms}",
                    occurred_at_ms=end_ms,
                ),
            )
        await self.alerts.after_commit(key)

    async def has_message(self, source_id: str, native_msg_id: str) -> bool:
        async with self.store.transaction() as repo:
            return await repo.find_native_message(source_id, native_msg_id) is not None

    async def sequence_for(self, *, source_id: str, occurrence_key: str) -> int:
        occurrence = "occurrence/" + hashlib.sha256(occurrence_key.encode()).hexdigest()
        async with self.checkpoints.transaction() as repo:
            existing = await repo.get_checkpoint(occurrence, source_id)
            if existing is not None:
                return existing
            number = (await repo.get_checkpoint("sequence", source_id) or 0) + 1
            await repo.set_checkpoint("sequence", source_id, number)
            await repo.set_checkpoint(occurrence, source_id, number)
            return number

    async def checkpoint_ingested(self, source_id: str, native_msg_id: str) -> None:
        """IngestionService commits the watermark together with every stored message."""

    async def parse_error(self, source_id: str, reason: str) -> None:
        structlog.get_logger().warning(
            "source parse error", source_id=source_id, reason=reason
        )

    async def session_changed(
        self, change: SessionChange | ApiChange | BrowserChange
    ) -> None:
        await self.state(
            change.source_id,
            change.to_status,
            change.reason,
            change.occurred_at_ms,
            change.offline_since_ms if isinstance(change, SessionChange) else None,
        )


@dataclass
class Deployment:
    """Installed deployments supply site-specific adapters and credentials here.

    FWD_DEPLOYMENT selects YAML bindings or trusted Python extensions.
    The sender factory owns its resources through the supplied daemon exit stack.
    The optional history factory yields a ready adapter and releases its own resources.
    """

    sources: dict[
        SourceType, Callable[[SourceChannel, SourceBindings], SourceAdapter]
    ] = field(default_factory=dict)
    senders: dict[
        SenderType,
        Callable[[httpx.AsyncClient, Path, bytes, AsyncExitStack], SenderAdapter],
    ] = field(default_factory=dict)
    history: (
        Callable[[SourceChannel], AbstractAsyncContextManager[HistorySourceAdapter]]
        | None
    ) = None
    webhooks: dict[tuple[str, str], WebhookEndpoint] = field(default_factory=dict)
    real_accounts: dict[str, AccountProfile] = field(default_factory=dict)
    feishu_profiles: dict[Path, str] = field(default_factory=dict)
    conversations: dict[tuple[str, str], ConversationTarget] = field(
        default_factory=dict
    )
    retired_conversations: dict[tuple[str, str], ConversationTarget] = field(default_factory=dict)
    web_ui: Callable[[bytes], FeishuWebUI] | None = None
    api_sites: dict[
        str, tuple[Literal["http", "ws"], SiteProtocol, CredentialProvider]
    ] = field(default_factory=dict)
    browser_sites: dict[str, SiteDOM] = field(default_factory=dict)
    feishu_pages: dict[str, FeishuPageProtocol] = field(default_factory=dict)
    feishu_home_url: str | None = None
    source_conversations: dict[str, str] = field(default_factory=dict)
    target_conversations: dict[tuple[SenderType, str], str] = field(default_factory=dict)
    app_bot_destinations: dict[str, AppBotDestination] = field(default_factory=dict)
    feishu_profile_homes: dict[Path, str] = field(default_factory=dict)

    def _source_home(self, profile: Path) -> str | None:
        return console_profiles.profile_home(
            self.feishu_profile_homes.get(profile), console_profiles.verified_profile(profile), self.feishu_home_url,
        )

    def identify_source(self, channel: SourceChannel) -> str:
        kind, sid = channel.source_type, channel.source_id
        custom = kind in self.sources
        if kind == SourceType.FEISHU_CHAT:
            endpoint = channel.target_endpoint
            chat = self.source_conversations.get(sid, endpoint if native_id(endpoint) else "")
            if not chat or any(char.isspace() for char in chat) or (native_id(endpoint) and chat != endpoint):
                raise ConfigError("Missing or conflicting Feishu source conversation identity")
            if custom or sid in self.feishu_pages:
                return chat
            profile_path = channel.auth_profile_path.strip()
            home = self._source_home(Path(channel.auth_profile_path).resolve()) if profile_path else self.feishu_home_url
            if not home or not native_id(endpoint):
                raise ConfigError(
                    "Missing source factory for FEISHU_CHAT: configure "
                    "FEISHU_WEB_HOME_URL and a 19-digit target_endpoint"
                )
            if not profile_path:
                raise ConfigError("Missing Feishu source browser profile binding")
            try:
                messenger_url(home)
            except ValueError:
                raise ConfigError("Invalid FEISHU_WEB_HOME_URL") from None
            return chat
        if custom or (kind == SourceType.NICHE_WEB_API and sid in self.api_sites) or (
            kind == SourceType.NICHE_WEB_BROWSER and sid in self.browser_sites
        ):
            return channel.target_endpoint
        raise ConfigError(f"Missing source factory for {kind.value}")

    def conversation(self, kind: SenderType, target_id: str) -> str | None:
        declared = self.target_conversations.get((kind, target_id))
        if kind == SenderType.FEISHU_REAL_ACCOUNT:
            chats = {target.conversation_id for (alias, _), target in self.conversations.items()
                     if alias == target_id}
            if declared:
                chats.add(declared)
            if len(chats) > 1:
                raise ConfigError("Conflicting real account conversation identities for one target")
            return next(iter(chats), None)
        return declared

    def destination_identity(self, kind: SenderType, target_id: str) -> tuple[str, str]:
        chat = self.conversation(kind, target_id)
        return ("feishu_conversation", chat) if chat else route_identity(kind, target_id)

    def source(
        self,
        channel: SourceChannel,
        bindings: SourceBindings,
        *,
        memory_limit_bytes: int | None = None,
    ) -> SourceAdapter:
        factory = self.sources.get(channel.source_type)
        if factory is not None:
            return factory(channel, bindings)
        sid = channel.source_id
        if channel.source_type == SourceType.NICHE_WEB_API and sid in self.api_sites:
            mode, site, credentials = self.api_sites[sid]
            return NicheWebApiSource(
                mode=mode,
                site=site,
                media=bindings.media,
                credentials=credentials,
                report_state=bindings.session_changed,
                sequences=bindings,
                http_client=bindings.client,
            )
        if (
            channel.source_type == SourceType.NICHE_WEB_BROWSER
            and sid in self.browser_sites
        ):
            return NicheWebBrowserSource(
                site=self.browser_sites[sid],
                media=bindings.media,
                report_state=bindings.session_changed,
                sequences=bindings,
                memory_limit_bytes=800_000_000 if memory_limit_bytes is None else memory_limit_bytes,
            )
        if channel.source_type == SourceType.FEISHU_CHAT:
            profile = Path(channel.auth_profile_path).resolve()
            account_ids = frozenset(
                account.expected_account_id for account in self.real_accounts.values() if account.user_data_dir == profile
            )
            parser = self.feishu_pages.get(sid)
            if parser is None:
                home = self._source_home(profile)
                if not home or not native_id(channel.target_endpoint):
                    raise ConfigError(
                        "Missing source factory for FEISHU_CHAT: configure "
                        "FEISHU_WEB_HOME_URL and a 19-digit target_endpoint"
                    )
                try:
                    def remember_tenant(actual: str, account: str) -> None:
                        known = console_profiles.verified_profile(profile)
                        if (account_ids and account not in account_ids) or (known and known.account not in (None, account)):
                            raise SourceError("feishu_account_identity_mismatch")
                        if known and feishu_origin(known.home) not in GENERIC_ORIGINS:
                            if known.home != actual:
                                raise SourceError("feishu_tenant_mismatch")
                            return
                        try:
                            console_profiles.record_login(profile, actual, account)
                        except OSError:
                            structlog.get_logger().warning("Could not save verified Feishu tenant for Profile")

                    parser = PlaywrightFeishuPageProtocol(
                        home, media=bindings.media, remember_tenant=remember_tenant,
                    )
                except ValueError:
                    raise ConfigError("Invalid FEISHU_WEB_HOME_URL") from None
            return FeishuWebSource(
                parser=parser,
                media=bindings.media,
                recovery=bindings,
                own_account_ids=account_ids,
                memory_limit_bytes=DEFAULT_FEISHU_MEMORY_LIMIT_BYTES if memory_limit_bytes is None else memory_limit_bytes,
            )
        raise ConfigError(f"Missing source factory for {channel.source_type.value}")


@dataclass
class Settings:
    db: Path
    env: Mapping[str, str] = field(repr=False)
    deployment: Deployment = field(repr=False)
    env_file: Path | None = None
    memory_limit_bytes: int = field(init=False)

    def __post_init__(self) -> None:
        raw_limit = self.env.get("FEISHU_MEMORY_LIMIT_BYTES")
        limit = DEFAULT_FEISHU_MEMORY_LIMIT_BYTES
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ConfigError("FEISHU_MEMORY_LIMIT_BYTES must be a positive integer") from None
            if limit <= 0:
                raise ConfigError("FEISHU_MEMORY_LIMIT_BYTES must be a positive integer")
        self.memory_limit_bytes = limit

    def receipt_key(self) -> bytes:
        key = self.env.get("FEISHU_RECEIPT_HMAC_KEY", "").encode("utf-8")
        if len(key) < 32:
            raise ConfigError("FEISHU_RECEIPT_HMAC_KEY requires at least 32 UTF-8 bytes")
        return key

    def webhook(self, target: ForwardTarget) -> WebhookEndpoint:
        route = target.target_id, target.sender_account_id
        endpoint = self.deployment.webhooks.get(route)
        if endpoint is None and self.env.get("FEISHU_DELIVERY_TARGET_ID") == target.target_id:
            try:
                endpoint = WebhookEndpoint(webhook_url=self.env.get("FEISHU_DELIVERY_WEBHOOK_URL", ""))
            except (ValueError, SendRejected):
                raise ConfigError("Invalid webhook target binding") from None
        if endpoint is None:
            raise ConfigError("Missing webhook target binding")
        return endpoint

    def validate_webhook_binding(self, snapshot: ConfigSnapshot) -> None:
        if not snapshot.rules:
            return
        target_id = self.env.get("FEISHU_DELIVERY_TARGET_ID", "")
        url = self.env.get("FEISHU_DELIVERY_WEBHOOK_URL", "")
        if not target_id and not url:
            return
        if not target_id or not url:
            raise ConfigError("FEISHU_DELIVERY_TARGET_ID 与 FEISHU_DELIVERY_WEBHOOK_URL 必须同时配置")
        if not any(target.sender_type == SenderType.FEISHU_WEBHOOK and target.target_id == target_id
                   for rule in snapshot.rules for target in rule.targets):
            raise ConfigError("FEISHU_DELIVERY_TARGET_ID 未匹配 rules.yaml 中的 Webhook target_id")
        try:
            WebhookEndpoint(webhook_url=url)
        except (ValueError, SendRejected):
            raise ConfigError("FEISHU_DELIVERY_WEBHOOK_URL 需要有效的 Webhook 地址") from None

    def app_bot(self, target: ForwardTarget) -> tuple[AppCredentials, AppBotDestination]:
        try:
            credentials = AppCredentials(
                app_id=self.env["FEISHU_APP_ID"], app_secret=self.env["FEISHU_APP_SECRET"]
            )
        except (ValueError, KeyError):
            raise ConfigError("Missing application bot credentials") from None
        if target.sender_account_id and (
            self.env.get("FEISHU_SENDER_ACCOUNT_ID", credentials.app_id) != target.sender_account_id
        ):
            raise ConfigError("Missing application bot account binding")
        try:
            destination = self.deployment.app_bot_destinations.get(target.target_id)
            if destination is None:
                destination = AppBotDestination(receive_id=target.target_id)
        except ValueError:
            raise ConfigError("Invalid application bot target binding") from None
        return credentials, destination

    def _real_history(self) -> dict[str, str]:
        deployment = self.deployment
        history: dict[str, str] = {}
        try:
            for target in deployment.conversations.values():
                url = messenger_url(target.url)
                if not native_id(target.conversation_id) or history.setdefault(
                    target.conversation_id, url
                ) != url:
                    raise ValueError("invalid or conflicting conversation binding")
            if any(not native_id(profile.expected_account_id) for profile in deployment.real_accounts.values()):
                raise ValueError("invalid account binding")
            for target in deployment.retired_conversations.values():
                history.setdefault(target.conversation_id, messenger_url(target.url))
            if not history:
                raise ValueError("missing conversation binding")
        except ValueError:
            raise ConfigError("Invalid Feishu Web account or conversation binding") from None
        return history

    def real_ui(self, key: bytes) -> FeishuWebUI | PlaywrightFeishuWebUI:
        if self.deployment.web_ui is not None:
            return replace(self.deployment.web_ui(key), receipt_key=key)
        history = self._real_history()
        return PlaywrightFeishuWebUI(
            trusted_origins=frozenset(
                feishu_origin(url) for url in (
                    *history.values(), *(row.url for row in self.deployment.retired_conversations.values())
                )
            ),
            home_url=next(iter(history.values())),
            history_url=history.__getitem__,
            receipt_key=key,
        )

    def require_real_route(self, target: ForwardTarget) -> None:
        if (
            (target.target_id, target.sender_account_id) not in self.deployment.conversations
            or target.sender_account_id not in self.deployment.real_accounts
        ):
            raise ConfigError("Missing real account target binding")

    def identify_target(self, target: ForwardTarget) -> str:
        kind = target.sender_type
        if kind == SenderType.FEISHU_REAL_ACCOUNT and self.env.get(RECEIPT_KEY, "").strip():
            self.receipt_key()
        if kind not in self.deployment.senders:
            if kind == SenderType.FEISHU_REAL_ACCOUNT:
                self.require_real_route(target)
                if self.deployment.web_ui is None:
                    self._real_history()
            elif kind == SenderType.FEISHU_WEBHOOK:
                self.webhook(target)
            elif kind == SenderType.FEISHU_APP_BOT:
                self.app_bot(target)
        chat = self.deployment.conversation(kind, target.target_id)
        if not chat or any(char.isspace() for char in chat):
            raise ConfigError(f"Missing or invalid conversation binding for {kind.value}")
        return chat


def _config(path: Path, settings: Settings | None = None) -> ConfigService:
    store = SQLiteRepositoryStore(path)
    parse_yaml = import_module("yaml").safe_load
    if settings is None:
        return ConfigService(store, parse_yaml)
    return ConfigService(
        store, parse_yaml,
        identify_source=settings.deployment.identify_source,
        identify_target=settings.identify_target,
        validate_snapshot=settings.validate_webhook_binding,
    )


def _python_deployment(reference: str) -> Deployment:
    # Installed console scripts do not put the working directory on sys.path.
    # Allow sibling imports only while loading an explicitly trusted deployment.
    file = Path(reference).suffix.lower() == ".py"
    directory = str(Path(reference).resolve().parent if file else Path.cwd())
    sys.path.insert(0, directory)
    try:
        if file:
            loaded = run_path(reference).get("deployment")
        else:
            loaded = getattr(import_module(reference), "deployment", None)
    finally:
        sys.path.remove(directory)
    if not isinstance(loaded, Deployment):
        raise ConfigError("Python configuration must export a Deployment as deployment")
    return loaded


def _runtime_env() -> dict[str, str]:
    dotenv = DotEnvSettingsSource(BaseSettings, env_file=".env", case_sensitive=True)
    env = {key: val for key, val in dotenv.env_vars.items() if val is not None}
    effective = merge_env(env, os.environ)
    key = "PLAYWRIGHT_BROWSERS_PATH"
    if not effective.get(key, "").strip() and key in env:
        effective[key] = env[key]
    return effective


def _settings(db: Path | None) -> Settings:
    env = _runtime_env()
    _set_browser_path(env)
    reference = env.get("FWD_DEPLOYMENT")
    if reference is None and Path("deployment.yaml").is_file():
        reference = "deployment.yaml"
    if not reference:
        deployment = Deployment()
    elif Path(reference).suffix.lower() in YAML_SUFFIXES:
        deployment = Deployment(**load_deployment_yaml(Path(reference)))
    else:
        deployment = _python_deployment(reference)
        structlog.get_logger().warning(
            "Legacy Python deployment loaded. Use deployment.yaml for data-only bindings."
        )
    if deployment.feishu_home_url is None and env.get("FEISHU_WEB_HOME_URL"):
        deployment = replace(deployment, feishu_home_url=env["FEISHU_WEB_HOME_URL"])
    return Settings(db or Path(env.get("FWD_DB_PATH", "forwarder.db")), env, deployment, Path.cwd() / ".env")


def _set_browser_path(env: Mapping[str, str]) -> None:
    key = "PLAYWRIGHT_BROWSERS_PATH"
    if os.environ.get(key, "").strip():
        return
    configured = env.get(key, "")
    if configured.strip():
        os.environ[key] = configured
        return
    sibling = Path.cwd().parent / "browsers"
    try:
        if sibling.is_dir() and next(sibling.iterdir(), None) is not None:
            os.environ[key] = str(sibling)
    except OSError:
        # An inaccessible optional cache must not stop the console from starting.
        pass


def _log_path(env: Mapping[str, str]) -> Path:
    configured = env.get("FWD_LOG_PATH")
    return Path(configured) if configured else _DEFAULT_LOG_PATH


def _console_snapshot(
    db: Path, env: Mapping[str, str], settings: Settings | None = None,
) -> ConsoleSnapshot:
    reference = env.get("FWD_DEPLOYMENT") or None
    suffix = Path(reference).suffix.lower() if reference else ""
    kind: Literal["YAML", "PY", "ENV"] = "ENV"
    state: Literal["ready", "unavailable", "legacy", "environment"] = "environment"
    deployment = settings.deployment if settings is not None else None
    if reference and suffix in YAML_SUFFIXES:
        kind, state = "YAML", "ready"
        if deployment is None:
            try:
                deployment = Deployment(**load_deployment_yaml(Path(reference)))
            except (ConfigError, OSError, ValueError):
                state = "unavailable"
    elif reference:
        kind, state = "PY", "ready" if deployment is not None else "legacy"

    bindings: list[tuple[SenderType, str]] = []
    credentials: list[str] = []
    if deployment is not None:
        bindings.extend((SenderType.FEISHU_WEBHOOK, alias) for alias, _ in deployment.webhooks)
        bindings.extend((SenderType.FEISHU_APP_BOT, alias) for alias in deployment.app_bot_destinations)
        bindings.extend((SenderType.FEISHU_REAL_ACCOUNT, account) for account in deployment.real_accounts)
        for endpoint in deployment.webhooks.values():
            credentials.extend((endpoint.webhook_url, endpoint.secret or ""))
    fallback_target = env.get("FEISHU_DELIVERY_TARGET_ID")
    if fallback_target and env.get("FEISHU_DELIVERY_WEBHOOK_URL"):
        bindings.append((SenderType.FEISHU_WEBHOOK, fallback_target))
    return ConsoleSnapshot(ConsoleInputs(
        db=db,
        log=_log_path(env),
        workdir=Path.cwd(),
        mode="companion" if settings is not None else "standalone",
        config_path=reference,
        config_format=kind,
        config_state=state,
        env=env,
        bindings=tuple(bindings),
        webhook_credentials=tuple(credentials),
    ))


def _alerts(
    settings: Settings, store: SQLiteRepositoryStore, client: httpx.AsyncClient
) -> AlertService:
    webhook, smtp = admin_alert_config(settings.env)
    primary = AdminFeishuAlertAdapter(webhook_url=webhook, client=client) if webhook else None
    fallback = AdminSmtpAlertAdapter(config=smtp) if smtp else None
    return AlertService(store, primary=primary, fallback=fallback)


async def _online_accounts_and_sources(
    store: SQLiteMaintenanceStore, alerts: AlertService
) -> None:
    async with store.transaction() as repo:
        entities = [
            f"source:{src.source_id}"
            for src in await repo.list_sources()
            if src.session_status == SessionStatus.ONLINE
        ]
        for account in await repo.list_account_ids():
            if await repo.get_account_session_status(account) == SessionStatus.ONLINE:
                entities.append(f"account:{account}")
    for entity in entities:
        await alerts.clear_offline(entity)


class Routes:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        media_root: Path,
        resources: AsyncExitStack,
    ) -> None:
        self.settings, self.client, self.root = settings, client, media_root
        self.resources = resources
        self.key = settings.env.get("FEISHU_RECEIPT_HMAC_KEY", "").encode("utf-8")
        self.shared: dict[SenderType, SenderAdapter] = {}
        self.routes: dict[ForwardTarget, SenderAdapter] = {}

    def _real_sender(self) -> SenderAdapter:
        kind = SenderType.FEISHU_REAL_ACCOUNT
        if kind not in self.shared:
            deployment = self.settings.deployment
            real = FeishuRealAccountSender(
                accounts=deployment.real_accounts, targets=deployment.conversations,
                retired_targets=deployment.retired_conversations, ui=self.settings.real_ui(self.key),
                media_root=self.root, memory_limit_bytes=self.settings.memory_limit_bytes,
                wait_for_profile=wait_for_profile,
            )
            self.resources.push_async_callback(real.close)
            self.shared[kind] = real
        return self.shared[kind]

    def prepare(self, target: ForwardTarget) -> None:
        if target in self.routes:
            return
        kind = target.sender_type
        if kind == SenderType.FEISHU_REAL_ACCOUNT and len(self.key) < 32:
            raise ConfigError("FEISHU_RECEIPT_HMAC_KEY requires at least 32 UTF-8 bytes")
        deployment = self.settings.deployment
        route = (target.target_id, target.sender_account_id)
        factory = deployment.senders.get(kind)
        if factory:
            if kind not in self.shared:
                self.shared[kind] = factory(
                    self.client, self.root, self.key, self.resources
                )
            sender = self.shared[kind]
        elif kind == SenderType.FEISHU_REAL_ACCOUNT:
            self.settings.require_real_route(target)
            sender = self._real_sender()
        elif kind == SenderType.FEISHU_WEBHOOK:
            endpoint = self.settings.webhook(target)
            sender = FeishuWebhookSender(
                endpoints={route: endpoint}, client=self.client
            )
        elif kind == SenderType.FEISHU_APP_BOT:
            creds, destination = self.settings.app_bot(target)
            sender = FeishuAppBotSender(
                accounts={target.sender_account_id: creds},
                targets={route: destination},
                client=self.client,
                media_root=self.root,
            )
        else:
            raise ConfigError("Missing real account deployment factory")
        self.routes[target] = sender

    def resolve(self, target: ForwardTarget) -> SenderAdapter:
        self.prepare(target)
        return self.routes[target]

    def resolve_mutation(self, target: ForwardTarget) -> SenderAdapter:
        deployment = self.settings.deployment
        if (target.sender_type == SenderType.FEISHU_REAL_ACCOUNT
                and target.sender_type not in deployment.senders
                and target.sender_account_id in deployment.real_accounts):
            return self._real_sender()
        return self.resolve(target)


class Callbacks:
    def __init__(self, ingestion: IngestionService, mutations: MutationService) -> None:
        self.ingestion, self.mutations = ingestion, mutations

    async def on_message(self, message: IncomingMessage) -> None:
        await self.ingestion.on_message(message)

    async def on_edit(self, message: EditedMessage) -> None:
        await self.mutations.on_edit(message)

    async def on_recall(
        self, *, source_id: str, native_msg_id: str, updated_at_ms: int
    ) -> None:
        await self.mutations.on_recall(
            source_id=source_id,
            native_msg_id=native_msg_id,
            updated_at_ms=updated_at_ms,
        )


@dataclass
class Runtime:
    settings: Settings
    bindings: SourceBindings
    routes: Routes
    config: ConfigService
    dispatcher: Dispatcher
    mutations: MutationService
    callbacks: Callbacks
    maintenance: MaintenanceService
    scanner: RecoveryScanner
    sources: dict[str, tuple[SourceChannel, SourceAdapter]] = field(
        default_factory=dict
    )
    recovered: dict[str, int] = field(default_factory=dict)
    dispatch_task: asyncio.Task[None] | None = None

    async def configure(self, snapshot: ConfigSnapshot, *, start: bool) -> None:
        proposed: dict[str, tuple[SourceChannel, SourceAdapter]] = {}
        for rule in snapshot.rules:
            if rule.status == EnableStatus.ENABLED:
                for target in rule.targets:
                    self.routes.prepare(target)
        for src in snapshot.sources:
            if src.status != EnableStatus.ENABLED:
                continue
            signature = replace(
                src,
                session_status=SessionStatus.ONLINE,
                offline_since_ms=None,
                last_watermark_ms=0,
                last_msg_at_ms=0,
            )
            existing = self.sources.get(src.source_id)
            if existing is not None and signature == existing[0]:
                proposed[src.source_id] = existing
                continue
            proposed[src.source_id] = (
                signature,
                self.settings.deployment.source(
                    src, self.bindings,
                    memory_limit_bytes=(self.settings.memory_limit_bytes
                                        if "FEISHU_MEMORY_LIMIT_BYTES" in self.settings.env else None),
                ),
            )
        changed = [
            sid for sid in proposed if proposed[sid] is not self.sources.get(sid)
        ]
        for sid, (_, adapter) in tuple(self.sources.items()):
            if proposed.get(sid) is not self.sources[sid]:
                await adapter.stop()
                del self.sources[sid]
        self.sources.update(proposed)
        if start:
            await self.start_sources(changed)

    async def start_sources(self, ids: Sequence[str]) -> None:
        async with asyncio.TaskGroup() as group:
            for sid in ids:
                group.create_task(self.start_source(sid))

    async def start_source(self, sid: str) -> None:
        async with self.bindings.checkpoints.transaction() as repo:
            src = await repo.get_source(sid)
            self.recovered[sid] = await repo.get_checkpoint("session_recover", sid) or 0
        if src is not None and src.status == EnableStatus.ENABLED:
            try:
                await self.sources[sid][1].start(src, self.callbacks)
            except asyncio.CancelledError:
                raise
            except Exception:
                async with self.bindings.store.transaction() as repo:
                    current = await repo.get_source(sid)
                if (
                    current is None
                    or current.session_status != SessionStatus.OFFLINE_ALERTED
                ):
                    raise
                structlog.get_logger().warning("source offline", source_id=sid)

    async def watch(self, snapshots: AsyncIterator[ConfigSnapshot]) -> None:
        async for snapshot in snapshots:
            async with self.source_lock:
                if not self.stopping:
                    await self.configure(snapshot, start=True)

    async def service_sessions(self) -> None:
        while True:
            async with self.bindings.checkpoints.transaction() as repo:
                requests = {
                    sid: await repo.get_checkpoint("session_recover", sid)
                    for sid in self.sources.copy()
                }
            for sid, request in requests.items():
                if request is not None and request > self.recovered.get(sid, 0):
                    async with self.source_lock:
                        if (
                            not self.stopping
                            and sid in self.sources
                            and request > self.recovered.get(sid, 0)
                        ):
                            await self.sources[sid][1].stop()
                            await self.start_source(sid)
            await asyncio.sleep(1)

    source_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stopping: bool = False

    async def stop_sources(self) -> None:
        self.stopping = True
        async with self.source_lock, AsyncExitStack() as cleanup:
            for _, adapter in tuple(self.sources.values()):
                cleanup.push_async_callback(adapter.stop)

    async def serve(self, snapshots: AsyncIterator[ConfigSnapshot]) -> None:
        async with AsyncExitStack() as cleanup:
            alerts = self.bindings.alerts
            await alerts.start()
            cleanup.push_async_callback(self.scanner.stop)
            cleanup.push_async_callback(alerts.stop)
            await self.scanner.start()
            cleanup.push_async_callback(self.maintenance.stop)
            await self.maintenance.start()
            tasks: list[asyncio.Task[None]] = []
            cleanup.push_async_callback(_cancel, tasks)
            cleanup.push_async_callback(self.stop_sources)
            self.dispatch_task = asyncio.create_task(self.dispatcher.run())
            tasks.append(self.dispatch_task)
            tasks.append(asyncio.create_task(self.mutation_loop()))
            try:
                async with self.source_lock:
                    tasks.extend(
                        [
                            asyncio.create_task(self.watch(snapshots)),
                            asyncio.create_task(self.service_sessions()),
                        ]
                    )
                    await self.start_sources(tuple(self.sources))
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                raise RuntimeError("A daemon task exited unexpectedly")
            finally:
                self.stopping = True

    async def mutation_loop(self) -> None:
        while True:
            work = asyncio.create_task(self.mutations.recover_pending())
            try:
                await asyncio.shield(work)
            finally:
                await work
            await asyncio.sleep(2)


async def _cancel(tasks: Sequence[asyncio.Task[Any]]) -> None:
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def build_runtime(
    settings: Settings,
) -> AsyncIterator[tuple[Runtime, AsyncIterator[ConfigSnapshot]]]:
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(open_database(settings.db))
        store = SQLiteRepositoryStore(settings.db)
        checkpoints = SQLiteMaintenanceStore(settings.db)
        client = await stack.enter_async_context(httpx.AsyncClient())
        alerts = _alerts(settings, store, client)
        await _online_accounts_and_sources(checkpoints, alerts)
        config = _config(settings.db)
        root = Path(
            settings.env.get("FWD_MEDIA_ROOT", str(settings.db.parent / "media"))
        )
        routes = Routes(settings, client, root, stack)
        wake = asyncio.Event()

        async def sleep(delay: float) -> None:
            if asyncio.current_task() is not runtime.dispatch_task:
                await asyncio.sleep(delay)
                return
            try:
                async with asyncio.timeout(delay):
                    await wake.wait()
            except TimeoutError:
                pass
            wake.clear()

        identify_destination = settings.deployment.destination_identity
        dispatcher = Dispatcher(
            store, resolve_sender=routes.resolve, alerts=alerts, sleep=sleep,
            identify_destination=identify_destination,
        )
        mutations = MutationService(
            store, resolve_sender=routes.resolve_mutation, alerts=alerts,
            identify_destination=identify_destination,
        )
        ingestion = IngestionService(
            store, record_skip=lambda reason: structlog.get_logger().info(reason),
            identify_destination=identify_destination,
        )
        maintenance = MaintenanceService(
            checkpoints,
            alerts,
            LocalMaintenanceIO(
                checkpoints,
                media_root=root,
                data_dir=settings.db.parent,
                sample=_sample,
            ),
        )
        scanner = RecoveryScanner(
            store,
            recover_stale_claim=dispatcher.recover_stale_claim,
            wake_dispatcher=wake.set,
        )
        bindings = SourceBindings(
            store,
            checkpoints,
            alerts,
            MediaManager(cache_dir=root, client=client),
            client,
        )
        runtime = Runtime(
            settings,
            bindings,
            routes,
            config,
            dispatcher,
            mutations,
            Callbacks(ingestion, mutations),
            maintenance,
            scanner,
        )
        snapshots = await stack.enter_async_context(aclosing(_snapshots(config)))
        await runtime.configure(await anext(snapshots), start=False)
        yield runtime, snapshots


async def _snapshots(config: ConfigService) -> AsyncGenerator[ConfigSnapshot, None]:
    async for snapshot in config.watch(poll_interval=2.0):
        yield snapshot


async def _serve(settings: Settings) -> None:
    async with build_runtime(settings) as (runtime, snapshots):
        await runtime.serve(snapshots)


async def _daemon(settings: Settings) -> None:
    await _until_signal(_serve(settings))


async def _until_signal(operation: Coroutine[Any, Any, None]) -> None:
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    previous = {}

    def stop(signum: int, frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(stopping.set)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, stop)
        service = asyncio.create_task(operation)
        wait = asyncio.create_task(stopping.wait())
        try:
            done, _ = await asyncio.wait(
                (service, wait), return_when=asyncio.FIRST_COMPLETED
            )
            if service in done:
                await service
        finally:
            await _cancel([service])
            wait.cancel()
            await asyncio.gather(wait, return_exceptions=True)
            if not service.cancelled():
                service.result()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _execute(operation: Coroutine[Any, Any, _T]) -> _T:
    try:
        return asyncio.run(operation)
    except ConfigError as exc:
        typer.echo(_safe_text(str(exc)), err=True)
        raise typer.Exit(2) from None
    except Exception as exc:
        typer.echo(f"Operation failed ({type(exc).__name__})", err=True)
        raise typer.Exit(1) from None


@app.callback()
def main(
    ctx: typer.Context, db: Annotated[Path | None, typer.Option("--db")] = None
) -> None:
    if ctx.invoked_subcommand == "convert-deployment":
        return
    ctx.call_on_close(configure_logging())
    if ctx.invoked_subcommand in {"console", "config-ui"}:
        ctx.obj = db
        return
    if ctx.invoked_subcommand == "reset-runtime":
        return
    try:
        ctx.obj = _settings(db)
    except ConfigError:
        typer.echo("Invalid deployment configuration", err=True)
        raise typer.Exit(2) from None
    except Exception:
        typer.echo("Cannot load deployment configuration", err=True)
        raise typer.Exit(1) from None


@auth.command("login")
def auth_login(
    ctx: typer.Context,
    source: Annotated[str, typer.Option("--source", help="规则中的飞书采集源 ID")],
    output: Annotated[Path | None, typer.Option(help="临时二维码 PNG 路径，须为新文件")] = None,
    home_url: Annotated[str | None, typer.Option(help="飞书租户的 /next/messenger/ 入口")] = None,
    timeout: Annotated[int, typer.Option(min=1, help="等待扫码登录的秒数")] = 300,
    update_env: Annotated[bool | None, typer.Option("--update-env/--no-update-env")] = None,
) -> None:
    """使用绑定的采集 Profile 在无界面服务器上扫码登录。"""
    settings: Settings = ctx.obj
    env_file = settings.env_file or Path(".env")

    async def authenticate() -> None:
        original = private_bytes(env_file)
        channel = None
        if settings.db.is_file():
            async with SQLiteRepositoryStore(settings.db).transaction() as repo:
                channel = await repo.get_source(source)
        if channel is None and Path("rules.yaml").is_file():
            rules = _config(settings.db).parse(Path("rules.yaml").read_text(encoding="utf-8"))
            channel = next((item for item in rules.sources if item.source_id == source), None)
        if channel is None or channel.source_type != SourceType.FEISHU_CHAT or not channel.auth_profile_path.strip():
            raise ConfigError("请指定已绑定 auth_profile_path 的 FEISHU_CHAT 采集源")
        home = home_url or settings.deployment.feishu_home_url or ""
        actual = await feishu_login.login(Path(channel.auth_profile_path), home, output, timeout, typer.echo)
        typer.echo(f"登录成功，实际飞书入口为 {actual}")
        if update_env or (update_env is None and typer.confirm("将此入口同步到 .env 的 FEISHU_WEB_HOME_URL？", default=False)):
            feishu_login.save_home(env_file, actual, original)
            typer.echo("已保存 .env。显式配置的部署入口或进程环境仍按原优先级生效。")

    _execute(authenticate())


@app.command("feishu-chats")
def list_feishu_chats(
    ctx: typer.Context,
    profile: Annotated[Path, typer.Option(help="已登录的 Chromium Profile 目录")],
    as_json: Annotated[bool, typer.Option("--json", help="输出 JSON 数组")] = False,
) -> None:
    """列出侧栏中可验证的飞书会话名称和 19 位 ID。"""
    settings: Settings = ctx.obj
    chats = _execute(feishu_chats.read_visible(profile, settings.deployment.feishu_home_url))
    if as_json:
        typer.echo(json.dumps(chats, ensure_ascii=False))
        return
    typer.echo("会话 ID\t名称\t会话类型（可见会话）")
    for chat in chats:
        name = "".join(character for character in chat["name"] if character.isprintable())
        typer.echo(f"{chat['chat_id']}\t{name}\t未确认")


@app.command("convert-deployment")
def convert_deployment(
    source: Annotated[str, typer.Option(help="Trusted Python file or module name.")],
    output: Annotated[Path, typer.Option(help="Private .yaml or .yml output file.")],
    overwrite: bool = False,
) -> None:
    """Export data-only bindings from a legacy Python deployment."""
    if Path(source).suffix.lower() in YAML_SUFFIXES:
        typer.echo("Conversion requires a trusted Python deployment", err=True)
        raise typer.Exit(2)
    try:
        with ExitStack() as private_load:
            sink = private_load.enter_context(open(os.devnull, "w", encoding="utf-8"))
            private_load.enter_context(redirect_stdout(sink))
            private_load.enter_context(redirect_stderr(sink))
            private_load.callback(configure_logging(sink))
            deployment = _python_deployment(source)
    except (Exception, SystemExit):
        typer.echo("Cannot load trusted Python deployment for conversion", err=True)
        raise typer.Exit(2) from None
    try:
        save_deployment_yaml(output, deployment_yaml(deployment), overwrite=overwrite)
    except ConfigError as exc:
        typer.echo(_safe_text(str(exc)), err=True)
        raise typer.Exit(2) from None
    except Exception:
        typer.echo("Cannot convert deployment configuration", err=True)
        raise typer.Exit(1) from None
    typer.echo("Deployment YAML saved")


async def _open_console_browser(url: str) -> None:
    logger = structlog.get_logger()
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        logger.info("Local console browser unavailable without a graphical session")
        return
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import sys, webbrowser; sys.exit(0 if webbrowser.open(sys.argv[1]) else 1)",
            url,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, NotImplementedError):
        logger.info("Local console browser could not be opened")
        return
    try:
        if await asyncio.wait_for(process.wait(), timeout=3) != 0:
            logger.info("Local console browser could not be opened")
    except TimeoutError:
        logger.info("Local console browser startup timed out")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def _wait_for_console(worker: Thread) -> None:
    while worker.is_alive():
        await asyncio.sleep(0.2)
    raise RuntimeError("Local console service stopped")


def _console_candidate(
    db: Path, values: DeploymentValues | None, env: Mapping[str, str],
    previous: ConfigSnapshot, startup: Settings | None,
) -> Candidate:
    legacy = bool(env.get("FWD_DEPLOYMENT")) and values is None
    if legacy:
        if startup is None or dict(env) != dict(startup.env):
            raise ConfigError("Apply legacy Python settings from the CLI after environment changes")
        pending = startup
    else:
        deployment = Deployment(**values) if values is not None else Deployment()
        if deployment.feishu_home_url is None and env.get("FEISHU_WEB_HOME_URL"):
            deployment = replace(deployment, feishu_home_url=env["FEISHU_WEB_HOME_URL"])
        pending = Settings(db, env, deployment)

    restart = startup is not None and (pending.deployment != startup.deployment or dict(env) != dict(startup.env))
    if startup is not None and restart:
        original = startup.deployment
        for rule in previous.rules:
            for target in rule.targets:
                before = original.conversation(target.sender_type, target.target_id)
                after = pending.deployment.conversation(target.sender_type, target.target_id)
                if before is not None and after != before:
                    raise ConfigError("Use a new target alias when the physical conversation changes")
        for source in previous.sources:
            sid = source.source_id
            if original.source_conversations.get(sid, source.target_endpoint) != pending.deployment.source_conversations.get(sid, source.target_endpoint):
                raise ConfigError("Use a new source alias when the physical conversation changes")

    admin_alert_config(pending.env)

    def activate() -> None:
        if startup is not None:
            startup.deployment = pending.deployment
            startup.env = pending.env
            startup.memory_limit_bytes = pending.memory_limit_bytes

    return Candidate(ConfigService(
        SQLiteRepositoryStore(db), parse_config_yaml,
        identify_source=pending.deployment.identify_source, identify_target=pending.identify_target,
        validate_snapshot=pending.validate_webhook_binding,
    ), restart, activate if startup is not None else None)


@dataclass(frozen=True)
class _HotApply:
    apply: Callable[[], int]
    activate: Callable[[], None]
    result: Future[int]

    def close(self) -> None:
        if not self.result.done():
            self.result.set_exception(ConfigError("The forwarding service is stopping"))


async def _serve_companion(
    settings: Settings, requested: asyncio.Queue[RestartPlan | _HotApply], editor: ConsoleConfiguration,
    browser_url: str | None,
    reset: runtime_reset.RuntimeReset | None = None,
) -> bool:
    browser = None
    try:
        while True:
            engine = asyncio.create_task(_daemon(settings))
            if browser_url is not None and browser is None:
                browser = asyncio.create_task(_open_console_browser(browser_url))
            waiting = asyncio.create_task(requested.get())
            plan = None
            try:
                watched = (engine, waiting) if reset is None else (engine, waiting, reset.requested)
                done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                if waiting in done:
                    plan = waiting.result()
                if engine in done:
                    await engine
                    return False
                if reset is not None and reset.requested in done:
                    editor.cancel_profiles()
                engine.cancel()
                try:
                    await engine
                except asyncio.CancelledError:
                    pass
                if reset is not None and reset.requested in done:
                    reset.drained = True
                    return True
                assert plan is not None
                commit = asyncio.create_task(asyncio.to_thread(plan.apply))
                try:
                    try:
                        version = await asyncio.shield(commit)
                    finally:
                        await commit
                except Exception as exc:
                    if isinstance(plan, _HotApply):
                        plan.result.set_exception(exc)
                        continue
                    editor.restart_failed()
                    structlog.get_logger().warning("Console restart apply failed; restoring the preceding engine")
                else:
                    if isinstance(plan, _HotApply):
                        plan.activate()
                        plan.result.set_result(version)
                        continue
                    return True
            finally:
                await _cancel([engine, waiting])
                if plan is None and waiting.done() and not waiting.cancelled():
                    plan = waiting.result()
                if plan is not None:
                    plan.close()
    finally:
        if browser is not None:
            await _cancel([browser])


async def _serve_local_console(
    host: str, port: int, open_browser: bool, *, db: Path | None = None,
    settings: Settings | None = None,
    cold: bool = False,
) -> bool:
    async with AsyncExitStack() as lifetime:
        shutdown = ExitStack()
        lifetime.push_async_callback(asyncio.to_thread, shutdown.close)
        try:
            env = settings.env if settings is not None else _runtime_env()
            if cold:
                _set_browser_path(env)
            path = settings.db if settings is not None else db or Path(env.get("FWD_DB_PATH", "forwarder.db"))
            reset = None
            if (settings is not None and runtime_reset.container_runtime()
                    and path.resolve().parent == runtime_reset.ROOT / "data"
                    and _log_path(env).resolve().parent == runtime_reset.ROOT / "logs"):
                reset = runtime_reset.RuntimeReset()
                await lifetime.enter_async_context(reset.listen())
            view = _console_snapshot(path, env, settings)
            loop = asyncio.get_running_loop()
            requested: asyncio.Queue[RestartPlan | _HotApply] = asyncio.Queue()
            closing = False

            def enqueue(plan: RestartPlan | _HotApply) -> None:
                if closing:
                    plan.close()
                else:
                    requested.put_nowait(plan)

            def schedule_restart(plan: RestartPlan) -> None:
                loop.call_soon_threadsafe(enqueue, plan)

            def hot_apply(operation: Callable[[], int], activate: Callable[[], None] | None) -> int:
                assert settings is not None and activate is not None

                def publish() -> None:
                    activate()
                    view.update(_console_snapshot(path, settings.env, settings))

                result: Future[int] = Future()
                loop.call_soon_threadsafe(enqueue, _HotApply(operation, publish, result))
                return result.result()

            def recover_profile(directory: Path) -> None:
                assert settings is not None
                asyncio.run_coroutine_threadsafe(_recover_profile_sessions(settings, directory), loop).result()

            reference = env.get("FWD_DEPLOYMENT")
            managed = settings is not None and (not reference or Path(reference).suffix.lower() in YAML_SUFFIXES)
            editor = ConsoleConfiguration(
                origin=f"http://{host}:{port}", root=Path.cwd(), db=path,
                reference=reference, overrides=os.environ,
                build=lambda values, data, previous: _console_candidate(path, values, data, previous, settings),
                restart=schedule_restart if settings is not None else None,
                cold=cold,
                hot_apply=hot_apply if managed else None,
                browser_loop=loop if managed else None,
                recover_profile=recover_profile if managed else None,
            )
            view.configuration = editor
            shutdown.callback(editor.close)
            listener = (
                start_console(host, port, view, allow_wildcard=True)
                if host == WILDCARD_HOST else start_console(host, port, view)
            )
            worker = shutdown.enter_context(listener)
        except Exception:
            if settings is None:
                raise ConfigError("Cannot start local console. Check the port and bundled assets.") from None
            structlog.get_logger().warning("Local console could not start; forwarding continues")
            await _daemon(settings)
            return False
        url = f"http://{HOST}:{port}/"
        typer.echo(f"Local console {url}", err=True)
        browser = asyncio.create_task(_open_console_browser(url)) if open_browser and settings is None else None
        try:
            if settings is None:
                await _until_signal(_wait_for_console(worker))
                return False
            return await _serve_companion(settings, requested, editor, url if open_browser else None, reset)
        finally:
            if browser is not None:
                await _cancel([browser])
            closing = True
            while not requested.empty():
                requested.get_nowait().close()
            await asyncio.to_thread(shutdown.close)
            if reset is not None and reset.requested.done():
                ok = False
                try:
                    if reset.drained:
                        for handler in logging.getLogger().handlers:
                            if isinstance(handler, RotatingFileHandler):
                                handler.flush()
                                handler.close()
                        await asyncio.to_thread(
                            runtime_reset.reset_files, runtime_reset.ROOT, engine_lock(path),
                        )
                        ok = True
                except (ConfigError, OSError, subprocess.SubprocessError):
                    typer.echo("Runtime reset failed", err=True)
                finally:
                    await reset.complete(ok)


def _restart_console_process(db: Path, port: int) -> None:
    if os.environ.get("FWD_CONSOLE_RESTART_MODE") in {"systemd", "docker"}:
        raise typer.Exit(75)
    args = [
        sys.executable, "-m", "fwd.cli.main", "--db", str(db), "run",
        "--console", "--console-port", str(port),
    ]
    if os.name == "nt":
        args = [subprocess.list2cmdline([item]) for item in args]
    try:
        os.execv(sys.executable, args)
    except OSError:
        typer.echo("Could not re-execute the console daemon. Start fwd-cli run --console.", err=True)
        raise typer.Exit(1) from None


ConsolePort = Annotated[int, typer.Option(min=1, max=65535)]


def _console_host(port: int) -> str:
    host = os.environ.get("FWD_CONSOLE_HOST", HOST)
    try:
        validate_address(host, port, allow_wildcard=True)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="FWD_CONSOLE_HOST") from None
    return host


@app.command()
def console(
    ctx: typer.Context,
    host: Annotated[str | None, typer.Option(help="Explicit loopback address.")] = None,
    port: ConsolePort = PORT,
    open_browser: bool = False,
) -> None:
    """View the local forwarding snapshot without starting the engine."""
    if host is None:
        host = _console_host(port)
    else:
        try:
            validate_address(host, port)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--host/--port") from None
    _execute(_serve_local_console(host, port, open_browser, db=cast(Path | None, ctx.obj)))


@app.command("config-ui")
def config_ui(ctx: typer.Context, port: ConsolePort = PORT, open_browser: bool = False) -> None:
    """启动只绑定本机的冷更改配置台。"""
    _execute(_serve_local_console(
        _console_host(port), port, open_browser, db=cast(Path | None, ctx.obj), cold=True,
    ))


@app.command()
def run(
    ctx: typer.Context,
    console: bool = False,
    console_port: ConsolePort = PORT,
    open_browser: bool = False,
) -> None:
    """Run the forwarding daemon."""
    if open_browser and not console:
        raise typer.BadParameter("--open-browser requires --console", param_hint="--open-browser")
    console_host = _console_host(console_port) if console else None
    settings = cast(Settings, ctx.obj)
    if settings.env_file is not None:
        try:
            admin_alert_config(settings.env)
        except ConfigError as exc:
            typer.echo(_safe_text(str(exc)), err=True)
            raise typer.Exit(2) from None
        try:
            file_key = initialize_receipt_key(settings.env_file)
        except (OSError, ValueError):
            typer.echo("Cannot initialize FEISHU_RECEIPT_HMAC_KEY in .env", err=True)
            raise typer.Exit(2) from None
        process_key = os.environ.get(RECEIPT_KEY, "")
        settings.env = dict(settings.env) | {RECEIPT_KEY: process_key if process_key.strip() else file_key}
    def active_secrets() -> tuple[str, ...]:
        return (
            *(settings.env.get(name, "") for name in _RUNTIME_SECRET_NAMES),
            *(value for endpoint in settings.deployment.webhooks.values()
              for value in (endpoint.webhook_url, endpoint.secret or "")),
        )

    ctx.call_on_close(configure_logging(log_path=_log_path(settings.env), secrets=active_secrets))
    restart = False
    try:
        with ExitStack() as lease:
            try:
                lease.enter_context(file_lock(engine_lock(settings.db)))
            except OSError as error:
                message = (
                    "A forwarding daemon already holds this database"
                    if isinstance(error, LockUnavailable) else "Cannot acquire forwarding database lock"
                )
                typer.echo(message, err=True)
                raise typer.Exit(1) from None
            if console_host is not None:
                restart = _execute(_serve_local_console(
                    console_host, console_port, open_browser, settings=settings,
                ))
            else:
                _execute(_daemon(settings))
    finally:
        if restart:
            ctx.close()
    if restart:
        _restart_console_process(settings.db, console_port)


@app.command()
def apply(
    ctx: typer.Context,
    path: Annotated[
        Path, typer.Option("-f", exists=True, dir_okay=False, readable=True)
    ],
) -> None:
    async def commit() -> int:
        try:
            document = path.read_text(encoding="utf-8")
        except UnicodeError:
            raise ConfigError("Expected a UTF-8 YAML file") from None
        return await _config(ctx.obj.db, ctx.obj).apply(document)

    typer.echo(f"Applied config version {_execute(commit())}")


@app.command("reset-runtime")
def reset_runtime(yes: Annotated[bool, typer.Option("--yes")] = False) -> None:
    """Clear this Docker instance's configuration, data, logs and browser profiles."""
    if not yes:
        raise typer.BadParameter("Reset requires --yes", param_hint="--yes")
    _execute(runtime_reset.request_reset(typer.echo))


Scope = Annotated[str | None, typer.Option()]
Limit = Annotated[int, typer.Option(min=1, max=2**63 - 1)]


@app.command()
def purge(ctx: typer.Context, customer: Scope = None, rule: Scope = None) -> None:
    count = _execute(_config(ctx.obj.db).purge(customer_id=customer, rule_id=rule))
    typer.echo(f"Cancelled {count} tasks")


async def _dead_letter(repo: Repositories, task_id: int) -> tuple[DeliveryTask, bool]:
    task = await repo.get_task(task_id)
    if task is None or task.status != DeliveryStatus.DEAD_LETTER:
        raise ConfigError("Select a dead-letter task")
    customer = await repo.get_customer(task.customer_id)
    if customer is None:
        raise ConfigError("Unknown customer")
    return task, customer.status == EnableStatus.DISABLED


async def _replay(settings: Settings, task_id: int, force: bool) -> None:
    store = SQLiteRepositoryStore(settings.db)
    async with store.transaction() as repo:
        original, disabled = await _dead_letter(repo, task_id)
    if disabled:
        if not force:
            raise ConfigError("Disabled customer requires --force-disabled")
        for prompt, expected in (
            ("Enter the customer ID", original.customer_id),
            ("Type CONFIRM FORCE REPLAY", "CONFIRM FORCE REPLAY"),
        ):
            try:
                answer = typer.prompt(prompt, default="", show_default=False)
            except (typer.Abort, EOFError, KeyboardInterrupt):
                raise ConfigError("Replay confirmation required") from None
            if answer != expected:
                raise ConfigError("Replay confirmation did not match")
    async with store.transaction() as repo:
        task, now_disabled = await _dead_letter(repo, task_id)
        if task != original or now_disabled != disabled:
            raise ConfigError("Task or customer changed during confirmation")
        updated = replace(
            task,
            status=DeliveryStatus.PENDING,
            retry_count=0,
            force_replay_flag=disabled,
            locked_at_ms=None,
            next_retry_at_ms=0,
            updated_at_ms=_now(),
            downstream_msg_id=None,
            delivered_at_ms=None,
        )
        if not await repo.transition_task(
            updated,
            expected_status=task.status,
            expected_locked_at_ms=task.locked_at_ms,
        ):
            raise ConfigError("Task changed during replay")


@app.command()
def replay(
    ctx: typer.Context,
    task_id: Annotated[int, typer.Option(min=1, max=2**63 - 1)],
    force_disabled: bool = False,
) -> None:
    _execute(_replay(ctx.obj, task_id, force_disabled))
    typer.echo(f"Queued task {task_id}")


async def _pause(settings: Settings, paused: bool) -> None:
    async with SQLiteRepositoryStore(settings.db).transaction() as repo:
        await repo.set_globally_paused(paused, now_ms=_now())


@app.command("pause-all")
def pause_all(ctx: typer.Context) -> None:
    _execute(_pause(ctx.obj, True))
    typer.echo("Global pause enabled")


@app.command("resume-all")
def resume_all(ctx: typer.Context) -> None:
    _execute(_pause(ctx.obj, False))
    typer.echo("Global pause disabled")


async def _recover_session(
    settings: Settings, source_id: str | None, account_id: str | None
) -> str:
    if (source_id is None) == (account_id is None):
        raise ConfigError("Select exactly one source or account")
    checkpoints = SQLiteMaintenanceStore(settings.db)
    async with httpx.AsyncClient() as client:
        alerts = _alerts(settings, SQLiteRepositoryStore(settings.db), client)
        async with checkpoints.transaction() as repo:
            now = _now()
            source = None
            since = None
            if source_id is not None:
                source = await repo.get_source(source_id)
                if source is None:
                    raise ConfigError("Unknown source")
                previous = source.session_status
                since = (
                    source.offline_since_ms
                    if source.source_type == SourceType.FEISHU_CHAT
                    else None
                )
                entity = f"source:{source_id}"
            else:
                assert account_id is not None
                status = await repo.get_account_session_status(account_id)
                if status is None and not any(
                    target.sender_account_id == account_id and account_id.strip()
                    for rule in await repo.list_rules()
                    for target in rule.targets
                ):
                    raise ConfigError("Unknown account")
                previous = status or SessionStatus.ONLINE
                entity = f"account:{account_id}"
            await repo.record_session_change(
                source_id=source_id,
                account_id=account_id or "",
                from_status=previous,
                to_status=SessionStatus.ONLINE,
                offline_since_ms=since,
                reason="manual recovery",
                created_at_ms=now,
            )
            inline = (
                source is not None
                and since is not None
                and 0 <= now - since <= 3_600_000
                and settings.deployment.history is not None
            )
            if source_id is not None and not inline:
                revision = await repo.get_checkpoint("session_recover", source_id) or 0
                await repo.set_checkpoint("session_recover", source_id, revision + 1)
        try:
            await alerts.clear_offline(entity)
            if (
                inline
                and source is not None
                and settings.deployment.history is not None
            ):
                async with settings.deployment.history(source) as adapter:
                    await adapter.backfill(
                        last_watermark_ms=source.last_watermark_ms, recovered_at_ms=now
                    )
                async with checkpoints.transaction() as repo:
                    current = await repo.get_source(source.source_id)
                    if (
                        current
                        and current.session_status == SessionStatus.ONLINE
                        and current.offline_since_ms == since
                    ):
                        await repo.record_session_change(
                            source_id=source.source_id,
                            account_id="",
                            from_status=SessionStatus.ONLINE,
                            to_status=SessionStatus.ONLINE,
                            offline_since_ms=None,
                            reason="backfill complete",
                            created_at_ms=_now(),
                        )
                return "ONLINE; backfill complete"
        finally:
            if inline and source_id is not None:
                async with checkpoints.transaction() as repo:
                    revision = (
                        await repo.get_checkpoint("session_recover", source_id) or 0
                    )
                    await repo.set_checkpoint(
                        "session_recover", source_id, revision + 1
                    )
        return "ONLINE 已落盘，待守护进程接续" if source_id is not None else "ONLINE"


async def _recover_profile_sessions(settings: Settings, directory: Path) -> None:
    async with SQLiteMaintenanceStore(settings.db).transaction() as repo:
        sources = [
            source.source_id for source in await repo.list_sources()
            if source.source_type == SourceType.FEISHU_CHAT
            and source.status == EnableStatus.ENABLED
            and source.auth_profile_path
            and Path(source.auth_profile_path).resolve() == directory
            and source.session_status != SessionStatus.ONLINE
        ]
        accounts = [
            account_id for account_id, binding in settings.deployment.real_accounts.items()
            if binding.user_data_dir == directory
            and await repo.get_account_session_status(account_id) not in (None, SessionStatus.ONLINE)
        ]
    for source_id in sources:
        await _recover_session(settings, source_id, None)
    for account_id in accounts:
        await _recover_session(settings, None, account_id)


@app.command("session-recover")
def session_recover(
    ctx: typer.Context, source: Scope = None, account: Scope = None
) -> None:
    typer.echo(_execute(_recover_session(ctx.obj, source, account)))


async def _status(
    settings: Settings, customer: str | None, limit: int
) -> dict[str, object]:
    async with SQLiteRepositoryStore(settings.db).transaction() as repo:
        customers = [
            row
            for row in await repo.list_customers()
            if customer is None or row.customer_id == customer
        ]
        ids = {
            rule.source_id
            for rule in await repo.list_rules()
            if rule.customer_id == customer
        }
        sources = [
            row
            for row in await repo.list_sources()
            if customer is None or row.source_id in ids
        ]
        version, paused = await repo.config_version(), await repo.is_globally_paused()
    async with open_database(settings.db) as connection:
        rows = await connection.execute_fetchall(
            """SELECT status, COUNT(*) FROM delivery_tasks WHERE status IN ('PENDING','SENDING','RETRY_WAIT')
               AND (? IS NULL OR customer_id=?) GROUP BY status""",
            (customer, customer),
        )
    io = LocalMaintenanceIO(
        SQLiteMaintenanceStore(settings.db),
        media_root=settings.db.parent / "media",
        data_dir=settings.db.parent,
        sample=_sample,
    )
    memory, disk = await io.sample_resources()
    return dict(
        config_version=version,
        global_paused=paused,
        customers=[
            dict(customer_id=row.customer_id, status=row.status)
            for row in customers[:limit]
        ],
        sources=[
            dict(
                source_id=src.source_id,
                session_status=src.session_status,
                status=src.status,
            )
            for src in sources[:limit]
        ],
        backlog={str(row[0]): int(row[1]) for row in rows},
        resources=dict(memory_percent=memory, disk_percent=disk),
    )


def _output(data: object) -> None:
    typer.echo(json.dumps(_safe(data), ensure_ascii=False))


@app.command()
def status(ctx: typer.Context, customer: Scope = None, limit: Limit = 20) -> None:
    _output(_execute(_status(ctx.obj, customer, limit)))


@dlq.command("list")
def list_dead_letters(
    ctx: typer.Context, customer: Scope = None, limit: Limit = 20
) -> None:
    async def select() -> list[dict[str, object]]:
        async with SQLiteRepositoryStore(ctx.obj.db).transaction() as repo:
            rows = await repo.list_dead_letters(customer_id=customer, limit=limit)
            return [
                dict(
                    task_id=row.task_id,
                    customer_id=row.customer_id,
                    rule_id=row.rule_id,
                    status=row.status,
                    retry_count=row.retry_count,
                    updated_at_ms=row.updated_at_ms,
                )
                for row in rows
            ]

    _output(_execute(select()))


if __name__ == "__main__":
    # Use the same Deployment class as legacy modules that import fwd.cli.main.
    from fwd.cli.main import app as cli_app

    cli_app()
