"""Load and atomically save data-only deployment bindings."""

import os
import sys
from importlib import import_module
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from fwd.adapters.feishu_dom import messenger_url, native_id
from fwd.adapters.senders.feishu_app_bot import AppBotDestination
from fwd.adapters.senders.feishu_real_acct import AccountProfile, ConversationTarget
from fwd.adapters.senders.feishu_webhook import WebhookEndpoint
from fwd.application.config_service import ConfigError
from fwd.domain.models import SenderType
from fwd.ports.sender_adapter import SendRejected

if TYPE_CHECKING:
    from fwd.cli.main import Deployment

YAML_SUFFIXES = {".yaml", ".yml"}
PYTHON_EXTENSIONS = (
    "sources",
    "senders",
    "history",
    "web_ui",
    "api_sites",
    "browser_sites",
    "feishu_pages",
)
_Nonempty = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
_Identity = Annotated[str, StringConstraints(pattern=r"^[^\s\x00-\x1f\x7f]+$")]
_SenderType = Literal["FEISHU_WEBHOOK", "FEISHU_APP_BOT", "FEISHU_REAL_ACCOUNT"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Webhook(_StrictModel):
    target_id: _Identity
    sender_account_id: _Identity | Literal[""] = ""
    webhook_url: _Nonempty
    secret: _Nonempty | None = None


class _AppBot(_StrictModel):
    receive_id: _Identity
    receive_id_type: Literal["chat_id"] = "chat_id"


class _Account(_StrictModel):
    user_data_dir: _Nonempty
    expected_account_id: _Identity


class _Conversation(_StrictModel):
    target_id: _Identity
    sender_account_id: _Identity
    url: _Nonempty
    conversation_id: _Identity


class _TargetIdentity(_StrictModel):
    sender_type: _SenderType
    target_id: _Identity
    conversation_id: _Identity


class DeploymentValues(TypedDict):
    webhooks: dict[tuple[str, str], WebhookEndpoint]
    app_bot_destinations: dict[str, AppBotDestination]
    real_accounts: dict[str, AccountProfile]
    conversations: dict[tuple[str, str], ConversationTarget]
    feishu_home_url: str | None
    source_conversations: dict[str, str]
    target_conversations: dict[tuple[SenderType, str], str]


class _Document(_StrictModel):
    webhooks: list[_Webhook] = Field(default_factory=list)
    app_bot_destinations: dict[_Identity, _AppBot] = Field(default_factory=dict)
    real_accounts: dict[_Identity, _Account] = Field(default_factory=dict)
    conversations: list[_Conversation] = Field(default_factory=list)
    feishu_home_url: _Nonempty | None = None
    source_conversations: dict[_Identity, _Identity] = Field(default_factory=dict)
    target_conversations: list[_TargetIdentity] = Field(default_factory=list)

    def to_values(self, base: Path) -> DeploymentValues:
        webhooks: dict[tuple[str, str], WebhookEndpoint] = {}
        for row in self.webhooks:
            route = row.target_id, row.sender_account_id
            if route in webhooks:
                raise ConfigError("Duplicate webhooks binding")
            try:
                webhooks[route] = WebhookEndpoint(
                    webhook_url=row.webhook_url, secret=row.secret
                )
            except (ValueError, SendRejected):
                raise ConfigError("Invalid webhooks endpoint") from None

        try:
            app_bots = {
                name: AppBotDestination(
                    receive_id=row.receive_id, receive_id_type=row.receive_id_type
                )
                for name, row in self.app_bot_destinations.items()
            }
        except ValueError:
            raise ConfigError("Invalid app_bot_destinations binding") from None

        accounts = {}
        for name, account in self.real_accounts.items():
            path = Path(account.user_data_dir)
            if path == Path(".") or not native_id(account.expected_account_id):
                raise ConfigError("Invalid real_accounts profile or account identity")
            try:
                accounts[name] = AccountProfile(
                    user_data_dir=base / path,
                    expected_account_id=account.expected_account_id,
                )
            except (ValueError, OSError, RuntimeError):
                raise ConfigError("Invalid real_accounts profile path") from None

        targets: dict[tuple[SenderType, str], str] = {}
        for target in self.target_conversations:
            target_key = SenderType(target.sender_type), target.target_id
            if target_key in targets:
                raise ConfigError("Duplicate target_conversations binding")
            targets[target_key] = target.conversation_id

        conversations: dict[tuple[str, str], ConversationTarget] = {}
        chat_urls: dict[str, str] = {}
        real_identities = {
            alias: chat
            for (kind, alias), chat in targets.items()
            if kind == SenderType.FEISHU_REAL_ACCOUNT
        }
        for conversation in self.conversations:
            route = conversation.target_id, conversation.sender_account_id
            if route in conversations:
                raise ConfigError("Duplicate conversations binding")
            if conversation.sender_account_id not in accounts or not native_id(
                conversation.conversation_id
            ):
                raise ConfigError(
                    "Invalid conversations account or conversation identity"
                )
            try:
                url = messenger_url(conversation.url)
                conversations[route] = ConversationTarget(
                    url=conversation.url, conversation_id=conversation.conversation_id
                )
            except ValueError:
                raise ConfigError("Invalid conversations URL") from None
            if (
                chat_urls.setdefault(conversation.conversation_id, url) != url
                or real_identities.setdefault(
                    conversation.target_id, conversation.conversation_id
                )
                != conversation.conversation_id
            ):
                raise ConfigError("Conflicting conversations binding")

        if self.feishu_home_url is not None:
            try:
                messenger_url(self.feishu_home_url)
            except ValueError:
                raise ConfigError("Invalid feishu_home_url") from None
        return DeploymentValues(
            webhooks=webhooks,
            app_bot_destinations=app_bots,
            real_accounts=accounts,
            conversations=conversations,
            feishu_home_url=self.feishu_home_url,
            source_conversations=self.source_conversations,
            target_conversations=targets,
        )


def _parse(text: str, base: Path) -> DeploymentValues:
    yaml = import_module("yaml")
    loader: Any = type("DeploymentSafeLoader", (yaml.SafeLoader,), {})

    def unique_keys(instance: Any, node: Any) -> dict[str, object]:
        keys: set[str] = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str":
                raise ConfigError("Deployment YAML mapping keys must be strings")
            if key.value in keys:
                raise ConfigError("Duplicate deployment YAML mapping key")
            keys.add(key.value)
        result: dict[str, object] = instance.construct_mapping(node)
        return result

    loader.add_constructor("tag:yaml.org,2002:map", unique_keys)
    try:
        if any(
            isinstance(token, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken))
            for token in yaml.scan(text)
        ):
            raise ConfigError(
                "Deployment YAML forbids anchors, aliases and explicit tags"
            )
        raw = yaml.load(text, Loader=loader)
    except (yaml.YAMLError, RecursionError):
        raise ConfigError("Invalid deployment YAML syntax") from None
    try:
        document = _Document.model_validate(raw)
    except (ValidationError, RecursionError):
        raise ConfigError("Invalid deployment YAML schema") from None
    return document.to_values(base)


def load_deployment_yaml(path: Path) -> DeploymentValues:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("Cannot read deployment YAML as UTF-8") from None
    return _parse(text, path.absolute().parent)


def deployment_yaml(deployment: "Deployment") -> str:
    """Serialize built-in bindings without dropping enabled Python extensions."""
    enabled = [
        name
        for name in PYTHON_EXTENSIONS
        if (
            getattr(deployment, name) is not None
            if name in {"history", "web_ui"}
            else bool(getattr(deployment, name))
        )
    ]
    if enabled:
        raise ConfigError("Enabled Python deployment extensions: " + ", ".join(enabled))

    document = {
        "webhooks": [
            {
                "target_id": alias,
                "sender_account_id": account,
                "webhook_url": endpoint.webhook_url,
                "secret": endpoint.secret,
            }
            for (alias, account), endpoint in deployment.webhooks.items()
        ],
        "app_bot_destinations": {
            alias: {
                "receive_id": row.receive_id,
                "receive_id_type": row.receive_id_type,
            }
            for alias, row in deployment.app_bot_destinations.items()
        },
        "real_accounts": {
            alias: {
                "user_data_dir": str(row.user_data_dir),
                "expected_account_id": row.expected_account_id,
            }
            for alias, row in deployment.real_accounts.items()
        },
        "conversations": [
            {
                "target_id": alias,
                "sender_account_id": account,
                "url": row.url,
                "conversation_id": row.conversation_id,
            }
            for (alias, account), row in deployment.conversations.items()
        ],
        "feishu_home_url": deployment.feishu_home_url,
        "source_conversations": deployment.source_conversations,
        "target_conversations": [
            {"sender_type": kind.value, "target_id": alias, "conversation_id": chat}
            for (kind, alias), chat in deployment.target_conversations.items()
        ],
    }
    yaml = import_module("yaml")
    try:
        text: str = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    except yaml.YAMLError:
        raise ConfigError("Cannot serialize deployment bindings") from None
    return text


def _atomic_replace(path: Path, content: bytes) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _lock_file(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def save_deployment_yaml(path: Path, text: str, *, overwrite: bool = True) -> None:
    """Validate and safely replace a private deployment file and its backup."""
    if path.suffix.lower() not in YAML_SUFFIXES:
        raise ConfigError("Deployment output must use .yaml or .yml")
    _parse(text, path.absolute().parent)
    backup = path.with_name(path.name + ".bak")
    lock = path.with_name(path.name + ".lock")
    try:
        content = text.encode("utf-8")
        if lock.is_symlink():
            raise ConfigError("Deployment lock must be a regular file")
        descriptor = os.open(
            lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            if not S_ISREG(os.fstat(descriptor).st_mode):
                raise ConfigError("Deployment lock must be a regular file")
            _lock_file(descriptor)
            if path.is_symlink() or backup.is_symlink():
                raise ConfigError("Deployment file and backup must be regular files")
            if path.exists():
                if not path.is_file():
                    raise ConfigError("Deployment output must be a regular file")
                if not overwrite:
                    raise ConfigError(
                        "Deployment output already exists. Use --overwrite to replace it."
                    )
                _atomic_replace(backup, path.read_bytes())
            _atomic_replace(path, content)
        finally:
            os.close(descriptor)
    except ConfigError:
        raise
    except (OSError, ValueError):
        raise ConfigError("Cannot safely save deployment YAML") from None
