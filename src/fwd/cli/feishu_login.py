"""Headless operator login using the same persistent Chromium profile as capture."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import mkstemp
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fwd.adapters.config_files import file_lock, private_bytes, replace_config
from fwd.adapters.feishu_dom import (
    LOGIN,
    MESSENGER,
    SCROLLER,
    feishu_origin,
    inspect_chat,
    landed_messenger,
    messenger_url,
    native_id,
    select_chat,
)
from fwd.adapters.sources.feishu_web_source import _finish
from fwd.application.config_service import ConfigError
from fwd.cli.console_env import edit_env

_QR = LOGIN + " .new-scan-qrcode-container .newLogin_scan-QR-code > canvas"
_SSO_RETURN_TIMEOUT = 10.0
_NAVIGATION_RETRY_DELAY = 0.2
_NAVIGATION_ERRORS = (
    "net::err_aborted",
    "interrupted by another navigation",
    "navigation interrupted",
    "cannot find context with specified id",
    "execution context was destroyed",
    "element is not attached",
    "node is detached",
    "frame was detached",
    "frame has been detached",
    "most likely because of a navigation",
)


def _is_transient_navigation_error(error: PlaywrightError) -> bool:
    if isinstance(error, PlaywrightTimeoutError):
        return False
    # Later lines may quote a URL or selector in the Playwright call log.
    message = str(error).partition("\n")[0].lower()
    return any(mark in message for mark in _NAVIGATION_ERRORS)


def _sso_transit(url: str) -> bool:
    if "\\" in url or any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc.lower() in {"accounts.doubao.com", "accounts.doubao.com:443"}
        and parts.path.startswith("/flow-account/oauth/")
    )


def _browser_failure(error: PlaywrightError) -> str:
    detail = str(error).lower()
    if "executable doesn't exist" in detail or "playwright install" in detail:
        return "未找到 Playwright Chromium，请检查浏览器安装和 PLAYWRIGHT_BROWSERS_PATH"
    if any(mark in detail for mark in ("permission denied", "access is denied", "eacces", "read-only file system")):
        return "Chromium 无法访问浏览器或 Profile 目录，请检查目录权限"
    if any(mark in detail for mark in ("processsingleton", "singletonlock", "in use")):
        return "登录目录正在使用，请先关闭使用该 Profile 的浏览器或采集服务"
    return "Chromium 扫码登录失败，请检查浏览器状态和网络"


async def _scan(
    page: Page, output: Path | None, notify: Callable[[str], None], *,
    publish: Callable[[bytes], None] | None = None,
) -> str:
    previous = b""
    descriptor = None
    clock = asyncio.get_running_loop().time
    sso_deadline = None
    try:
        while not page.is_closed():
            url = page.url
            if url == "about:blank":
                await asyncio.sleep(0.5)
                continue
            if _sso_transit(url):
                if sso_deadline is None:
                    sso_deadline = clock() + _SSO_RETURN_TIMEOUT
                remaining = sso_deadline - clock()
                if remaining <= 0:
                    raise ConfigError("飞书 SSO 跳转超时，登录页仍停留在非飞书地址，请重试")
                await asyncio.sleep(min(0.2, remaining))
                continue
            try:
                feishu_origin(url)
            except ValueError:
                raise ConfigError("登录页跳转到了非飞书地址") from None
            sso_deadline = None
            try:
                qr = page.locator(_QR)
                if await qr.is_visible():
                    canvas = await qr.element_handle(timeout=3000)
                    try:
                        if page.url != url or await canvas.evaluate("(element) => element.ownerDocument.URL") != url:
                            continue
                        image = await canvas.screenshot(type="png", timeout=3000)
                    finally:
                        await canvas.dispose()
                    if page.url != url:
                        continue
                    if image != previous:
                        if publish is not None:
                            publish(image)
                            previous = image
                            continue
                        if descriptor is None:
                            if output is None:
                                descriptor, name = mkstemp(prefix="fwd-login-", suffix=".png")
                                output = Path(name)
                            else:
                                descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                                     | getattr(os, "O_BINARY", 0), 0o600)
                        with os.fdopen(os.dup(descriptor), "wb") as stream:
                            stream.seek(0)
                            stream.write(image)
                            stream.truncate()
                        if not previous:
                            notify(f"请用飞书扫描 {output}，登录期间可重新读取此文件。")
                        previous = image
                elif urlsplit(url).path.rstrip("/") == MESSENGER.rstrip("/"):
                    if not await page.locator(LOGIN).is_visible() and await page.locator(
                        SCROLLER + ", [data-feed-id] .a11y_feed_card_item"
                    ).first.is_visible() and page.url == url:
                        return landed_messenger(url)
            except PlaywrightTimeoutError:
                # Frames and canvases are replaced during QR rotation and login redirects.
                pass
            except PlaywrightError as exc:
                if page.is_closed():
                    break
                if not _is_transient_navigation_error(exc):
                    raise
                await asyncio.sleep(_NAVIGATION_RETRY_DELAY)
                continue
            await asyncio.sleep(1)
        raise ConfigError("登录窗口已关闭")
    finally:
        if descriptor is not None:
            try:
                if output is not None and output.exists() and os.path.samestat(os.fstat(descriptor), output.lstat()):
                    os.close(descriptor)
                    descriptor = None
                    output.unlink(missing_ok=True)
            finally:
                if descriptor is not None:
                    os.close(descriptor)


@asynccontextmanager
async def _login_page(profile: Path, home: str, timeout: int) -> AsyncIterator[Page]:
    try:
        url = messenger_url(home)
    except ValueError:
        raise ConfigError("请通过 --home-url 或 FEISHU_WEB_HOME_URL 指定飞书 /next/messenger/ 入口") from None
    try:
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        async with async_playwright() as driver:
            context = await driver.chromium.launch_persistent_context(
                profile, headless=True, locale="zh-CN"
            )
            try:
                async with asyncio.timeout(timeout):
                    page = context.pages[0] if context.pages else await context.new_page()
                    try:
                        response = await page.goto(url, wait_until="commit")
                    except PlaywrightError as exc:
                        if page.is_closed() or not _is_transient_navigation_error(exc):
                            raise
                        # Let the replacement navigation finish without restarting the SSO chain.
                        await asyncio.sleep(_NAVIGATION_RETRY_DELAY)
                    else:
                        if response and response.status >= 400 and not _sso_transit(response.url):
                            raise ConfigError(f"飞书入口返回 HTTP {response.status}，请检查登录入口")
                    yield page
            finally:
                await _finish(context.close())
    except PlaywrightTimeoutError:
        raise ConfigError("打开飞书登录页超时，请检查网络和登录入口") from None
    except TimeoutError:
        raise ConfigError("等待扫码登录超时，请重新生成二维码") from None
    except PermissionError:
        raise ConfigError("无法访问登录目录，请检查 Profile 或二维码输出目录权限") from None
    except FileExistsError:
        raise ConfigError("--output 文件已存在，请选择新的二维码文件名") from None
    except PlaywrightError as exc:
        raise ConfigError(_browser_failure(exc)) from None


async def login(profile: Path, home: str, output: Path | None, timeout: int, notify: Callable[[str], None]) -> str:
    async with _login_page(profile, home, timeout) as page:
        return await _scan(page, output, notify)


async def messenger_account(page: Page, home: str, candidates: tuple[str, ...] = ()) -> str | None:
    """Use the same trusted chat evidence as the real-account sender."""
    def at_home() -> bool:
        return feishu_origin(page.url) + urlsplit(page.url).path.rstrip("/") == home.rstrip("/")

    if not at_home():
        return None
    async def editor_account(chat_id: str | None) -> str | None:
        # A mounted conversation may precede the editor's currentUser model.
        for attempt in range(16):
            if attempt:
                await asyncio.sleep(0.1)
            evidence = await inspect_chat(page)
            if not at_home() or evidence["login"] or not evidence["online"]:
                return None
            if chat_id is not None and evidence["chat"] != chat_id:
                return None
            if native_id(evidence["account"]):
                return evidence["account"]
        return None

    if account := await editor_account(None):
        return account
    cards = page.locator("[data-feed-id] .a11y_feed_card_item").filter(visible=True)
    ids = await cards.evaluate_all(
        "cards => cards.map(card => card.closest('[data-feed-id]').getAttribute('data-feed-id'))"
    )
    # Virtual lists may only have non-editable feeds mounted after scrolling.
    current = (await inspect_chat(page))["chat"]
    deadline = asyncio.get_running_loop().time() + 9
    for chat_id in dict.fromkeys((*candidates, *ids)):
        if not native_id(chat_id) or chat_id == current:
            continue
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0 or not at_home():
            break
        try:
            async with asyncio.timeout(min(3, remaining)):
                await select_chat(page, chat_id)
                if account := await editor_account(chat_id):
                    return account
        except (TimeoutError, ValueError, PlaywrightError):
            continue
    return None


async def login_web(profile: Path, home: str, publish: Callable[[bytes], None]) -> tuple[str, str | None]:
    async with _login_page(profile, home, 300) as page:
        while True:
            actual = await _scan(page, None, lambda _: None, publish=publish)
            try:
                account = await messenger_account(page, actual)
            except (ValueError, PlaywrightError):
                account = None
            try:
                if landed_messenger(page.url) == actual:
                    return actual, account
            except ValueError:
                pass


def save_home(path: Path, url: str, original: bytes | None) -> None:
    with file_lock(path.parent / ".fwd-console.lock"):
        if private_bytes(path) != original:
            raise ConfigError(".env 在扫码期间已变更，请检查后重试")
        updated = edit_env((original or b"").decode("utf-8"), {"FEISHU_WEB_HOME_URL": messenger_url(url)}, {})
        replace_config(path, updated.encode("utf-8"), expected=(original,))
