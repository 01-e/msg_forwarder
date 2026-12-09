import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from fwd.adapters.config_files import file_lock
from fwd.application.config_service import ConfigError
from fwd.cli import feishu_chats, main

HOME = "https://tenant.feishu.cn/next/messenger/"
RESULT = [{"chat_id": "1" * 19, "name": "演示群", "chat_type": "unknown", "home_url": HOME}]


async def test_profile_owned_by_chromium_is_rejected_before_playwright(tmp_path, monkeypatch):
    process = SimpleNamespace(info={"cmdline": ["chromium", "--user-data-dir", str(tmp_path)]})
    monkeypatch.setattr(feishu_chats, "import_module", lambda _: SimpleNamespace(process_iter=lambda *_args, **_kw: [process]))
    monkeypatch.setattr(feishu_chats, "PlaywrightSession", lambda _: pytest.fail("Profile was opened"))
    with pytest.raises(ConfigError, match="Profile 正在使用"):
        await feishu_chats.read_visible(tmp_path, HOME)
    (tmp_path / "SingletonLock").write_text("fixture", encoding="utf-8")
    assert feishu_chats.profile_busy(tmp_path.resolve())


async def test_advisory_lock_rejects_a_second_extractor(tmp_path, monkeypatch):
    monkeypatch.setattr(feishu_chats, "profile_busy", lambda _: False)
    with file_lock(tmp_path / ".fwd-chat-list.lock"), pytest.raises(ConfigError, match="Profile 正在使用"):
        await feishu_chats.read_visible(tmp_path, HOME)


def test_cli_outputs_visible_chat_json_or_table(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FWD_DEPLOYMENT", raising=False)
    monkeypatch.setenv("FEISHU_WEB_HOME_URL", HOME)
    read = AsyncMock(return_value=RESULT)
    monkeypatch.setattr(feishu_chats, "read_visible", read)
    args = ["feishu-chats", "--profile", str(tmp_path)]
    runner = CliRunner()
    data = runner.invoke(main.app, [*args, "--json"])
    assert data.exit_code == 0 and json.loads(data.output) == RESULT
    read.assert_awaited_once_with(Path(tmp_path), HOME)
    table = runner.invoke(main.app, args)
    assert table.exit_code == 0 and "\t演示群\t未确认" in table.output
