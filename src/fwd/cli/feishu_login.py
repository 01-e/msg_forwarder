"""Headless operator login using the same persistent Chromium profile as capture."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import mkstemp

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fwd.adapters.config_files import file_lock, private_bytes, replace_config
from fwd.adapters.feishu_dom import (
    LOGIN,
    MESSENGER,
    SCROLLER,
    feishu_origin,
    messenger_url,
)
from fwd.application.config_service import ConfigError
from fwd.cli.console_env import edit_env

_QR = LOGIN + " .new-scan-qrcode-container .newLogin_scan-QR-code > canvas"


async def _scan(page: Page, output: Path | None, notify: Callable[[str], None]) -> str:
    previous = b""
    descriptor = None
    try:
        while not page.is_closed():
            # Never capture a lookalike login page on an external origin.
            if page.url == "about:blank":
                await asyncio.sleep(0.5)
                continue
            try:
                origin = feishu_origin(page.url)
            except ValueError:
                raise ConfigError("登录页跳转到了非飞书地址") from None
            qr = page.locator(_QR)
            try:
                if await qr.is_visible():
                    image = await qr.screenshot(type="png", timeout=3000)
                    if feishu_origin(page.url) != origin:
                        continue
                    if image != previous:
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
                elif page.url.split("?", 1)[0].split("#", 1)[0].rstrip("/") == (origin + MESSENGER).rstrip("/"):
                    if not await page.locator(LOGIN).is_visible() and await page.locator(
                        SCROLLER + ", [data-feed-id] .a11y_feed_card_item"
                    ).first.is_visible() and feishu_origin(page.url) == origin:
                        return origin + MESSENGER
            except PlaywrightTimeoutError:
                # Frames and canvases are replaced during QR rotation and login redirects.
                pass
            except PlaywrightError as exc:
                if not page.is_closed() and "execution context was destroyed" not in str(exc).lower():
                    raise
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


async def login(profile: Path, home: str, output: Path | None, timeout: int, notify: Callable[[str], None]) -> str:
    try:
        url = messenger_url(home)
    except ValueError:
        raise ConfigError("请通过 --home-url 或 FEISHU_WEB_HOME_URL 指定飞书 /next/messenger/ 入口") from None
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        async with async_playwright() as driver:
            context = await driver.chromium.launch_persistent_context(profile, headless=True)
            try:
                async with asyncio.timeout(timeout):
                    page = context.pages[0] if context.pages else await context.new_page()
                    response = await page.goto(url, wait_until="domcontentloaded")
                    if response and response.status >= 400:
                        raise ConfigError(f"飞书入口返回 HTTP {response.status}，请核对 --home-url")
                    return await _scan(page, output, notify)
            finally:
                await context.close()
    except TimeoutError:
        raise ConfigError("等待登录超时，请重新运行 auth login") from None
    except FileExistsError:
        raise ConfigError("--output 文件已存在，请选择新的二维码文件名") from None
    except PlaywrightError as exc:
        if any(mark in str(exc).lower() for mark in ("processsingleton", "singletonlock", "in use")):
            raise ConfigError("登录目录正在使用，请先停止使用该目录的采集服务") from None
        raise ConfigError("Chromium 登录失败，请检查浏览器安装、目录权限和网络") from None


def save_home(path: Path, url: str, original: bytes | None) -> None:
    with file_lock(path.parent / ".fwd-console.lock"):
        if private_bytes(path) != original:
            raise ConfigError(".env 在扫码期间已变更，请检查后重试")
        updated = edit_env((original or b"").decode("utf-8"), {"FEISHU_WEB_HOME_URL": messenger_url(url)}, {})
        replace_config(path, updated.encode("utf-8"), expected=(original,))
