"""Deployment preflight and operator environment regressions."""

import sqlite3
from pathlib import Path

import pytest
from test_console_configuration import DEPLOYMENT, RULES
from typer.testing import CliRunner

from fwd.cli import main


def test_apply_checks_webhook_bindings_in_both_directions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("deployment.yaml").write_text(DEPLOYMENT, encoding="utf-8")
    Path("rules.yaml").write_text(RULES, encoding="utf-8")
    monkeypatch.setenv("FWD_DEPLOYMENT", "deployment.yaml")
    monkeypatch.setenv("FEISHU_WEB_HOME_URL", "https://fixture.feishu.cn/next/messenger/")
    monkeypatch.setenv("FEISHU_DELIVERY_WEBHOOK_URL", "https://example.test/private-canary")
    monkeypatch.setenv("FEISHU_DELIVERY_TARGET_ID", "hook")
    args = ["--db", "test.db", "apply", "-f", "rules.yaml"]
    runner = CliRunner()
    first = runner.invoke(main.app, args)
    assert first.exit_code == 0, first.output
    for target in ["wrong", ""]:
        monkeypatch.setenv("FEISHU_DELIVERY_TARGET_ID", target)
        bad = runner.invoke(main.app, args)
        assert bad.exit_code == 2 and "FEISHU_DELIVERY_TARGET_ID" in bad.output
        assert "private-canary" not in bad.output
    with sqlite3.connect("test.db") as db:
        assert db.execute("SELECT value FROM system_meta WHERE key='config_version'").fetchone() == (1,)


@pytest.mark.parametrize(("process", "file", "expected"), [
    (None, "", "sibling"), (None, "/file", "/file"), ("", "/file", "/file"),
    ("/manual", "/file", "/manual"),
])
def test_browser_location_precedence(tmp_path, monkeypatch, process, file, expected):
    config = tmp_path / "config"
    config.mkdir()
    browsers = tmp_path / "browsers"
    (browsers / "chromium-fixture").mkdir(parents=True)
    monkeypatch.chdir(config)
    monkeypatch.delenv("FWD_DEPLOYMENT", raising=False)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    if process is not None:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", process)
    Path(".env").write_text("PLAYWRIGHT_BROWSERS_PATH=" + file, encoding="utf-8")
    main._settings(None)
    assert main.os.environ["PLAYWRIGHT_BROWSERS_PATH"] == (str(browsers) if expected == "sibling" else expected)


@pytest.mark.parametrize("exists", [False, True])
def test_browser_location_keeps_playwright_default_without_nonempty_cache(tmp_path, monkeypatch, exists):
    config = tmp_path / "config"
    config.mkdir()
    if exists:
        (tmp_path / "browsers").mkdir()
    monkeypatch.chdir(config)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    main._set_browser_path({})
    assert "PLAYWRIGHT_BROWSERS_PATH" not in main.os.environ
