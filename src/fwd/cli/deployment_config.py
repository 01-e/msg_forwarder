"""Load and atomically save data-only deployment bindings."""

import os as os
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from fwd.adapters.config_files import _lock_file as _lock_file
from fwd.adapters.config_files import replace_config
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


class _Profile(_StrictModel):
    user_data_dir: _Nonempty
    customer_id: _Identity
    home_url: _Nonempty | None = None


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
    feishu_profiles: dict[Path, str]
    feishu_profile_homes: dict[Path, str]
    conversations: dict[tuple[str, str], ConversationTarget]
    retired_conversations: dict[tuple[str, str], ConversationTarget]
    feishu_home_url: str | None
    source_conversations: dict[str, str]
    target_conversations: dict[tuple[SenderType, str], str]


class _Document(_StrictModel):
    webhooks: list[_Webhook] = Field(default_factory=list)
    app_bot_destinations: dict[_Identity, _AppBot] = Field(default_factory=dict)
    real_accounts: dict[_Identity, _Account] = Field(default_factory=dict)
    feishu_profiles: dict[_Identity, _Profile] = Field(default_factory=dict)
    conversations: list[_Conversation] = Field(default_factory=list)
    retired_conversations: list[_Conversation] = Field(default_factory=list)
    feishu_home_url: _Nonempty | None = None
    source_conversations: dict[_Identity, _Identity] = Field(default_factory=dict)
    target_conversations: list[_TargetIdentity] = Field(default_factory=list)

    @field_validator("feishu_home_url", mode="before")
    @classmethod
    def empty_home_is_unset(cls, value: object) -> object:
        return None if value == "" else value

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

        profiles: dict[Path, str] = {}
        profile_homes: dict[Path, str] = {}
        for profile in self.feishu_profiles.values():
            directory = (base / profile.user_data_dir).resolve()
            if Path(profile.user_data_dir) == Path(".") or directory in profiles:
                raise ConfigError("Invalid or duplicate Feishu profile directory")
            profiles[directory] = profile.customer_id
            if profile.home_url is not None:
                try:
                    profile_homes[directory] = messenger_url(profile.home_url)
                except ValueError:
                    raise ConfigError("Invalid Feishu profile home_url") from None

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

        retired: dict[tuple[str, str], ConversationTarget] = {}
        for archived in self.retired_conversations:
            key = archived.sender_account_id, archived.conversation_id
            if key in retired or archived.sender_account_id not in accounts or not native_id(archived.conversation_id):
                raise ConfigError("Invalid retired Feishu conversation binding")
            try:
                retired[key] = ConversationTarget(
                    url=messenger_url(archived.url), conversation_id=archived.conversation_id
                )
            except ValueError:
                raise ConfigError("Invalid retired Feishu conversation URL") from None

        by_chat: dict[str, list[tuple[str, ConversationTarget]]] = {}
        for (_, sender), dest in conversations.items():
            by_chat.setdefault(dest.conversation_id, []).append((sender, dest))
        for (kind, alias), chat in targets.items():
            matches = by_chat.get(chat, [])
            if kind == SenderType.FEISHU_REAL_ACCOUNT and len(matches) == 1:
                sender, dest = matches[0]
                conversations.setdefault((alias, sender), dest)

        if self.feishu_home_url is not None:
            try:
                messenger_url(self.feishu_home_url)
            except ValueError:
                raise ConfigError("Invalid feishu_home_url") from None
        return DeploymentValues(
            webhooks=webhooks,
            app_bot_destinations=app_bots,
            real_accounts=accounts,
            feishu_profiles=profiles,
            feishu_profile_homes=profile_homes,
            conversations=conversations,
            retired_conversations=retired,
            feishu_home_url=self.feishu_home_url,
            source_conversations=self.source_conversations,
            target_conversations=targets,
        )


def parse_config_yaml(text: str) -> object:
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
    return raw


def _document(raw: object) -> _Document:
    try:
        document = _Document.model_validate(raw)
    except (ValidationError, RecursionError):
        raise ConfigError("Invalid deployment YAML schema") from None
    return document


def parse_deployment(text: str, path: Path) -> DeploymentValues:
    return _document(parse_config_yaml(text)).to_values(path.absolute().parent)


def deployment_document(text: str, path: Path) -> dict[str, Any]:
    document = _document(parse_config_yaml(text))
    document.to_values(path.absolute().parent)
    return document.model_dump(mode="json")


def load_deployment_yaml(path: Path) -> DeploymentValues:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("Cannot read deployment YAML as UTF-8") from None
    return parse_deployment(text, path)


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
        "feishu_profiles": {
            str(index): {
                "user_data_dir": str(path), "customer_id": customer,
                **({"home_url": deployment.feishu_profile_homes[path]} if path in deployment.feishu_profile_homes else {}),
            }
            for index, (path, customer) in enumerate(deployment.feishu_profiles.items(), 1)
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
        "retired_conversations": [
            {
                "target_id": chat,
                "sender_account_id": account,
                "url": row.url,
                "conversation_id": chat,
            }
            for (account, chat), row in deployment.retired_conversations.items()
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



def save_deployment_yaml(path: Path, text: str, *, overwrite: bool = True) -> None:
    if path.suffix.lower() not in YAML_SUFFIXES:
        raise ConfigError("Deployment output must use .yaml or .yml")
    parse_deployment(text, path)
    try:
        replace_config(path, text.encode("utf-8"), overwrite=overwrite)
    except FileExistsError:
        raise ConfigError("Deployment output already exists. Use --overwrite to replace it.") from None
    except (OSError, ValueError):
        raise ConfigError("Cannot safely save deployment YAML") from None
