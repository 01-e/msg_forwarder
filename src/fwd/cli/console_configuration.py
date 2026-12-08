"""Private disk configuration, preflight, and transactional Web apply."""

import asyncio
import hmac
import re
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from http import HTTPStatus
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fwd.adapters.config_files import (
    FileChanged,
    LockUnavailable,
    engine_lock,
    file_lock,
    private_bytes,
    replace_config,
)
from fwd.adapters.console_snapshot import _redactor, applied_rules
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.application.config_service import ConfigError, ConfigService, ConfigSnapshot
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
_PROCESS_SECRET = re.compile(
    r"secret|token|password|passwd|cookie|webhook|(?:^|_)key", re.I
)


@dataclass(frozen=True)
class Candidate:
    rules: ConfigService
    requires_restart: bool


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
            else None,
            "rules": root / "rules.yaml",
            "env": root / ".env",
        }
        self._overrides = dict(overrides)
        self._build = build
        self._restart = restart
        self._busy = False
        self._restart_error = False
        self._parser = ConfigService(SQLiteRepositoryStore(db), parse_config_yaml)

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
        if files["rules"] is None:
            return {"customers": [], "sources": [], "rules": []}
        rules = _text(files["rules"])
        self._parser.parse(rules)
        raw = parse_config_yaml(rules)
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
        return {
            "token": self.token,
            "mode": "companion" if self._restart else "standalone",
            "restart_available": self._restart is not None and not self._legacy,
            "restart_error": "Configuration apply failed after shutdown; the preceding engine was restored."
            if self._restart_error
            else None,
            "deployment": {
                "editable": deployment_issue is None,
                "revision": revisions["deployment"],
                "data": deployment if deployment_issue is None else None,
                "protected": protected_hooks if deployment_issue is None else [],
                "error": deployment_issue,
            },
            "rules": {
                "editable": rules_issue is None,
                "revision": revisions["rules"],
                "data": rules if rules_issue is None else None,
                "protected": protected_endpoints if rules_issue is None else [],
                "error": rules_issue,
            },
            "env": {
                "editable": env_issue is None,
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
        if path is not None and files["deployment"] is None:
            raise ConfigError("Selected deployment YAML is missing")
        values = (
            parse_deployment(_text(files["deployment"]), path)
            if path is not None
            else None
        )
        previous = applied_rules(self._db)
        candidate = self._build(values, env, previous)
        candidate.rules.validate(rules, previous)
        return candidate

    def _scene_lock(self) -> AbstractContextManager[None]:
        # Issued only after input validation. All cooperating editors share it.
        return file_lock(self._root / ".fwd-console.lock")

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
            files = self._files()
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
