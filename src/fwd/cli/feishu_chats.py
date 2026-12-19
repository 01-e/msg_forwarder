"""Read the visible Feishu sidebar from an idle Chromium profile."""

import asyncio
from collections.abc import Callable
from importlib import import_module
from pathlib import Path

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from fwd.adapters.config_files import LockUnavailable, file_lock
from fwd.adapters.feishu_dom import MESSENGER, feishu_origin
from fwd.adapters.sources.feishu_web_protocol import (
    PlaywrightFeishuPageProtocol,
    VisibleChat,
)
from fwd.adapters.sources.feishu_web_source import (
    PlaywrightSession,
    SourceError,
    profile_operation,
)
from fwd.application.config_service import ConfigError
from fwd.cli.feishu_login import messenger_account

_BUSY = "飞书 Profile 正在使用。请先执行 sudo systemctl stop fwd，或在 fwd config-ui 中查看已配置的会话。"


class ProfileLoginRequired(ConfigError):
    """The trusted Feishu page is showing a login screen."""


def profile_busy(directory: Path, *, check_marker: bool = True) -> bool:
    singleton = directory / "SingletonLock"
    if check_marker and (singleton.is_symlink() or singleton.exists()):
        return True
    psutil = import_module("psutil")
    for process in psutil.process_iter(["cmdline"], ad_value=None):
        args = process.info.get("cmdline") or []
        for index, arg in enumerate(args):
            prefix = "--user-data-dir="
            path = arg[len(prefix):] if arg.startswith(prefix) else (
                args[index + 1] if arg == "--user-data-dir" and index + 1 < len(args) else ""
            )
            if path and Path(path).resolve() == directory:
                return True
    return False


async def read_visible(
    profile: Path, home: str | None, *, verified: Callable[[str, str | None], None] | None = None,
    managed: bool = False,
) -> list[VisibleChat]:
    directory = profile.resolve()
    if not directory.is_dir():
        raise ConfigError("找不到已登录的 Chromium Profile 目录")
    if not managed and await asyncio.to_thread(profile_busy, directory):
        raise ConfigError(_BUSY)
    if not home:
        raise ConfigError("请先配置 FEISHU_WEB_HOME_URL")
    try:
        protocol = PlaywrightFeishuPageProtocol(home)
    except ValueError:
        raise ConfigError("飞书消息页入口格式不正确") from None
    async def scan(page: Page) -> list[VisibleChat]:
        chats = await protocol.list_visible_chats(page)
        if verified is not None:
            actual = feishu_origin(page.url) + MESSENGER
            try:
                groups = tuple(chat["chat_id"] for chat in chats if chat["chat_type"] == "group")
                account = await messenger_account(page, actual, groups)
            except (ValueError, PlaywrightError):
                account = None
            verified(actual, account)
        return chats

    try:
        if managed:
            async with asyncio.timeout(90), profile_operation(directory, exclusive=False) as page:
                assert page is not None
                return await scan(page)
        with file_lock(directory / ".fwd-chat-list.lock"):
            if await asyncio.to_thread(profile_busy, directory):
                raise ConfigError(_BUSY)
            session = PlaywrightSession(directory)
            try:
                async with asyncio.timeout(60):
                    await session.start()
                    return await scan(await session.page())
            finally:
                async with asyncio.timeout(30):
                    if not await session.close():
                        raise ConfigError("无法确认 Chromium 已退出，请检查 Profile 占用状态")
    except LockUnavailable:
        raise ConfigError(_BUSY) from None
    except SourceError as exc:
        if str(exc) == "login_required":
            raise ProfileLoginRequired("飞书账号需要登录，请先执行 fwd auth login --source <source_id>") from None
        raise ConfigError("飞书消息页暂不可读取，请检查租户入口和登录状态") from None
    except TimeoutError:
        raise ConfigError("读取飞书会话超时，请检查本机网络和浏览器状态") from None
    except Exception:
        if not managed and await asyncio.to_thread(profile_busy, directory):
            raise ConfigError(_BUSY) from None
        raise
