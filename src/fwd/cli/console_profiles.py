"""Discover private Chromium profiles and manage a single cold-console QR login."""

import asyncio
import base64
import json
import os
import re
import secrets
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from shutil import rmtree
from threading import Event, Lock, Thread
from typing import Any, NamedTuple

from fwd.adapters.config_files import (
    LockUnavailable,
    file_lock,
    private_bytes,
    replace_config,
)
from fwd.adapters.feishu_dom import (
    GENERIC_ORIGINS,
    feishu_origin,
    messenger_url,
    native_id,
)
from fwd.adapters.sources.feishu_web_source import profile_operation
from fwd.application.config_service import ConfigError
from fwd.cli import feishu_chats, feishu_login
from fwd.ports.console_config import ConsoleConfigError

_MARKER = ".fwd-profile-login.json"
_PENDING = {"starting", "qr_ready"}


class VerifiedProfile(NamedTuple):
    home: str
    account: str | None


def verified_profile(directory: Path) -> VerifiedProfile | None:
    try:
        payload = private_bytes(directory / _MARKER, limit=4096)
        if payload is None:
            return None
        value = json.loads(payload)
        if not isinstance(value, dict) or not isinstance(value.get("home"), str):
            return None
        account = value.get("account")
        return VerifiedProfile(messenger_url(value["home"]), account if native_id(account) else None)
    except (OSError, ValueError):
        return None


def record_login(directory: Path, home: str, account: str | None) -> None:
    replace_config(directory / _MARKER, json.dumps({
        "home": messenger_url(home), "account": account if native_id(account) else None,
    }).encode())


def profile_home(pinned: str | None, verified: VerifiedProfile | None, fallback: str | None) -> str | None:
    if pinned and feishu_origin(pinned) not in GENERIC_ORIGINS:
        return pinned
    if verified and feishu_origin(verified.home) not in GENERIC_ORIGINS:
        return verified.home
    return pinned or fallback or (verified.home if verified else None)


def forget_login(directory: Path) -> None:
    (directory / _MARKER).unlink(missing_ok=True)


def relative_profile(directory: Path, base: Path) -> str:
    try:
        return Path(os.path.relpath(directory, base)).as_posix()
    except ValueError:  # Windows drive mismatch.
        return directory.as_posix()


def _remove_new_profile(directory: Path, parent: Path, created: os.stat_result) -> None:
    try:
        if (not directory.parent.is_symlink() and not directory.is_symlink()
                and directory.resolve() == parent / directory.name
                and os.path.samestat(directory.lstat(), created)):
            # Chromium may have written cache files before login was cancelled.
            rmtree(directory)
    except FileNotFoundError:
        pass
    except OSError:
        raise ConfigError("无法清理本次新建的 Profile，请检查目录权限或 Chromium 是否已退出") from None


def profile_owners(
    root: Path, base: Path, deployment: Mapping[str, Any], rules: Mapping[str, Any],
) -> dict[Path, str]:
    sources = {
        row["source_id"]: (root / row["auth_profile_path"]).resolve()
        for row in rules["sources"] if row["source_type"] == "FEISHU_CHAT" and row.get("auth_profile_path")
    }
    accounts = {
        alias: (base / account["user_data_dir"]).resolve()
        for alias, account in deployment.get("real_accounts", {}).items()
    }
    references: dict[Path, set[str]] = {}
    for rule in rules["rules"]:
        directories = {sources.get(rule["source_id"])} | {
            accounts.get(target.get("sender_account_id")) for target in rule["targets"]
            if target["sender_type"] == "FEISHU_REAL_ACCOUNT"
        }
        for directory in directories - {None}:
            assert directory is not None
            references.setdefault(directory, set()).add(rule["customer_id"])
    inferred = {path: next(iter(ids)) for path, ids in references.items() if len(ids) == 1}
    explicit = {
        (base / profile["user_data_dir"]).resolve(): profile["customer_id"]
        for profile in deployment.get("feishu_profiles", {}).values()
    }
    return inferred | explicit


def discover_profiles(
    root: Path,
    sources: Mapping[Path, str],
    accounts: Mapping[Path, str],
    owners: Mapping[Path, str],
    active_sources: set[Path],
    active_senders: set[Path],
) -> list[dict[str, object]]:
    profiles_dir = root.parent / "profiles"
    directories = set(sources) | set(accounts) | set(owners)
    if profiles_dir.is_dir() and not profiles_dir.is_symlink():
        directories.update(child.resolve() for child in profiles_dir.iterdir()
                           if not child.is_symlink() and child.is_dir())
    result: list[dict[str, object]] = []
    for path in sorted(directories):
        verified = verified_profile(path)
        result.append({
            "name": path.name or sources.get(path) or accounts.get(path),
            "path": relative_profile(path, root),
            "logged_in": verified is not None,
            "sender_verified": bool(verified and verified.account),
            "home_url": verified.home if verified else None,
            "customer_id": owners.get(path),
            "collecting": path in active_sources,
            "sending": path in active_senders,
        })
    return result


@dataclass
class _Job:
    id: str
    directory: Path
    state: str = "starting"
    qr: str = ""
    message: str = ""
    cancelled: Event = field(default_factory=Event)


class ProfileLogins:
    def __init__(
        self, root: Path, lease: Callable[[], AbstractContextManager[None]],
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._root = root
        self._lease = lease
        self._loop = loop
        self._guard = Lock()
        self._job: _Job | None = None
        self._thread: Thread | None = None

    def start(self, name: str, home: str, on_verified: Callable[[Path, str, str | None], None]) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) or Path(name).is_reserved():
            raise ConfigError("账号标识请使用 1–64 位字母、数字、下划线或连字符")
        try:
            url = messenger_url(home)
        except ValueError:
            raise ConfigError("请填写有效的飞书 /next/messenger/ 消息页入口") from None
        parent = self._root.parent / "profiles"
        directory = parent / name
        if parent.is_symlink() or directory.is_symlink() or directory.resolve() != parent.resolve() / name:
            raise ConfigError("扫码登录目录必须在本地 profiles 目录中")
        with self._guard:
            if self._job and self._job.state in _PENDING:
                raise ConsoleConfigError(HTTPStatus.CONFLICT, "login_busy", "已有扫码登录在进行")
            job = _Job(secrets.token_urlsafe(24), directory)
            thread = Thread(target=self._run, args=(job, url, on_verified), daemon=True, name="fwd-profile-login")
            self._job, self._thread = job, thread
            thread.start()
            return job.id

    def status(self, job_id: str, cancel: bool = False) -> dict[str, object]:
        with self._guard:
            job = self._job
            if job is None or job.id != job_id:
                raise ConsoleConfigError(HTTPStatus.NOT_FOUND, "login_missing", "扫码会话不存在或已替换")
            if cancel and job.state in _PENDING:
                job.cancelled.set()
                job.qr = ""
            return {
                "state": job.state,
                "qr": job.qr,
                "message": job.message,
                "profile": relative_profile(job.directory, self._root) if job.state == "succeeded" else None,
            }

    def cancel(self) -> None:
        with self._guard:
            if self._job and self._job.state in _PENDING:
                self._job.cancelled.set()
                self._job.qr = ""

    def close(self) -> None:
        self.cancel()
        with self._guard:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=8)

    def _publish(self, job: _Job, image: bytes) -> None:
        if len(image) > 256 * 1024 or not image.startswith(b"\x89PNG\r\n\x1a\n"):
            return
        with self._guard:
            if not job.cancelled.is_set():
                job.qr = base64.b64encode(image).decode("ascii")
                job.state = "qr_ready"

    async def _scan(self, job: _Job, home: str) -> tuple[str, str | None]:
        async def login() -> tuple[str, str | None]:
            if self._loop is None:
                return await feishu_login.login_web(job.directory, home, lambda data: self._publish(job, data))
            async with profile_operation(job.directory, exclusive=True):
                if await asyncio.to_thread(feishu_chats.profile_busy, job.directory):
                    raise ConfigError("该 Profile 正在由另一进程使用")
                return await feishu_login.login_web(job.directory, home, lambda data: self._publish(job, data))

        task = asyncio.create_task(login())
        while not task.done():
            if job.cancelled.is_set():
                task.cancel()
                break
            await asyncio.wait({task}, timeout=0.2)
        return await task

    def _run(self, job: _Job, home: str, on_verified: Callable[[Path, str, str | None], None]) -> None:
        state, message = "failed", "扫码登录未完成，请重试"
        try:
            with self._lease(), ExitStack() as cleanup:
                directory = job.directory
                parent = directory.parent
                resolved_parent = parent.resolve()
                if parent.is_symlink() or directory.is_symlink() or directory.resolve() != resolved_parent / directory.name:
                    raise ConfigError("扫码登录目录必须在本地 profiles 目录中")
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    directory.mkdir(mode=0o700)
                except FileExistsError:
                    if not directory.is_dir() or directory.resolve() != resolved_parent / directory.name:
                        raise ConfigError("账号标识对应的 Profile 路径不可用") from None
                else:
                    cleanup.callback(_remove_new_profile, directory, resolved_parent, directory.lstat())
                with ExitStack() as profile_lock:
                    try:
                        profile_lock.enter_context(file_lock(directory / ".fwd-chat-list.lock"))
                    except LockUnavailable:
                        cleanup.pop_all()
                        raise
                    if self._loop is None and feishu_chats.profile_busy(directory):
                        cleanup.pop_all()
                        raise ConfigError("该 Profile 正在使用，请先关闭对应浏览器")
                    if self._loop is None:
                        actual, account = asyncio.run(self._scan(job, home))
                    else:
                        actual, account = asyncio.run_coroutine_threadsafe(self._scan(job, home), self._loop).result()
                    if job.cancelled.is_set():
                        raise asyncio.CancelledError
                    on_verified(directory, actual, account)
                cleanup.pop_all()
            state, message = "succeeded", ""
        except asyncio.CancelledError:
            state, message = "cancelled", ""
        except (ConfigError, ConsoleConfigError) as error:
            message = str(error)
        except LockUnavailable:
            message = "该 Profile 正在使用，请先关闭对应浏览器"
        except PermissionError:
            message = "无法创建或写入 Profile，请检查配置目录上级的 profiles 目录权限"
        except Exception:
            message = "无法启动登录或保存 Profile，请检查目录和 Chromium 状态"
        finally:
            with self._guard:
                job.state, job.message, job.qr = state, message, ""
