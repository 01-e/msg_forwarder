"""Private disk configuration, preflight, and transactional Web apply."""

import asyncio
import hmac
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fwd.adapters.config_files import (
    FileChanged,
    LockUnavailable,
    apply_config_files,
    engine_lock,
    file_lock,
    private_bytes,
    replace_config,
)
from fwd.adapters.console_snapshot import _redactor, applied_rules
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.feishu_dom import (
    DEFAULT_MESSENGER,
    GENERIC_ORIGINS,
    feishu_origin,
    landed_messenger,
    native_id,
)
from fwd.application.config_service import ConfigError, ConfigService, ConfigSnapshot
from fwd.cli import console_profiles, feishu_chats
from fwd.cli.console_env import (
    ENV_FIELDS,
    FIXED_FIELDS,
    SECRET_FIELDS,
    admin_alert_config,
    edit_env,
    effective_env,
)
from fwd.cli.console_validation import (
    FieldError,
    check_deployment,
    check_rules,
    localize,
)
from fwd.cli.deployment_config import (
    YAML_SUFFIXES,
    DeploymentValues,
    deployment_document,
    parse_config_yaml,
    parse_deployment,
)
from fwd.domain.masking import mask_text
from fwd.ports.console_config import ConfigReply, ConsoleConfigError

_LIMIT = 1024 * 1024
_URL = re.compile(r"(?:https?|wss?)://", re.I)
_SECTIONS = ("deployment", "rules", "env")
_WEBHOOK_FIELDS = ("webhook_url", "secret")
_COLD_LOCK_MESSAGE = "运行中（只读锁定）。请先在终端执行 sudo systemctl stop fwd。"
_DOCKER_COLD_LOCK_MESSAGE = "运行中（只读锁定）。请先在此客户的 Compose 项目中执行 docker compose stop fwd。"
_PROCESS_SECRET = re.compile(
    r"secret|token|password|passwd|cookie|webhook|(?:^|_)key", re.I
)


@dataclass(frozen=True)
class Candidate:
    rules: ConfigService
    requires_restart: bool
    activate: Callable[[], None] | None = None


@dataclass(frozen=True)
class RestartPlan:
    apply: Callable[[], int]
    close: Callable[[], None]


_Build = Callable[
    [DeploymentValues | None, Mapping[str, str], ConfigSnapshot], Candidate
]


def _conflict(code: str, message: str) -> ConsoleConfigError:
    return ConsoleConfigError(HTTPStatus.CONFLICT, code, message)


def _bad_request() -> ConsoleConfigError:
    return ConsoleConfigError(
        HTTPStatus.BAD_REQUEST, "bad_request", "Unexpected request fields"
    )


def _service_active() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "fwd.service"], capture_output=True, timeout=2, check=False,
        )
    except FileNotFoundError:
        return False
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.stdout.strip() in {b"active", b"reloading", b"activating", b"deactivating", b"refreshing"}


def _text(data: bytes | None) -> str:
    return data.decode("utf-8") if data is not None else ""


def _yaml(data: dict[str, Any]) -> str:
    text: str = import_module("yaml").safe_dump(
        data, allow_unicode=True, sort_keys=False
    )
    return text


def _literal_secrets(env: Mapping[str, str], deployment: dict[str, Any]) -> list[str]:
    values = [
        value
        for key, value in env.items()
        if value and (key in SECRET_FIELDS or _PROCESS_SECRET.search(key))
    ]
    for row in deployment.get("webhooks", []):
        values.extend(
            row[key]
            for key in _WEBHOOK_FIELDS
            if isinstance(row.get(key), str) and row[key]
        )
    for value in tuple(values):
        if _URL.match(value):
            try:
                suffix = urlsplit(value).path.rsplit("/", 1)[-1]
            except ValueError:
                continue
            if suffix:
                values.extend((suffix, unquote(suffix)))
    return values


def _contains_secret(document: object, literals: list[str]) -> bool:
    if isinstance(document, str):
        return mask_text(document) != document or any(
            literal == document or (len(literal) > 4 and literal in document)
            for literal in literals
        )
    if isinstance(document, dict):
        return any(
            _contains_secret(key, literals) or _contains_secret(value, literals)
            for key, value in document.items()
        )
    if isinstance(document, list):
        return any(_contains_secret(value, literals) for value in document)
    return False


def _mask_field(value: object) -> dict[str, object]:
    return {"is_set": bool(value), "mask": "****" if value else None}


def _merge_webhooks(data: dict[str, Any], current: dict[str, Any]) -> None:
    rows = data.get("webhooks")
    if not isinstance(rows, list):
        return
    previous = {
        (row.get("target_id"), row.get("sender_account_id", "")): row
        for row in current.get("webhooks", [])
    }
    for row in rows:
        if not isinstance(row, dict):
            continue
        aliases = row.get("target_id"), row.get("sender_account_id", "")
        if not all(isinstance(alias, str) for alias in aliases):
            continue
        old = previous.get(aliases, {})
        for name in _WEBHOOK_FIELDS:
            if row.get(name) in ("", None):
                row[name] = old.get(name)


def _upsert_cold_webhooks(deployment: dict[str, Any], entries: list[object]) -> list[str]:
    hooks = deployment.setdefault("webhooks", [])
    identities = deployment.setdefault("target_conversations", [])
    default_hooks = {row["target_id"]: row for row in hooks if not row.get("sender_account_id")}
    hook_identities = {
        row["target_id"]: row for row in identities if row["sender_type"] == "FEISHU_WEBHOOK"
    }
    submitted: set[str] = set()
    updated = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"target_id", "webhook_url", "conversation_id"}:
            raise _bad_request()
        alias, url, chat_id = entry.get("target_id"), entry.get("webhook_url"), entry.get("conversation_id")
        if not isinstance(alias, str) or not alias or re.search(r"[\s\x00-\x1f\x7f]", alias):
            raise FieldError("Webhook 目标别名不能为空或包含空白和控制字符")
        if alias in submitted:
            raise FieldError("Webhook 目标别名不能重复提交")
        submitted.add(alias)
        try:
            if not isinstance(url, str) or re.search(r"[\\\s\x00-\x1f\x7f]", url):
                raise ValueError
            address = urlsplit(url)
            if address.scheme != "https" or not address.hostname or address.username is not None or address.fragment:
                raise ValueError
            _ = address.port
        except ValueError:
            raise FieldError("Webhook 地址必须是合法的 HTTPS URL") from None
        hook = default_hooks.get(alias)
        if hook is None:
            hook = {"target_id": alias}
            hooks.append(hook)
        hook["webhook_url"] = url
        updated.append(hook)

        if chat_id in (None, ""):
            continue
        if not isinstance(chat_id, str) or not native_id(chat_id):
            raise FieldError("Webhook 目标会话 ID 必须为 19 位数字")
        identity = hook_identities.get(alias)
        if identity is None:
            identities.append({"sender_type": "FEISHU_WEBHOOK", "target_id": alias, "conversation_id": chat_id})
        elif identity["conversation_id"] != chat_id:
            raise FieldError("目标会话变更时请使用新的 Webhook 目标别名")
    return _literal_secrets({}, {"webhooks": updated})


def _is_protected_endpoint(value: object) -> bool:
    return isinstance(value, str) and bool(
        _URL.search(value) or mask_text(value) != value
    )


def _merge_source_endpoints(data: dict[str, Any], current: dict[str, Any]) -> None:
    previous = {
        row.get("source_id"): row.get("target_endpoint")
        for row in current.get("sources", [])
    }
    sources = data.get("sources")
    if not isinstance(sources, list):
        return
    for row in sources:
        if (
            isinstance(row, dict)
            and isinstance(row.get("source_id"), str)
            and row.get("target_endpoint") == ""
        ):
            old = previous.get(row["source_id"])
            if _is_protected_endpoint(old):
                row["target_endpoint"] = old


class ConsoleConfiguration:
    def __init__(
        self,
        *,
        origin: str,
        root: Path,
        db: Path,
        reference: str | None,
        overrides: Mapping[str, str],
        build: _Build,
        restart: Callable[[RestartPlan], None] | None = None,
        cold: bool = False,
        hot_apply: Callable[[Callable[[], int], Callable[[], None] | None], int] | None = None,
        browser_loop: asyncio.AbstractEventLoop | None = None,
        recover_profile: Callable[[Path], None] | None = None,
    ) -> None:
        self.origin = origin
        self.token = secrets.token_urlsafe(24)
        self._revision_key = secrets.token_bytes(32)
        self._root = root
        self._db = db
        self._reference = reference or None
        self._legacy = bool(
            reference and Path(reference).suffix.lower() not in YAML_SUFFIXES
        )
        self._paths: dict[str, Path | None] = {
            "deployment": root / Path(reference)
            if reference and not self._legacy
            else root / "deployment.yaml" if (cold or hot_apply) and not reference else None,
            "rules": root / "rules.yaml",
            "env": root / ".env",
        }
        self._overrides = dict(overrides)
        self._build = build
        self._restart = restart
        self._cold = cold
        self._hot_apply = hot_apply
        self._browser_loop = browser_loop
        self._recover_profile = recover_profile
        self._chat_stats: dict[str, dict[str, int]] = {}
        self._docker = overrides.get("FWD_CONSOLE_RESTART_MODE") == "docker"
        self._cold_lock_message = _DOCKER_COLD_LOCK_MESSAGE if self._docker else _COLD_LOCK_MESSAGE
        self._busy = False
        self._restart_error = False
        self._profile_logins = console_profiles.ProfileLogins(root, self._cold_lease, browser_loop)
        self._parser = ConfigService(SQLiteRepositoryStore(db), parse_config_yaml)

    def close(self) -> None:
        self._profile_logins.close()

    def cancel_profiles(self) -> None:
        self._profile_logins.cancel()

    def _files(self) -> dict[str, bytes | None]:
        return {
            name: private_bytes(path, limit=_LIMIT) if path is not None else None
            for name, path in self._paths.items()
        }

    def _revision(self, name: str, value: bytes | None) -> str:
        message = name.encode("ascii") + (
            b":missing" if value is None else b":data:" + value
        )
        return hmac.digest(self._revision_key, message, "sha256").hex()

    def _revisions(self, files: Mapping[str, bytes | None]) -> dict[str, str]:
        return {name: self._revision(name, files[name]) for name in _SECTIONS}

    def _deployment_doc(self, files: Mapping[str, bytes | None]) -> dict[str, Any]:
        path = self._paths["deployment"]
        if path is None:
            return {}
        return deployment_document(_text(files["deployment"]) or "{}", path)

    def _rules_doc(self, files: Mapping[str, bytes | None]) -> dict[str, Any]:
        rules = _text(files["rules"])
        raw = parse_config_yaml(rules)
        if raw is None:
            return {"customers": [], "sources": [], "rules": []}
        self._parser.parse(rules)
        assert isinstance(raw, dict)
        return raw

    def _environment(self, files: Mapping[str, bytes | None]) -> dict[str, str]:
        return effective_env(_text(files["env"]), self._overrides)

    def get_config(self) -> dict[str, object]:
        files = self._files()
        revisions = self._revisions(files)
        deployment_issue = None
        try:
            deployment = self._deployment_doc(files)
        except (ConfigError, ValueError):
            deployment, deployment_issue = (
                {},
                "Deployment YAML cannot be edited until it validates",
            )
        try:
            env = self._environment(files)
            file_env = effective_env(_text(files["env"]), {})
            env_issue = None
        except (ConfigError, ValueError):
            env, file_env, env_issue = (
                self._overrides,
                {},
                ".env cannot be edited until it validates",
            )

        literals = _literal_secrets(file_env, deployment) + _literal_secrets(env, {})
        protected_hooks = []
        for row in deployment.get("webhooks", []):
            protected_hooks.append(
                {key: _mask_field(row[key]) for key in _WEBHOOK_FIELDS}
            )
            for key in _WEBHOOK_FIELDS:
                row[key] = ""

        if self._legacy:
            deployment_issue = "Legacy Python deployment is read-only. Use fwd-cli convert-deployment first."
        elif self._paths["deployment"] is None:
            deployment_issue = "Select a YAML file with FWD_DEPLOYMENT before editing deployment bindings."
        elif _contains_secret(deployment, literals):
            deployment_issue = "Deployment contains credentials in a non-secret field"

        rules_issue = None
        protected_endpoints = []
        try:
            rules = self._rules_doc(files)
            for row in rules["sources"]:
                endpoint = row["target_endpoint"]
                hidden = _is_protected_endpoint(endpoint) or _contains_secret(
                    endpoint, literals
                )
                protected_endpoints.append(_mask_field(endpoint if hidden else ""))
                if hidden:
                    row["target_endpoint"] = ""
            if _contains_secret(rules, literals):
                rules_issue = "Rules contain credentials in a non-secret field"
        except (ConfigError, ValueError):
            rules, rules_issue = {}, "Rules YAML cannot be edited until it validates"
        if self._legacy and self._restart is None:
            rules_issue = (
                "Use the CLI to validate rules with a legacy Python deployment."
            )

        fields: dict[str, object] = {}
        for name in ENV_FIELDS:
            value = env.get(name, "")
            secret = name in SECRET_FIELDS
            unsafe = not secret and _contains_secret(value, literals)
            fields[name] = {
                "editable": env_issue is None
                and name not in self._overrides
                and name not in FIXED_FIELDS
                and not unsafe,
                "secret": secret or unsafe,
                **(_mask_field(value) if secret or unsafe else {"value": value}),
            }
        locked = self._cold and self._cold_locked()
        return {
            "token": self.token,
            "mode": "cold" if self._cold else "companion" if self._restart else "standalone",
            "managed": (self._cold or self._hot_apply is not None) and not self._legacy,
            "single_customer": self._single_customer(deployment, rules)
            if deployment_issue is None and rules_issue is None else None,
            **({"cold_locked": locked, "cold_lock_hint": self._cold_lock_message} if self._cold else {}),
            "restart_available": self._restart is not None and not self._legacy,
            "restart_error": "Configuration apply failed after shutdown; the preceding engine was restored."
            if self._restart_error
            else None,
            "deployment": {
                "editable": deployment_issue is None and not locked,
                "revision": revisions["deployment"],
                "data": deployment if deployment_issue is None else None,
                "protected": protected_hooks if deployment_issue is None else [],
                "error": deployment_issue,
            },
            "rules": {
                "editable": rules_issue is None and not locked,
                "revision": revisions["rules"],
                "data": rules if rules_issue is None else None,
                "protected": protected_endpoints if rules_issue is None else [],
                "error": rules_issue,
            },
            "env": {
                "editable": env_issue is None and not locked,
                "revision": revisions["env"],
                "fields": fields,
                "error": env_issue,
            },
        }

    def _verify(self, actual: object, expected: object) -> None:
        if actual != expected:
            raise _conflict(
                "stale_config",
                "Configuration changed. Reload the editor before retrying.",
            )

    def _candidate(self, files: Mapping[str, bytes | None], rules: str) -> Candidate:
        env = self._environment(files)
        if (env.get("FWD_DEPLOYMENT") or None) != self._reference:
            raise _conflict(
                "deployment_changed",
                "Restart the console after changing FWD_DEPLOYMENT.",
            )
        if self._legacy and self._restart is None:
            raise _conflict(
                "legacy_deployment",
                "Use fwd-cli apply with the trusted legacy Python deployment.",
            )
        path = self._paths["deployment"]
        if path is not None and files["deployment"] is None and self._reference is not None:
            raise ConfigError("Selected deployment YAML is missing")
        values = (
            parse_deployment(_text(files["deployment"]), path)
            if path is not None and files["deployment"] is not None
            else None
        )
        previous = applied_rules(self._db)
        candidate = self._build(values, env, previous)
        candidate.rules.validate(rules, previous)
        return candidate

    def _scene_lock(self) -> AbstractContextManager[None]:
        # Issued only after input validation. All cooperating editors share it.
        return file_lock(self._root / ".fwd-console.lock")

    @contextmanager
    def _cold_lease(self) -> Iterator[None]:
        if self._hot_apply is not None:
            yield
            return
        with ExitStack() as custody:
            try:
                custody.enter_context(file_lock(engine_lock(self._db)))
            except LockUnavailable:
                raise _conflict("engine_running", self._cold_lock_message) from None
            if not self._docker and _service_active():
                raise _conflict("engine_running", self._cold_lock_message)
            yield

    def _cold_locked(self) -> bool:
        try:
            if not engine_lock(self._db).exists():
                return not self._docker and _service_active()
            with self._cold_lease():
                return False
        except (ConsoleConfigError, OSError):
            return True

    def _sender_profiles(self, deployment: dict[str, Any]) -> dict[str, Path]:
        path = self._paths["deployment"]
        base = path.parent if path is not None else self._root
        return {
            name: (base / account["user_data_dir"]).resolve()
            for name, account in deployment.get("real_accounts", {}).items()
        }

    def _cold_profiles(self, files: dict[str, bytes | None]) -> ConfigReply:
        deployment = self._deployment_doc(files)
        rules = self._rules_doc(files)
        env = self._environment(files)
        credentials = _literal_secrets(env, deployment)
        sources = {
            (self._root / row["auth_profile_path"]).resolve(): row["source_id"]
            for row in rules["sources"]
            if row["source_type"] == "FEISHU_CHAT" and row.get("auth_profile_path")
        }
        senders = self._sender_profiles(deployment)
        active_customers = {row["customer_id"] for row in rules["customers"] if row.get("status", "ENABLED") == "ENABLED"}
        enabled_sources = {row["source_id"] for row in rules["sources"] if row.get("status", "ENABLED") == "ENABLED"}
        active_rules = [rule for rule in rules["rules"] if rule.get("status", "ENABLED") == "ENABLED"
                        and rule["customer_id"] in active_customers and rule["source_id"] in enabled_sources]
        active_source_ids = {rule["source_id"] for rule in active_rules}
        active_sources = {
            (self._root / row["auth_profile_path"]).resolve() for row in rules["sources"]
            if row["source_id"] in active_source_ids and row.get("status", "ENABLED") == "ENABLED"
            and row["source_type"] == "FEISHU_CHAT" and row.get("auth_profile_path")
        }
        active_senders = {
            senders[target["sender_account_id"]] for rule in active_rules for target in rule["targets"]
            if target["sender_type"] == "FEISHU_REAL_ACCOUNT"
            and target.get("sender_account_id") in senders
        }
        path = self._paths["deployment"]
        owners = console_profiles.profile_owners(self._root, path.parent if path else self._root, deployment, rules)
        profiles = console_profiles.discover_profiles(
            self._root, sources, {path: name for name, path in senders.items()}, owners, active_sources, active_senders,
        )
        return ConfigReply(HTTPStatus.OK, {
            "profiles": [
                {**row, **self._chat_stats.get(str(row["path"]), {})}
                for row in profiles if not _contains_secret(row, credentials)
            ],
            "sender_paths": {name: console_profiles.relative_profile(path, self._root)
                             for name, path in senders.items() if not _contains_secret([name, str(path)], credentials)},
            "home_configured": bool(deployment.get("feishu_home_url") or env.get("FEISHU_WEB_HOME_URL")),
        })

    def _single_customer(self, deployment: dict[str, Any], rules: dict[str, Any]) -> str | None:
        """None means explicit ownership is required. Empty means first successful login."""
        if self._hot_apply is None or self._legacy:
            return None
        customers = {row["customer_id"] for row in rules["customers"]}
        owners = {row["customer_id"] for row in rules["rules"]}
        owners.update(row["customer_id"] for row in deployment.get("feishu_profiles", {}).values())
        candidates = owners or customers
        if not candidates:
            return ""
        if len(candidates) == 1 and candidates <= customers:
            return str(next(iter(candidates)))
        return None

    def _cold_login(self, body: dict[str, object], files: dict[str, bytes | None]) -> ConfigReply:
        deployment, rules = self._deployment_doc(files), self._rules_doc(files)
        if not body or set(body) == {"relogin"}:
            owner = self._single_customer(deployment, rules)
            if owner is None:
                raise _bad_request()
            if body:
                existing = body["relogin"]
                if not isinstance(existing, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", existing):
                    raise _bad_request()
                directory = (self._root.parent / "profiles" / existing).resolve()
                path = self._paths["deployment"]
                if not owner or path is None or console_profiles.profile_owners(
                    self._root, path.parent, deployment, rules
                ).get(directory) != owner:
                    raise _bad_request()
                body = {"name": existing, "customer_id": owner}
            else:
                body = {"name": "feishu_" + secrets.token_hex(12)}
                if owner:
                    body["customer_id"] = owner
                else:
                    body["new_customer"] = "默认客户"
        name, entry = body.get("name"), body.get("home")
        customer, new_customer = body.get("customer_id"), body.get("new_customer")
        if (set(body) - {"name", "home", "customer_id", "new_customer"}
                or not isinstance(name, str) or entry is not None and not isinstance(entry, str)
                or (customer is None) == (new_customer is None)):
            raise _bad_request()
        if self._cold_locked():
            raise _conflict("engine_running", self._cold_lock_message)
        env = self._environment(files)
        deployment_path = self._paths["deployment"]
        if deployment_path is None:
            raise FieldError("扫码前请将部署配置迁移到 YAML")
        if new_customer is not None:
            if not isinstance(new_customer, str) or not new_customer.strip():
                raise FieldError("请填写新客户名称")
            customer = "customer_" + secrets.token_hex(12)
            rules["customers"].append({
                "customer_id": customer, "customer_name": new_customer.strip(), "status": "ENABLED",
            })
            check_rules(rules)
        if not isinstance(customer, str) or not any(row["customer_id"] == customer for row in rules["customers"]):
            raise FieldError("请选择有效的归属客户")
        selected = (self._root.parent / "profiles" / name).resolve()
        owners = console_profiles.profile_owners(self._root, deployment_path.parent, deployment, rules)
        if selected in owners and owners[selected] != customer:
            raise FieldError("此 Profile 已归属其他客户")
        configured = deployment.get("feishu_home_url") or env.get("FEISHU_WEB_HOME_URL")
        env_path = self._paths["env"]
        assert env_path is not None

        def save_profile(directory: Path, actual: str, account: str | None) -> None:
            with self._scene_lock():
                self._verify(self._files(), files)
                assert isinstance(customer, str)
                actual = landed_messenger(actual)
                prior = console_profiles.verified_profile(directory)
                if prior and self._hot_apply is not None:
                    if prior.account is not None and prior.account != account:
                        raise FieldError("已登记 Profile 的实际登录账号与原账号不一致")
                    if feishu_origin(prior.home) not in GENERIC_ORIGINS and prior.home != actual:
                        raise FieldError("重新扫码后的租户入口与已登记入口不一致")
                self._assign_cold_profile(deployment, rules, directory, customer)["home_url"] = actual
                accounts = deployment.setdefault("real_accounts", {})
                sender = next((alias for alias, path in self._sender_profiles(deployment).items()
                               if path == directory.resolve()), None)
                if (sender is not None and (account is not None or self._hot_apply is not None)
                        and accounts[sender]["expected_account_id"] != account):
                    raise FieldError("已登记 Profile 的实际登录账号与原账号不一致")
                if sender is None and account is not None:
                    alias = name if name not in accounts else name + "-" + secrets.token_hex(6)
                    accounts[alias] = {
                        "user_data_dir": console_profiles.relative_profile(directory, deployment_path.parent),
                        "expected_account_id": account,
                    }
                encoded = _yaml(deployment).encode("utf-8")
                parse_deployment(encoded.decode("utf-8"), deployment_path)
                updates = [(deployment_path, files["deployment"], encoded)]
                if not configured and "FEISHU_WEB_HOME_URL" not in self._overrides:
                    env_text = edit_env(_text(files["env"]), {"FEISHU_WEB_HOME_URL": actual}, {})
                    updates.append((env_path, files["env"], env_text.encode("utf-8")))
                if new_customer is not None:
                    updates.append((self._root / "rules.yaml", files["rules"], _yaml(rules).encode("utf-8")))

                def record() -> int:
                    console_profiles.record_login(directory, actual, account)
                    if self._hot_apply is not None:
                        try:
                            return asyncio.run(candidate.rules.apply(rules_text))
                        except Exception:
                            if prior is None:
                                console_profiles.forget_login(directory)
                            else:
                                console_profiles.record_login(directory, prior.home, prior.account)
                            raise
                    return 0

                if self._hot_apply is None:
                    apply_config_files(updates, record)
                else:
                    rules_text = _yaml(rules)
                    proposed = dict(files)
                    for key, path in self._paths.items():
                        for changed, _, content in updates:
                            if changed == path:
                                proposed[key] = content
                    candidate = self._candidate(proposed, rules_text)
                    def commit() -> int:
                        return apply_config_files(updates, record)

                    if candidate.requires_restart:
                        self._hot_apply(commit, candidate.activate)
                    else:
                        commit()
            if self._recover_profile is not None and account is not None:
                self._recover_profile(directory)

        known = console_profiles.verified_profile(selected)
        job = self._profile_logins.start(name, entry or (known.home if known else DEFAULT_MESSENGER), save_profile)
        return ConfigReply(HTTPStatus.ACCEPTED, {"job": job, "customer_id": customer})

    def _assign_cold_profile(
        self, deployment: dict[str, Any], rules: dict[str, Any], directory: Path, customer: str,
    ) -> dict[str, Any]:
        path = self._paths["deployment"]
        assert path is not None
        directory = directory.resolve()
        known = console_profiles.profile_owners(self._root, path.parent, deployment, rules).get(directory)
        if known is not None and known != customer:
            raise FieldError("此 Profile 已归属其他客户")
        profiles: dict[str, dict[str, Any]] = deployment.setdefault("feishu_profiles", {})
        for profile in profiles.values():
            if (path.parent / profile["user_data_dir"]).resolve() == directory:
                return profile
        name = directory.name
        key = name if name not in profiles else name + "-" + secrets.token_hex(6)
        profiles[key] = {
            "user_data_dir": console_profiles.relative_profile(directory, path.parent),
            "customer_id": customer,
        }
        return profiles[key]

    def _cold_claim(self, body: dict[str, object], files: dict[str, bytes | None]) -> ConfigReply:
        profile, customer = body.get("profile"), body.get("customer_id")
        if set(body) != {"profile", "customer_id"} or not isinstance(profile, str) or not isinstance(customer, str):
            raise _bad_request()
        path = self._paths["deployment"]
        if path is None:
            raise FieldError("认领前请将部署配置迁移到 YAML")
        directory = (self._root / profile).resolve()
        with self._scene_lock(), self._cold_lease():
            self._verify(self._files(), files)
            discovered = self._cold_profiles(files).data["profiles"]
            if not isinstance(discovered, list) or not any(row["path"] == profile for row in discovered):
                raise FieldError("请选择已发现的 Profile")
            deployment, rules = self._deployment_doc(files), self._rules_doc(files)
            if not any(row["customer_id"] == customer for row in rules["customers"]):
                raise FieldError("请选择有效的归属客户")
            self._assign_cold_profile(deployment, rules, directory, customer)
            replace_config(path, _yaml(deployment).encode("utf-8"), expected=(files["deployment"],))
        return ConfigReply(HTTPStatus.OK, {"saved": True, "customer_id": customer})

    def _merge_cold_conversations(self, deployment: dict[str, Any], bindings: list[object]) -> None:
        accounts = deployment.setdefault("real_accounts", {})
        conversations = deployment.setdefault("conversations", [])
        deployment_path = self._paths["deployment"]
        assert deployment_path is not None
        for entry in bindings:
            if not isinstance(entry, dict):
                raise _bad_request()
            binding = {**entry}
            profile = binding.pop("profile", None)
            if profile is not None:
                alias = binding.get("sender_account_id")
                if not isinstance(profile, str) or not profile.strip() or not isinstance(alias, str):
                    raise _bad_request()
                directory = (self._root / profile).resolve()
                existing = accounts.get(alias)
                if existing is not None:
                    if (deployment_path.parent / existing["user_data_dir"]).resolve() != directory:
                        raise FieldError("真人发送账号别名已绑定其他 Profile")
                else:
                    verified = console_profiles.verified_profile(directory)
                    if not verified or not verified.account:
                        raise FieldError("请先扫码登录并验证真人发送账号身份")
                    if directory in self._sender_profiles(deployment).values():
                        raise FieldError("此 Profile 已登记，请选择已有发送账号")
                    accounts[alias] = {
                        "user_data_dir": console_profiles.relative_profile(directory, deployment_path.parent),
                        "expected_account_id": verified.account,
                    }
            conversations.append(binding)

    @staticmethod
    def _reconcile_conversations(
        deployment: dict[str, Any], rules: dict[str, Any], old_rows: list[dict[str, Any]],
    ) -> None:
        rows = deployment.get("conversations", [])
        by_route = {(row["target_id"], row["sender_account_id"]): row for row in rows}
        identities = {
            (row["sender_type"], row["target_id"]): row["conversation_id"]
            for row in deployment.get("target_conversations", [])
        }
        real = "FEISHU_REAL_ACCOUNT"
        for row in rows:
            key, chat = (real, row["target_id"]), row["conversation_id"]
            if identities.setdefault(key, chat) != chat:
                raise FieldError("目标别名已绑定其他会话，请使用新别名")
        by_chat = {(row["sender_account_id"], row["conversation_id"]): row for row in rows}
        retained: dict[str, dict[str, Any]] = {}
        uses: dict[str, list[tuple[str, str]]] = {}
        for rule in rules["rules"]:
            for target in rule["targets"]:
                if target["sender_type"] != real:
                    continue
                alias, account = target["target_id"], target.get("sender_account_id", "")
                entry = by_route.get((alias, account)) or by_chat.get((account, identities.get((real, alias))))
                if entry is None:
                    continue  # Binding validation reports the missing target with its route.
                chat = entry["conversation_id"]
                retained.setdefault(chat, entry)
                uses.setdefault(chat, []).append((rule["rule_id"], account))
        for references in uses.values():
            if len({account for _, account in references}) > 1:
                labels = "、".join(dict.fromkeys(label for label, _ in references))
                raise FieldError("同一目标会话使用了不同发送账号，涉及线路 " + labels)

        active = {(row["sender_account_id"], chat) for chat, row in retained.items()}
        retired = {
            (row["sender_account_id"], row["conversation_id"]): row
            for row in deployment.get("retired_conversations", [])
        }
        for row in old_rows:
            key = row["sender_account_id"], row["conversation_id"]
            if key not in active:
                retired.setdefault(key, row)
        deployment["conversations"] = list(retained.values())
        deployment["retired_conversations"] = list(retired.values())
        deployment["target_conversations"] = [
            {"sender_type": kind, "target_id": alias, "conversation_id": chat}
            for (kind, alias), chat in identities.items()
        ]

    def _validate_cold_ownership(
        self, old: dict[str, Any], rules: dict[str, Any],
        deployment: dict[str, Any], owners: Mapping[Path, str],
    ) -> None:
        previous = {row["rule_id"]: row for row in old["rules"]}
        previous_sources = {row["source_id"]: row for row in old["sources"]}
        sources = {row["source_id"]: row for row in rules["sources"]}
        senders = self._sender_profiles(deployment)
        customer_ids = {row["customer_id"] for row in rules["customers"]}
        if any(row["customer_id"] not in customer_ids for row in deployment.get("feishu_profiles", {}).values()):
            raise FieldError("请先处理客户名下的飞书账号，再删除客户")
        for rule in rules["rules"]:
            source = sources.get(rule["source_id"])
            if rule == previous.get(rule["rule_id"]) and source == previous_sources.get(rule["source_id"]):
                continue
            directories: list[Path | None] = []
            if source and source["source_type"] == "FEISHU_CHAT":
                profile = source.get("auth_profile_path")
                directories.append((self._root / profile).resolve() if profile else None)
            directories.extend(
                senders.get(target.get("sender_account_id", "")) for target in rule["targets"]
                if target["sender_type"] == "FEISHU_REAL_ACCOUNT"
            )
            for directory in directories:
                if (directory is None or owners.get(directory) != rule["customer_id"]
                        or console_profiles.verified_profile(directory) is None):
                    raise FieldError("线路 " + rule["rule_id"] + " 须选择归属该客户且已验证登录的飞书账号")
            for target in rule["targets"]:
                if target["sender_type"] != "FEISHU_REAL_ACCOUNT":
                    continue
                alias = target.get("sender_account_id", "")
                verified = console_profiles.verified_profile(senders[alias])
                if not verified or verified.account != deployment["real_accounts"][alias]["expected_account_id"]:
                    raise FieldError("线路 " + rule["rule_id"] + " 的真人发送账号身份未验证或已变化")

    def _configured_chats(self, profile: Path, files: Mapping[str, bytes | None]) -> list[dict[str, str]]:
        deployment = self._deployment_doc(files)
        rules = self._rules_doc(files)
        accounts = self._sender_profiles(deployment)
        env = self._environment(files)
        redact = _redactor(env, _literal_secrets(env, deployment))
        labels = {
            row["target_endpoint"]: row["source_id"] for row in rules["sources"]
            if row["source_type"] == "FEISHU_CHAT" and native_id(row["target_endpoint"])
            and (self._root / row.get("auth_profile_path", "")).resolve() == profile
        }
        for row in deployment.get("conversations", []):
            account = accounts.get(row["sender_account_id"])
            if account == profile:
                labels.setdefault(row["conversation_id"], row["target_id"])
        return [
            {"chat_id": chat_id, "name": redact(label), "chat_type": "unknown"}
            for chat_id, label in labels.items()
        ]

    def _cold_chats(self, body: dict[str, object], files: dict[str, bytes | None]) -> ConfigReply:
        profile_input, owner = body.get("profile"), body.get("customer_id")
        if (set(body) - {"profile", "customer_id"} or not isinstance(profile_input, str) or not profile_input.strip()
                or (owner is not None and not isinstance(owner, str))):
            raise _bad_request()
        profile = (self._root / profile_input).resolve()
        deployment = self._deployment_doc(files)
        if self._hot_apply is not None and owner is None:
            raise FieldError("请选择归属客户")
        if owner is not None:
            path = self._paths["deployment"]
            owners = console_profiles.profile_owners(
                self._root, path.parent if path else self._root, deployment, self._rules_doc(files),
            )
            if owners.get(profile) != owner or console_profiles.verified_profile(profile) is None:
                raise FieldError("请选择归属该客户且已验证登录的飞书账号")
        env = self._environment(files)
        redact = _redactor(env, _literal_secrets(env, deployment))
        accounts = [
            name for name, path in self._sender_profiles(deployment).items()
            if path == profile and redact(name) == name
        ]
        try:
            with self._cold_lease():
                verified = console_profiles.verified_profile(profile)
                base = self._paths["deployment"]
                pinned = next((row.get("home_url") for row in deployment.get("feishu_profiles", {}).values()
                               if base and (base.parent / row["user_data_dir"]).resolve() == profile), None)
                home = console_profiles.profile_home(
                    pinned, verified, deployment.get("feishu_home_url") or env.get("FEISHU_WEB_HOME_URL"),
                )

                def verify_login(actual: str, account: str | None) -> None:
                    actual = landed_messenger(actual)
                    if home and feishu_origin(home) not in GENERIC_ORIGINS and home != actual:
                        raise FieldError("当前飞书租户与该 Profile 的已登记入口不一致")
                    if verified is not None:
                        if verified.home == actual and account is None:
                            # A readable sidebar need not have a mounted message editor.
                            account = verified.account
                        if account and verified.account and verified.account != account:
                            raise FieldError("当前飞书登录账号与该 Profile 的已登记账号不一致")
                    if account and any(
                        deployment["real_accounts"][alias]["expected_account_id"] != account
                        for alias, directory in self._sender_profiles(deployment).items() if directory == profile
                    ):
                        raise FieldError("当前飞书登录账号与已绑定的真人发送账号不一致")
                    if verified != (actual, account):
                        console_profiles.record_login(profile, actual, account)

                try:
                    if self._browser_loop is None:
                        chats = asyncio.run(feishu_chats.read_visible(
                            profile, home, verified=verify_login,
                        ))
                    else:
                        chats = asyncio.run_coroutine_threadsafe(
                            feishu_chats.read_visible(profile, home, verified=verify_login, managed=True),
                            self._browser_loop,
                        ).result()
                except feishu_chats.ProfileLoginRequired:
                    if self._browser_loop is None:
                        console_profiles.forget_login(profile)
                    raise FieldError("飞书账号需要登录，请使用配置台的扫码登录") from None
        except ConsoleConfigError as exc:
            if exc.code != "engine_running":
                raise
            return ConfigReply(HTTPStatus.OK, {
                "scope": "configured", "accounts": accounts, "chats": self._configured_chats(profile, files),
            })
        stats = {"refreshed_at_ms": time.time_ns() // 1_000_000, "chat_count": len(chats)}
        self._chat_stats[console_profiles.relative_profile(profile, self._root)] = stats
        return ConfigReply(HTTPStatus.OK, {
            "scope": "visible", "accounts": accounts,
            **stats,
            "sender_verified": bool((verified := console_profiles.verified_profile(profile)) and verified.account),
            "chats": [{**chat, "name": redact(chat["name"])} for chat in chats],
        })

    def _cold_save(self, body: dict[str, object], files: dict[str, bytes | None]) -> ConfigReply:
        rules, bindings, hooks = body.get("data"), body.get("bindings", []), body.get("webhooks", [])
        if (set(body) - {"revisions", "data", "bindings", "webhooks"} or not isinstance(rules, dict)
                or not isinstance(bindings, list) or not isinstance(hooks, list)):
            raise _bad_request()
        self._verify(body.get("revisions"), self._revisions(files))
        with self._scene_lock(), self._cold_lease():
            self._verify(self._files(), files)
            updates = []
            proposed = dict(files)
            old = self._rules_doc(files)
            _merge_source_endpoints(rules, old)
            check_rules(rules)
            deployment_path = self._paths["deployment"]
            if (bindings or hooks) and deployment_path is None:
                raise FieldError("新增投递绑定前，请先配置 deployment.yaml")
            deployment = self._deployment_doc(files)
            owners = console_profiles.profile_owners(
                self._root, deployment_path.parent if deployment_path else self._root, deployment, old,
            )
            if deployment_path is not None:
                previous_deployment = _yaml(deployment)
                old_conversations = list(deployment.get("conversations", []))
                if bindings:
                    self._merge_cold_conversations(deployment, bindings)
                if hooks:
                    credentials = _upsert_cold_webhooks(deployment, hooks)
                    public_deployment = {**deployment, "webhooks": [
                        {key: value for key, value in row.items() if key not in _WEBHOOK_FIELDS}
                        for row in deployment["webhooks"]
                    ]}
                    if _contains_secret(rules, credentials) or _contains_secret(public_deployment, credentials):
                        raise FieldError("请仅在 Webhook 地址字段填写投递凭据")
                if deployment.get("conversations"):
                    self._reconcile_conversations(deployment, rules, old_conversations)
                future_owners = console_profiles.profile_owners(self._root, deployment_path.parent, deployment, rules)
                live_customers = {row["customer_id"] for row in rules["customers"]}
                for directory, customer in owners.items():
                    if customer in live_customers and future_owners.get(directory) != customer:
                        self._assign_cold_profile(deployment, old, directory, customer)
                encoded = _yaml(deployment)
                if encoded != previous_deployment:
                    check_deployment(deployment)
                    deployment_bytes = encoded.encode("utf-8")
                    proposed["deployment"] = deployment_bytes
                    updates.append((deployment_path, files["deployment"], deployment_bytes))
            text = _yaml(rules)
            path = self._paths["rules"]
            assert path is not None
            updates.append((path, files["rules"], text.encode("utf-8")))
            if len({path.resolve() for path, _, _ in updates}) != len(updates):
                raise FieldError("rules.yaml 与 deployment.yaml 必须使用不同文件")
            if any(len(content) > _LIMIT for _, _, content in updates):
                raise FieldError("配置超过 1 MiB")
            candidate = self._candidate(proposed, text)
            self._validate_cold_ownership(old, rules, deployment, owners)
            def commit() -> int:
                return apply_config_files(updates, lambda: asyncio.run(candidate.rules.apply(text)))

            version = self._hot_apply(commit, candidate.activate) if self._hot_apply and candidate.requires_restart else commit()
        return ConfigReply(HTTPStatus.OK, {"saved": True, "applied": True, "version": version})

    def _save(
        self, name: str, body: dict[str, object], files: dict[str, bytes | None]
    ) -> ConfigReply:
        if set(body) != {"revision", "data"} or not isinstance(body["data"], dict):
            raise _bad_request()
        path = self._paths[name]
        if path is None:
            raise _conflict(
                "legacy_deployment",
                "Select a YAML deployment or migrate the legacy Python configuration.",
            )
        self._verify(body["revision"], self._revision(name, files[name]))
        data = body["data"]
        if name == "deployment":
            _merge_webhooks(data, self._deployment_doc(files))
            check_deployment(data)
            text = _yaml(data)
            parse_deployment(text, path)
        elif name == "rules":
            _merge_source_endpoints(data, self._rules_doc(files))
            check_rules(data)
            text = _yaml(data)
            self._candidate(files, text)
        else:
            text = edit_env(_text(files["env"]), data, self._overrides)
            admin_alert_config(effective_env(text, self._overrides))
        content = text.encode("utf-8")
        if len(content) > _LIMIT:
            raise ConsoleConfigError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                "Configuration exceeds 1 MiB",
            )
        with self._scene_lock():
            self._verify(self._files(), files)
            replace_config(path, content, expected=(files[name],))
        return ConfigReply(
            HTTPStatus.OK, {"saved": True, "revision": self._revision(name, content)}
        )

    def _apply(
        self, body: dict[str, object], files: dict[str, bytes | None], *, restart: bool
    ) -> ConfigReply:
        if set(body) != {"revisions"} or not isinstance(body["revisions"], dict):
            raise _bad_request()
        self._verify(body["revisions"], self._revisions(files))
        if restart and (self._restart is None or self._legacy):
            raise _conflict(
                "restart_unavailable",
                "Restart requires a companion console with a data-only deployment.",
            )
        if files["rules"] is None:
            raise ConfigError("rules.yaml is missing")
        rules = _text(files["rules"])
        candidate = self._candidate(files, rules)
        if not restart and self._restart and candidate.requires_restart:
            raise _conflict(
                "restart_required",
                "Deployment or environment changed. Use graceful restart to apply it safely.",
            )

        with ExitStack() as custody:
            custody.enter_context(self._scene_lock())
            if self._restart is None:
                custody.enter_context(file_lock(engine_lock(self._db)))
            self._verify(self._files(), files)

            def apply() -> int:
                self._verify(self._files(), files)
                return asyncio.run(candidate.rules.apply(rules))

            if not restart:
                return ConfigReply(HTTPStatus.OK, {"applied": True, "version": apply()})

            guard = custody.pop_all()
            self._busy = True
            self._restart_error = False
            hook = self._restart
            assert hook is not None

            def release() -> None:
                guard.close()
                self._busy = False

            def after_send(sent: bool) -> None:
                if not sent:
                    release()
                    return
                try:
                    hook(RestartPlan(apply, release))
                except Exception:
                    self._restart_error = True
                    release()

            return ConfigReply(HTTPStatus.ACCEPTED, {"accepted": True}, after_send)

    def restart_failed(self) -> None:
        self._restart_error = True

    def post(self, path: str, body: dict[str, object]) -> ConfigReply:
        if self._busy:
            raise _conflict("restart_pending", "A restart is already in progress.")
        try:
            managed = self._cold or (self._hot_apply is not None and not self._legacy)
            # Polling in-memory jobs must not hold Windows read handles while
            # the login worker atomically replaces the deployment and rules.
            if managed and path in {"/api/config/profile-login/status", "/api/config/profile-login/cancel"}:
                if set(body) != {"job"} or not isinstance(body["job"], str):
                    raise _bad_request()
                return ConfigReply(HTTPStatus.OK, self._profile_logins.status(
                    body["job"], cancel=path.endswith("/cancel"),
                ))
            files = self._files()
            if managed:
                if path == "/api/config/save-apply":
                    return self._cold_save(body, files)
                if path == "/api/config/chats":
                    return self._cold_chats(body, files)
                if path == "/api/config/profiles" and not body:
                    return self._cold_profiles(files)
                if path == "/api/config/profile-login":
                    return self._cold_login(body, files)
                if path == "/api/config/profile-claim":
                    return self._cold_claim(body, files)
                if self._cold:
                    if path in {"/api/config/deployment", "/api/config/env"}:
                        with self._cold_lease():
                            return self._save(path.rsplit("/", 1)[-1], body, files)
                    raise _bad_request()
            if path in ("/api/config/save-apply", "/api/config/chats") or path.startswith("/api/config/profile"):
                raise _bad_request()
            if path == "/api/control/restart":
                return self._apply(body, files, restart=True)
            name = path.rsplit("/", 1)[-1]
            if name == "apply":
                return self._apply(body, files, restart=False)
            return self._save(name, body, files)
        except (FileChanged, LockUnavailable):
            raise _conflict(
                "configuration_in_use", "The configuration or the database is in use."
            ) from None
        except ConfigError as error:
            env = self._overrides
            credentials: list[str] = []
            try:
                env = self._environment(files)
                credentials = _literal_secrets(env, self._deployment_doc(files))
            except (ConfigError, ValueError):
                pass
            text = str(error) if isinstance(error, FieldError) else localize(str(error))
            message = _redactor(env, credentials)(text)
            raise ConsoleConfigError(
                HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_config", message
            ) from None
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            raise ConsoleConfigError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "unavailable",
                "Configuration or SQLite is temporarily unavailable.",
            ) from None
