"""Exercise the shipped console assets against the loopback HTTP service in Chromium."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
import yaml
from playwright.sync_api import expect, sync_playwright
from test_console_configuration import DEPLOYMENT, RULES

from fwd.adapters.config_files import engine_lock, file_lock
from fwd.adapters.console_snapshot import applied_rules


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as playwright:
        engine = playwright.chromium
        browser = engine.launch(
            channel=None if Path(engine.executable_path).is_file() else "chrome",
            args=["--disable-background-networking", "--no-proxy-server"],
        )
        yield browser
        browser.close()


@pytest.fixture
def page(chromium):
    context = chromium.new_context(locale="zh-CN", service_workers="block")
    faults = []

    def local_requests(route):
        if urlsplit(route.request.url).hostname == "127.0.0.1":
            route.continue_()
        else:
            faults.append("external request")
            route.abort()

    context.route("**/*", local_requests)
    tab = context.new_page()
    tab.on("pageerror", lambda exc: faults.append(str(exc)))
    tab.expose_function("reportCspViolation", lambda directive: faults.append(directive))
    tab.add_init_script(
        "document.addEventListener('securitypolicyviolation', "
        "event => window.reportCspViolation(event.effectiveDirective))"
    )
    tab.on("dialog", lambda dialog: dialog.accept())
    yield tab
    context.close()
    assert not faults


@pytest.fixture
def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def serve(folder, port, *, companion=False, cold=False):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("FWD_", "FEISHU_", "ADMIN_"))
    }
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        FWD_CONSOLE_RESTART_MODE="systemd",
    )
    args = ["run", "--console", "--console-port"] if companion else ["config-ui" if cold else "console", "--port"]
    process = subprocess.Popen(
        [sys.executable, "-m", "fwd.cli.main", *args, str(port)],
        cwd=folder, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with urlopen(url + "/api/config", timeout=1):
                    break
            except URLError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("Loopback console failed to start")
                time.sleep(0.1)
        yield url, process
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=15)


def seed_rules(folder):
    data = yaml.safe_load(RULES)
    # Exercise real rule validation while keeping browser sources offline in the daemon.
    data["sources"][0]["status"] = "DISABLED"
    data["rules"][0].update(status="DISABLED", include_keywords=["BTC"])
    (folder / "rules.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    (folder / "deployment.yaml").write_text(DEPLOYMENT, encoding="utf-8")
    (folder / ".env").write_text(
        "FWD_DEPLOYMENT=deployment.yaml\nFEISHU_WEB_HOME_URL=https://fixture.feishu.cn/next/messenger/\n",
        encoding="utf-8",
    )


def field(page, path):
    return page.locator(f'[data-path="{path}"]')


def test_cold_console_picker_applies_rules_and_respects_running_lock(tmp_path, port, page):
    seed_rules(tmp_path)
    deployment = tmp_path / "deployment.yaml"
    deployment.write_text(DEPLOYMENT + """
real_accounts:
  sender:
    user_data_dir: profile
    expected_account_id: "1000000000000000003"
""", encoding="utf-8")
    db = tmp_path / "forwarder.db"
    with serve(tmp_path, port, cold=True) as (url, _):
        with file_lock(engine_lock(db)):
            page.goto(url)
            expect(page.get_by_text("运行中（只读锁定）", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="保存并生效")).to_be_disabled()
            page.locator("#chat-profile").fill("profile")
            page.get_by_role("button", name="刷新群列表").click()
            expect(page.locator("#chat-status")).to_contain_text("仅显示已配置")
            expect(page.get_by_text("1000000000000000001", exact=True)).to_be_visible()
        page.get_by_role("button", name="重新读取配置").click()
        expect(page.get_by_role("button", name="保存并生效")).to_be_enabled()
        page.locator(".rule-item > summary").click()
        page.get_by_text("发言人、图片与投递节奏", exact=True).click()
        expect(page.get_by_text("Webhook 仅支持纯文本", exact=True)).to_be_visible()
        expect(field(page, "rules.0.allow_image")).to_be_disabled()
        expect(field(page, "rules.0.allow_image")).not_to_be_checked()
        chat_id = "1000000000000000004"
        page.route("**/api/config/chats", lambda route: route.fulfill(json={
            "scope": "visible", "accounts": ["sender"], "chats": [
                {"chat_id": chat_id, "name": "试验群", "chat_type": "unknown",
                 "home_url": "https://fixture.feishu.cn/next/messenger/"},
            ],
        }))
        page.get_by_role("button", name="刷新群列表").click()
        pick = page.get_by_role("checkbox", name="选择 试验群 " + chat_id)
        pick.check()
        page.get_by_role("button", name="将选中会话添加为源群").click()
        pick.check()
        page.locator("#chat-rule").select_option(label="forward")
        page.get_by_role("button", name="添加为真人号目标群").click()
        page.get_by_role("button", name="保存并生效").click()
        expect(page.locator("#config-toast")).to_contain_text("已保存并生效")
    config = applied_rules(db)
    assert any(source.target_endpoint == chat_id and source.auth_profile_path == "profile" for source in config.sources)
    assert any(target.sender_account_id == "sender" for target in config.rules[0].targets)
    assert chat_id in deployment.read_text(encoding="utf-8")


def test_empty_console_layout_optional_environment_and_rule_application(tmp_path, port, page):
    with serve(tmp_path, port, companion=False) as (url, _):
        res = page.goto(url)
        assert "script-src 'self'" in res.headers["content-security-policy"]
        assert "style-src 'self'" in res.headers["content-security-policy"]
        css = page.request.get(url + "/console.css").text().lower()
        assert not any(effect in css for effect in ("backdrop-filter", "gradient(", "box-shadow", "text-shadow"))
        expect(page.get_by_role("button", name="新增规则")).to_be_visible()
        expect(page.get_by_role("button", name="重启服务", exact=True)).to_be_disabled()
        expect(page.get_by_role("button", name="环境与告警")).to_be_hidden()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("style, script:not([src]), [style]").count() == 0
        assert not page.evaluate(
            "Array.from(document.querySelectorAll('*')).some(el => "
            "el.getAttributeNames().some(name => name.startsWith('on')))"
        )
        page.get_by_role("link", name="高级设置").click()
        page.get_by_role("button", name="环境与告警").click()
        expect(page.get_by_text("告警全空时仅记本地日志", exact=False)).to_be_visible()
        memory = field(page, "env.FEISHU_MEMORY_LIMIT_BYTES")
        memory.fill("bad")
        page.get_by_role("button", name="保存环境配置").click()
        expect(memory).to_be_focused()
        expect(memory).to_have_attribute("aria-invalid", "true")
        assert not (tmp_path / ".env").exists()
        memory.fill("800000000")
        page.get_by_role("link", name="运行与规则").click()
        expect(page.locator("#config-status")).to_contain_text("环境")
        expect(page.locator("#config-apply")).to_be_disabled()
        page.get_by_role("link", name="高级设置").click()
        expect(memory).to_have_value("800000000")
        page.get_by_role("button", name="保存环境配置").click()
        expect(page.locator("#config-toast")).to_contain_text("配置已保存")
        assert "FEISHU_RECEIPT_HMAC_KEY=" in (tmp_path / ".env").read_text(encoding="utf-8")
        page.get_by_role("link", name="运行与规则").click()
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(page.locator("#config-toast")).to_contain_text("规则已保存")
        assert yaml.safe_load((tmp_path / "rules.yaml").read_text()) == {
            "customers": [], "sources": [], "rules": [],
        }
        page.get_by_role("button", name="应用规则").click()
        expect(page.locator("#config-toast")).to_contain_text("规则已应用")
        page.get_by_role("link", name="查看日志").click()
        expect(page.locator("#journal")).to_have_attribute("open", "")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_rule_crud_and_stale_file_keep_the_draft(tmp_path, port, page):
    seed_rules(tmp_path)
    path = tmp_path / "rules.yaml"
    with serve(tmp_path, port, companion=False) as (url, _):
        page.goto(url)
        search = page.get_by_role("searchbox", name="搜索转发规则")
        search.fill("missing")
        expect(page.get_by_text("没有匹配的规则", exact=False)).to_be_visible()
        search.fill("BTC")
        page.locator(".rule-item summary").first.click()
        field(page, "rules.0.include_keywords").fill("ETH\nBTC")
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(page.locator("#config-toast")).to_contain_text("规则已保存")
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["rules"][0]["include_keywords"] == ["ETH", "BTC"]
        page.get_by_role("button", name="新增规则").click()
        expect(field(page, "rules.1.rule_id")).to_be_focused()
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(field(page, "rules.1.rule_id")).to_have_attribute("aria-invalid", "true")
        field(page, "rules.1.rule_id").fill("second")
        field(page, "rules.1.status").select_option("DISABLED")
        field(page, "rules.1.targets.0.target_id").fill("hook")
        field(page, "rules.1.targets.0.sender_type").select_option("FEISHU_WEBHOOK")
        page.locator(".rule-item[open]").get_by_text("发言人、图片与投递节奏", exact=True).click()
        field(page, "rules.1.allow_image").uncheck()
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(page.locator("#editor-count")).to_have_text("2 条")
        expect(page.locator(".rule-item[open]")).to_have_count(0)
        page.get_by_role("button", name="应用规则").click()
        expect(page.locator("#config-toast")).to_contain_text("规则已应用")
        assert len(applied_rules(tmp_path / "forwarder.db").rules) == 2
        page.locator(".rule-item > summary").filter(has_text="second").click()
        page.get_by_role("button", name="删除规则").click()
        expect(page.locator("#editor-count")).to_have_text("1 条")
        with path.open("a", encoding="utf-8") as stream:
            stream.write("# externally edited\n")
        with page.expect_response(lambda res: res.url.endswith("/api/config/rules")) as conflict:
            page.get_by_role("button", name="保存规则", exact=True).click()
        assert conflict.value.status == 409
        expect(page.locator("#config-error")).to_contain_text("请重新读取")
        assert len(yaml.safe_load(path.read_text(encoding="utf-8"))["rules"]) == 2
        page.get_by_role("button", name="重新读取配置").click()
        expect(page.locator("#editor-count")).to_have_text("2 条")
        page.locator(".rule-item > summary").filter(has_text="second").click()
        page.get_by_role("button", name="删除规则").click()
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(page.locator("#config-toast")).to_contain_text("规则已保存")
        assert len(yaml.safe_load(path.read_text(encoding="utf-8"))["rules"]) == 1


@pytest.mark.parametrize("populated", [False, True], ids=["empty", "populated"])
def test_restart_waits_for_new_daemon_and_reloads_configuration(tmp_path, port, page, populated):
    if populated:
        seed_rules(tmp_path)
    with serve(tmp_path, port, companion=True) as (url, process):
        page.goto(url)
        expect(page.get_by_role("button", name="新增规则")).to_be_visible()
        before = page.request.get(url + "/api/config").json()
        if populated:
            page.locator(".rule-item > summary").click()
            field(page, "rules.0.include_keywords").fill("ETH")
            expect(page.locator("#config-restart")).to_be_disabled()
            action = page.get_by_role("button", name="保存并重启")
        else:
            page.get_by_role("button", name="保存规则", exact=True).click()
            expect(page.locator("#config-toast")).to_contain_text("规则已保存")
            action = page.get_by_role("button", name="重启服务", exact=True)
        with page.expect_response(lambda res: res.url.endswith("/api/control/restart")) as restarting:
            action.click()
        response = restarting.value
        assert response.status == 202
        assert response.request.all_headers()["x-console-token"] == before["token"]
        revisions = json.loads(response.request.post_data)["revisions"]
        assert set(revisions) == {"rules", "deployment", "env"}
        assert revisions["rules"] != before["rules"]["revision"]
        assert revisions["deployment"] == before["deployment"]["revision"]
        assert revisions["env"] == before["env"]["revision"]
        assert process.wait(timeout=20) == 75
    with serve(tmp_path, port, companion=True) as (url, _):
        expect(page.locator("#config-toast")).to_contain_text("服务已恢复", timeout=20000)
        assert page.request.get(url + "/api/config").json()["token"] != before["token"]
        expect(page.locator("#config-restart")).to_be_enabled()
        if populated:
            page.locator(".rule-item > summary").click()
            expect(field(page, "rules.0.include_keywords")).to_have_value("ETH")
