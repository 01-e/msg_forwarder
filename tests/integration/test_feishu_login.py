"""Operator login using local fixtures; no account credentials or network access."""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright
from typer.testing import CliRunner

from fwd.application.config_service import ConfigError
from fwd.cli import feishu_login, main

HOME = "https://tenant.feishu.cn/next/messenger/"


async def test_scans_only_fixture_canvas_and_revokes_png_after_redirect(tmp_path):
    sample = Path(__file__).resolve().parents[2] / "docs/samples/feishu/login_qr.html"
    output = tmp_path / "qr.png"
    async with async_playwright() as driver:
        engine = driver.chromium
        browser = await engine.launch(channel=None if Path(engine.executable_path).is_file() else "chrome")
        try:
            page = await browser.new_page()
            await page.route("**/*", lambda route: route.fulfill(
                content_type="text/html",
                body=sample.read_text(encoding="utf-8") if "passport.feishu.cn" in route.request.url
                else '<div data-feed-id="test"><button class="a11y_feed_card_item">群</button></div>',
            ))
            await page.goto("https://passport.feishu.cn/login")
            ready = asyncio.Event()
            scan = asyncio.create_task(feishu_login._scan(page, output, lambda _: ready.set()))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                assert output.read_bytes().startswith(b"\x89PNG")
                if os.name == "posix":
                    assert output.stat().st_mode & 0o777 == 0o600
                await page.goto(HOME)
                assert await asyncio.wait_for(scan, 10) == HOME
            finally:
                scan.cancel()
                await asyncio.gather(scan, return_exceptions=True)
            assert not output.exists()
        finally:
            await browser.close()


def test_cli_uses_bound_profile_and_confirms_env_change(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FWD_DEPLOYMENT", raising=False)
    original = "# keep me\nFEISHU_WEB_HOME_URL=https://old.feishu.cn/next/messenger/\n"
    Path(".env").write_text(original, encoding="utf-8")
    Path("rules.yaml").write_text(
        "customers: []\nrules: []\nsources:\n- source_id: group\n  source_type: FEISHU_CHAT\n"
        "  target_endpoint: '1234567890123456789'\n  auth_profile_path: profiles/group\n", encoding="utf-8",
    )
    scan = AsyncMock(return_value=HOME)
    monkeypatch.setattr(feishu_login, "login", scan)
    runner = CliRunner()
    assert "auth" in runner.invoke(main.app, ["--help"]).output
    args = ["auth", "login", "--source", "group"]
    assert runner.invoke(main.app, args, input="n\n").exit_code == 0
    assert Path(".env").read_text(encoding="utf-8") == original
    yes = runner.invoke(main.app, args, input="y\n")
    assert yes.exit_code == 0, yes.output
    assert scan.await_args.args[0] == Path("profiles/group")
    assert HOME in yes.output and HOME in Path(".env").read_text(encoding="utf-8")
    assert Path(".env.bak").read_text(encoding="utf-8") == original
    with pytest.raises(ConfigError, match="已变更"):
        feishu_login.save_home(Path(".env"), HOME, original.encode())
