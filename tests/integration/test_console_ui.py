"""Exercise the shipped console assets against the loopback HTTP service in Chromium."""

import json
import os
import re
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
from playwright.async_api import BrowserType, ElementHandle, Locator, Page
from playwright.async_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright
from test_console_configuration import DEPLOYMENT, RULES, verify_profile_fixture

from fwd.adapters.config_files import engine_lock, file_lock
from fwd.adapters.console_snapshot import applied_rules
from fwd.adapters.local_console import start_console
from fwd.cli import console_configuration, console_profiles, feishu_login, main
from fwd.cli.console_env import effective_env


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
def serve(folder, port, *, companion=False, cold=False, restart_mode="systemd"):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("FWD_", "FEISHU_", "ADMIN_"))
    }
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        FWD_CONSOLE_RESTART_MODE=restart_mode,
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
    verify_profile_fixture(folder / "profile")


def field(page, path):
    return page.locator(f'[data-path="{path}"]')


def stub_sidebar(page, chats_by_profile, kinds=None):
    def respond(route):
        profile = route.request.post_data_json["profile"]
        route.fulfill(json={
            "scope": "visible",
            "refreshed_at_ms": 1_765_000_000_000,
            "chat_count": len(chats_by_profile[profile]),
            "chats": [
                {"chat_id": chat_id, "name": name, "chat_type": (kinds or {}).get(chat_id, "unknown"),
                 "home_url": "https://fixture.feishu.cn/next/messenger/"}
                for chat_id, name in chats_by_profile[profile]
            ],
        })

    page.route("**/api/config/chats", respond)


def wizard_next(wizard):
    wizard.get_by_role("button", name="下一步").click()


def save_cold(page, version):
    page.get_by_role("button", name="保存并生效").click()
    expect(page.locator("#config-toast")).to_contain_text("已保存并生效")
    expect(page.locator("#cold-version")).to_have_text(f"配置版本 {version}")


@pytest.mark.parametrize(("configured_home", "auth_host", "sso"), [
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", None),
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", "returns"),
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", "goto-race"),
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", "locator-race"),
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", "screenshot-race"),
    ("https://tenant.feishu.cn/next/messenger/", "accounts.feishu.cn", "stalls"),
    ("", "passport.feishu.cn", None),
    ("https://tenant.larksuite.com/next/messenger/", "accounts.larksuite.com", None),
])
def test_cold_console_displays_qr_after_auth_redirect(
    tmp_path, port, page, monkeypatch, configured_home, auth_host, sso,
):
    root = tmp_path / "config"
    root.mkdir()
    (root / "deployment.yaml").write_text(yaml.safe_dump({"feishu_home_url": configured_home}), encoding="utf-8")
    env_path = root / ".env"
    env_path.write_text("FWD_DEPLOYMENT=deployment.yaml\n", encoding="utf-8")
    home = configured_home or "https://www.feishu.cn/next/messenger/"
    auth = f"https://{auth_host}/accounts/page/login"
    login_url = auth
    redirects = {home: (auth, 0)}
    stalled_url = None
    if sso:
        authorize = "https://accounts.doubao.com/flow-account/oauth/authorize/?biz_name=feishu&prompt=none"
        unlogin = "https://accounts.doubao.com/flow-account/oauth/authorize/unlogin?fixture=1"
        login_url = auth + "?fixture=1&force_use_feishu_login=1"
        redirects.update({auth: (authorize, 0), authorize: (unlogin, 350)})
        if sso == "stalls":
            stalled_url = unlogin
            monkeypatch.setattr(feishu_login, "_SSO_RETURN_TIMEOUT", 0.8)
        else:
            redirects[unlogin] = (login_url, 1500)
    signed_in = f"https://verified.{auth_host.split('.', 1)[1]}/next/messenger/"
    landing = signed_in + "?from=fixture-login"
    sample = Path(__file__).resolve().parents[2] / "docs/samples/feishu/login_qr.html"
    qr_markup = sample.read_text(encoding="utf-8")
    login_html = qr_markup + f"""
        <script>
          const canvas = document.querySelector("canvas");
          canvas.hidden = true;
          setTimeout(() => {{
            canvas.getContext("2d").fillRect(0, 0, 80, 80);
            canvas.hidden = false;
          }}, 250);
          const check = setInterval(async () => {{
            const response = await fetch("/fixture/scan", {{cache: "no-store"}});
            if (await response.text() === "scanned") {{
              clearInterval(check);
              location.replace({json.dumps(landing)});
            }}
          }}, 100);
        </script>
    """
    visited = []
    screenshot_urls = []
    interrupted = []
    scanned = False

    async def site(route):
        url = route.request.url
        if route.request.is_navigation_request():
            visited.append(url)
        if url == auth and sso in {"locator-race", "screenshot-race"}:
            await route.fulfill(content_type="text/html", body=qr_markup)
        elif url in redirects:
            destination, delay = redirects[url]
            markup = qr_markup if urlsplit(url).hostname == "accounts.doubao.com" else ""
            await route.fulfill(
                content_type="text/html",
                body=markup + f"<script>setTimeout(() => location.replace({json.dumps(destination)}), {delay})</script>",
            )
        elif url == login_url:
            await route.fulfill(content_type="text/html", body=login_html)
        elif url == stalled_url:
            await route.fulfill(content_type="text/html", body=qr_markup)
        elif url == f"https://{auth_host}/fixture/scan":
            await route.fulfill(body="scanned" if scanned else "waiting")
        elif url == landing:
            await route.fulfill(
                content_type="text/html",
                body='<div data-feed-id="fixture"><button class="a11y_feed_card_item">群</button></div>',
            )
        else:
            await route.abort()

    launch = BrowserType.launch_persistent_context

    async def launch_fixture(engine, directory, **kwargs):
        context = await launch(
            engine, directory, **kwargs, service_workers="block",
            channel=None if Path(engine.executable_path).is_file() else "chrome",
            args=["--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        await context.route("**/*", site)
        return context

    monkeypatch.setattr(BrowserType, "launch_persistent_context", launch_fixture)
    if sso == "goto-race":
        goto = Page.goto

        async def interrupted_goto(browser_page, url, **kwargs):
            if url != home:
                return await goto(browser_page, url, **kwargs)
            interrupted.append(url)
            await goto(browser_page, url, **kwargs)
            raise PlaywrightError(f"Page.goto: net::ERR_ABORTED at {url}")

        monkeypatch.setattr(Page, "goto", interrupted_goto)
    elif sso == "locator-race":
        element_handle = Locator.element_handle

        async def interrupted_lookup(locator, **kwargs):
            if locator.page.url == auth:
                interrupted.append(auth)
                await locator.page.goto(redirects[auth][0], wait_until="commit")
                raise PlaywrightError("Locator.element_handle: Execution context was destroyed")
            return await element_handle(locator, **kwargs)

        monkeypatch.setattr(Locator, "element_handle", interrupted_lookup)
    elif sso == "screenshot-race":
        screenshot = ElementHandle.screenshot

        async def screenshot_with_redirect(element, **kwargs):
            frame = await element.owner_frame()
            assert frame is not None
            screenshot_urls.append(frame.url)
            if frame.url == auth:
                await frame.goto(redirects[auth][0], wait_until="commit")
                raise PlaywrightError(
                    "ElementHandle.screenshot: Protocol error (DOM.scrollIntoViewIfNeeded): "
                    "Cannot find context with specified id"
                )
            return await screenshot(element, **kwargs)

        monkeypatch.setattr(ElementHandle, "screenshot", screenshot_with_redirect)
    monkeypatch.setattr(console_configuration, "_service_active", lambda: False)
    monkeypatch.chdir(root)
    url = f"http://127.0.0.1:{port}"
    db = root / "forwarder.db"
    snapshot = main._console_snapshot(db, {"FWD_DEPLOYMENT": "deployment.yaml"})
    config = console_configuration.ConsoleConfiguration(
        origin=url, root=root, db=db, reference="deployment.yaml", overrides={}, cold=True,
        build=lambda *_: pytest.fail("QR login must not apply forwarding rules"),
    )
    snapshot.configuration = config
    try:
        with start_console("127.0.0.1", port, snapshot):
            page.goto(url)
            page.locator("#cold-login").click(timeout=10_000)
            page.locator("#profile-login-name").fill("new-account")
            start = page.get_by_role("button", name="生成二维码")
            expect(start).to_be_disabled()
            page.locator("#profile-login-customer").select_option(label="+ 新建客户")
            page.get_by_label("新客户名称").fill("扫码创建的客户")
            expect(page.get_by_label("飞书消息页入口")).to_be_hidden()
            if configured_home:
                page.get_by_text("高级设置（可选）", exact=True).click()
                page.get_by_label("飞书消息页入口").fill(configured_home)
            start.click()
            image = page.locator("#profile-login-qr")
            if stalled_url:
                expect(page.locator("#profile-login-status")).to_contain_text("SSO 跳转超时", timeout=10_000)
                expect(image).to_be_hidden()
                assert visited == [*redirects, stalled_url]
                assert not (tmp_path / "profiles" / "new-account").exists()
                return
            expect(image).to_be_visible(timeout=10_000)
            assert image.evaluate("image => image.decode().then(() => image.naturalWidth)") > 0
            assert visited == [*redirects, login_url]
            if sso == "screenshot-race":
                assert screenshot_urls[:2] == [auth, login_url]
                assert set(screenshot_urls[1:]) == {login_url}
            elif sso in {"goto-race", "locator-race"}:
                assert interrupted == [home if sso == "goto-race" else auth]
            assert "FEISHU_WEB_HOME_URL" not in env_path.read_text(encoding="utf-8")

            scanned = True
            expect(page.locator("#config-toast")).to_contain_text("飞书登录成功", timeout=10_000)
            expect(image).to_be_hidden()
            assert image.get_attribute("src") is None
            group = page.locator(".customer-profile-group").filter(has_text="扫码创建的客户")
            expect(group).to_contain_text("new-account")
            expect(group.get_by_text("已验证登录", exact=True)).to_be_visible()
            expect(group.get_by_text("空闲", exact=True)).to_be_visible()
    finally:
        config.close()

    assert visited == [*redirects, login_url, landing]
    profile = console_profiles.verified_profile(tmp_path / "profiles" / "new-account")
    assert profile and profile.home == signed_in
    customer = yaml.safe_load((root / "rules.yaml").read_bytes())["customers"][0]
    profiles = yaml.safe_load((root / "deployment.yaml").read_bytes())["feishu_profiles"]
    assert profiles["new-account"]["customer_id"] == customer["customer_id"]
    assert profiles["new-account"]["home_url"] == signed_in
    saved_home = effective_env(env_path.read_text(encoding="utf-8"), {}).get("FEISHU_WEB_HOME_URL")
    assert saved_home == (None if configured_home else signed_in)


def test_cold_console_can_save_an_empty_configuration(tmp_path, port, page):
    (tmp_path / ".env").write_text(
        "FEISHU_DELIVERY_TARGET_ID=reserved\n"
        "FEISHU_DELIVERY_WEBHOOK_URL=https://example.test/reserved\n",
        encoding="utf-8",
    )
    with serve(tmp_path, port, cold=True) as (url, _):
        page.goto(url)
        save_cold(page, 1)

    assert yaml.safe_load((tmp_path / "rules.yaml").read_bytes()) == {
        "customers": [], "sources": [], "rules": [],
    }
    snapshot = applied_rules(tmp_path / "forwarder.db")
    assert (snapshot.customers, snapshot.sources, snapshot.rules) == ((), (), ())


def test_cold_console_creates_the_first_webhook_route_with_a_discovered_profile(tmp_path, port, page):
    root = tmp_path / "config"
    root.mkdir()
    verify_profile_fixture(tmp_path / "profiles" / "source")
    (root / ".env").write_text(
        "FWD_DEPLOYMENT=deployment.yaml\nFEISHU_WEB_HOME_URL=https://fixture.feishu.cn/next/messenger/\n",
        encoding="utf-8",
    )
    (root / "deployment.yaml").write_text(
        "feishu_profiles: {source: {user_data_dir: ../profiles/source, customer_id: demo}}\n", encoding="utf-8",
    )
    customers_only = yaml.safe_load(RULES)
    customers_only.update(sources=[], rules=[])
    (root / "rules.yaml").write_text(yaml.safe_dump(customers_only), encoding="utf-8")
    source = "1000000000000000001"
    receiver = "1000000000000000002"
    secret_url = "https://example.test/webhook-first-route-fixture"
    archive = [(f"2000000000000000{index:03d}", f"另一个群 {index}") for index in range(120)]
    stub_sidebar(page, {"../profiles/source": [(source, "源群"), (receiver, "源群"), *archive]})
    with serve(root, port, cold=True) as (url, _):
        page.goto(url)
        page.get_by_role("button", name="新建转发线路").click()
        wizard = page.get_by_role("dialog", name="新建转发线路")
        expect(wizard.get_by_role("button", name="下一步")).to_be_disabled()
        wizard.get_by_label("归属客户").select_option("demo")
        wizard_next(wizard)
        expect(wizard.get_by_label("采集账号 Profile 路径")).to_have_value("../profiles/source")
        wizard.get_by_role("button", name="刷新群列表").click()
        expect(wizard.get_by_role("radio")).to_have_count(122)
        search = wizard.get_by_role("searchbox", name="搜索源群")
        search.fill(archive[-1][0])
        expect(wizard.get_by_role("radio")).to_have_count(1)
        expect(wizard.get_by_role("radio", name="另一个群 119 " + archive[-1][0])).to_be_visible()
        search.fill(source)
        expect(wizard.get_by_role("radio")).to_have_count(1)
        wizard.get_by_role("radio", name="源群 " + source).check()
        wizard_next(wizard)
        wizard.get_by_role("button", name="填写新 Webhook 地址").click()
        wizard.get_by_label("目标别名").fill("webhook_01")
        wizard.get_by_label("Webhook 地址").fill(secret_url)
        expect(wizard.get_by_role("radio", name="源群 " + source)).to_be_disabled()
        wizard.get_by_label("目标群会话 ID").fill(source)
        wizard_next(wizard)
        expect(wizard.locator("#wizard-error")).to_contain_text("源群与目标群不能是同一个群聊")
        wizard.get_by_role("radio", name="源群 " + receiver).check()
        wizard.get_by_role("button", name="上一步").click()
        expect(wizard.get_by_role("radio", name="源群 " + receiver)).to_be_disabled()
        wizard_next(wizard)
        wizard_next(wizard)
        wizard.get_by_role("button", name="添加线路").click()
        with page.expect_request("**/api/config/save-apply") as request:
            save_cold(page, 1)
        assert request.value.post_data_json["webhooks"] == [{
            "target_id": "webhook_01", "webhook_url": secret_url, "conversation_id": receiver,
        }]
    deployed = yaml.safe_load((root / "deployment.yaml").read_bytes())
    assert deployed["webhooks"][0]["webhook_url"] == secret_url
    assert deployed["target_conversations"][0]["conversation_id"] == receiver
    saved = yaml.safe_load((root / "rules.yaml").read_bytes())
    assert saved["sources"][0]["source_name"] == "源群"
    assert saved["rules"][0]["targets"][0]["target_id"] == "webhook_01"


def test_cold_console_deletes_only_unreferenced_customers_and_shows_one_error(tmp_path, port, page):
    seed_rules(tmp_path)
    path = tmp_path / "rules.yaml"
    rules = yaml.safe_load(path.read_bytes())
    rules["customers"].append({"customer_id": "idle", "customer_name": "闲置客户", "status": "ENABLED"})
    path.write_text(yaml.safe_dump(rules), encoding="utf-8")
    original = path.read_bytes()

    with serve(tmp_path, port, cold=True) as (url, _):
        page.goto(url)
        page.get_by_role("link", name="高级设置").click()
        page.locator("#maintenance > summary").click()
        page.get_by_text("客户、采集源与账号高级管理", exact=True).click()
        referenced = page.get_by_role("button", name="删除客户 Fixture")
        referenced.click()
        expect(page.locator("#config-error")).to_contain_text("请先删除该客户的关联线路")
        expect(referenced).to_be_visible()

        idle = page.get_by_role("button", name="删除客户 闲置客户")
        idle.click()
        expect(idle).to_have_count(0)
        assert path.read_bytes() == original

        expect(page.locator("#apply-step")).to_be_visible()
        page.get_by_role("link", name="运行与规则").click()
        line = page.locator(".cold-line")
        line.get_by_role("button", name="编辑").click()
        wizard = page.get_by_role("dialog", name="编辑线路")
        wizard_next(wizard)
        wizard_next(wizard)
        wizard.get_by_role("button", name="填写新 Webhook 地址").click()
        wizard.get_by_label("目标别名").fill("loop")
        wizard.get_by_label("Webhook 地址").fill("https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-loop")
        wizard.get_by_label("目标群会话 ID").fill("1000000000000000001")
        wizard_next(wizard)
        expect(wizard.locator("#wizard-error")).to_contain_text("源群与目标群不能是同一个群聊")
        expect(page.get_by_role("alert")).to_have_count(1)
        expect(page.locator("#config-toast")).to_be_hidden()
        assert path.read_bytes() == original

        wizard.get_by_role("button", name="选择已有目标别名").click()
        wizard.get_by_label("目标别名").select_option("hook")
        wizard_next(wizard)
        wizard.get_by_role("button", name="完成编辑").click()
        save_cold(page, 1)

    assert [customer["customer_id"] for customer in yaml.safe_load(path.read_bytes())["customers"]] == ["demo"]


def test_cold_console_single_route_and_copy_reuse_source_and_save_webhook(tmp_path, port, page):
    seed_rules(tmp_path)
    path = tmp_path / "rules.yaml"
    baseline = path.read_bytes()
    deployment = tmp_path / "deployment.yaml"
    original_deployment = deployment.read_bytes()
    db = tmp_path / "forwarder.db"
    first = "1000000000000000004"
    second = "1000000000000000005"
    stub_sidebar(page, {"profile": [(first, "源测试群呀"), (second, "备选测试群")]})
    with serve(tmp_path, port, cold=True) as (url, _):
        page.goto(url)
        expect(page.locator("#cold-state")).to_have_text("已停服 · 可编辑")
        expect(page.locator("#cold-advanced")).not_to_have_attribute("open", "")
        expect(page.get_by_role("button", name="保存并生效")).to_be_disabled()
        page.get_by_role("button", name="新建转发线路").click()
        wizard = page.get_by_role("dialog", name="新建转发线路")
        wizard.get_by_label("归属客户").select_option("demo")
        wizard_next(wizard)
        wizard.get_by_role("button", name="刷新群列表").click()
        first_choice = wizard.get_by_role("radio", name="源测试群呀 " + first)
        second_choice = wizard.get_by_role("radio", name="备选测试群 " + second)
        second_choice.check()
        first_choice.check()
        expect(second_choice).not_to_be_checked()
        wizard_next(wizard)
        wizard.get_by_label("目标别名").select_option("hook")
        expect(wizard.get_by_role("button", name="增加另一个目标")).to_have_count(0)
        expect(wizard.get_by_text("Webhook 仅支持纯文本")).to_be_visible()
        images = wizard.get_by_role("checkbox", name="转发图片")
        expect(images).to_be_disabled()
        expect(images).not_to_be_checked()
        wizard_next(wizard)
        wizard.get_by_label("包含关键词").fill("交付\n验收")
        wizard.get_by_role("button", name="添加线路").click()

        lines = page.locator(".cold-line")
        expect(lines).to_have_count(2)
        first_line = lines.filter(has_text="源测试群呀")
        expect(first_line.locator("strong")).to_have_text(["源测试群呀", "hook"])
        expect(first_line.locator(".endpoint-row .pill")).to_have_text(
            ["源群", "监听账号", "目标群", "发送账号", "Webhook"]
        )
        expect(first_line).not_to_contain_text(first)
        expect(first_line).not_to_contain_text("src_")
        expect(first_line).to_contain_text("包含 交付、验收 · 仅纯文本")
        expect(page.locator("#cold-dirty")).to_be_visible()
        assert path.read_bytes() == baseline
        save_cold(page, 1)

        applied = applied_rules(db)
        source = next(source for source in applied.sources if source.target_endpoint == first)
        assert source.source_id.startswith("src_") and source.auth_profile_path == "profile"
        assert any(rule.source_id == source.source_id and rule.include_keywords == ("交付", "验收")
                   and not rule.allow_image for rule in applied.rules)
        assert path.with_suffix(".yaml.bak").read_bytes() == baseline
        first_line.get_by_role("button", name="复制").click()
        expect(wizard.get_by_label("归属客户")).to_have_value("demo")
        wizard_next(wizard)
        expect(first_choice).to_be_checked()
        wizard_next(wizard)
        wizard.get_by_role("button", name="填写新 Webhook 地址").click()
        webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-destination"
        wizard.get_by_label("目标别名").fill("copy_hook")
        address = wizard.get_by_label("Webhook 地址")
        expect(address).to_have_attribute("type", "password")
        address.fill(webhook_url)
        wizard_next(wizard)
        expect(wizard.locator("#wizard-error")).to_contain_text("需要填写目标群会话 ID")
        wizard.get_by_role("radio", name="备选测试群 " + second).check()
        expect(wizard.get_by_label("目标群会话 ID")).to_have_value(second)
        wizard_next(wizard)
        wizard.get_by_label("规则名称（可选）").fill("制造交付提醒")
        expect(wizard.get_by_label("包含关键词")).to_have_value("交付\n验收")
        wizard.get_by_role("button", name="添加线路").click()
        assert deployment.read_bytes() == original_deployment
        save_cold(page, 2)
        data = yaml.safe_load(path.read_bytes())
        copies = [rule for rule in data["rules"] if rule["source_id"] == source.source_id]
        assert [len(rule["targets"]) for rule in copies] == [1, 1]
        assert [rule["targets"][0]["target_id"] for rule in copies] == ["hook", "copy_hook"]
        assert copies[1]["rule_name"] == "制造交付提醒"
        assert copies[1]["targets"][0]["target_name"] == "备选测试群"
        assert all(rule["allow_image"] is False and rule["include_keywords"] == ["交付", "验收"] for rule in copies)
        assert sum(row["target_endpoint"] == first for row in data["sources"]) == 1
        deployed = yaml.safe_load(deployment.read_bytes())
        assert any(hook["target_id"] == "copy_hook" and hook["webhook_url"] == webhook_url
                   for hook in deployed["webhooks"])
        assert {"sender_type": "FEISHU_WEBHOOK", "target_id": "copy_hook", "conversation_id": second} in (
            deployed["target_conversations"]
        )
        assert deployment.with_suffix(".yaml.bak").read_bytes() == original_deployment
        assert webhook_url not in page.request.get(url + "/api/config").text()

        dialogs = []
        page.on("dialog", lambda dialog: dialogs.append(dialog.message))
        first_line.first.get_by_role("button", name="删除").click()
        assert len(dialogs) == 1
        first_line.get_by_role("button", name="删除").click()
        assert len(dialogs) == 3
        assert "移除闲置采集源" in dialogs[-1]
        save_cold(page, 3)
        expect(lines).to_have_count(1)

        data = yaml.safe_load(path.read_bytes())
        assert all(row["target_endpoint"] != first for row in data["sources"])
        assert all(rule["source_id"] != source.source_id for rule in data["rules"])
        assert next(row for row in applied_rules(db).sources if row.source_id == source.source_id).status == "DISABLED"


@pytest.mark.parametrize("restart_mode", ["systemd", "docker"])
def test_cold_console_edits_to_one_real_destination_and_locks_an_open_wizard(
    tmp_path, port, page, restart_mode,
):
    seed_rules(tmp_path)
    deployment = tmp_path / "deployment.yaml"
    deployment.write_text(DEPLOYMENT + """
real_accounts:
  sender:
    user_data_dir: profile
    expected_account_id: "1000000000000000003"
feishu_profiles:
  profile:
    user_data_dir: profile
    customer_id: demo
""", encoding="utf-8")
    db = tmp_path / "forwarder.db"
    picked = "1000000000000000004"
    manual = "1000000000000000006"
    stub_sidebar(page, {"profile": [(picked, "真人接收群")]})
    with serve(tmp_path, port, cold=True, restart_mode=restart_mode) as (url, _):
        with file_lock(engine_lock(db)):
            page.goto(url)
            expect(page.locator("#cold-state")).to_have_text("运行中 · 只读锁定")
            command = "docker compose stop fwd" if restart_mode == "docker" else "sudo systemctl stop fwd"
            expect(page.locator("#cold-lock-hint")).to_contain_text(command)
            expect(page.get_by_role("button", name="保存并生效")).to_be_disabled()
            expect(page.get_by_role("button", name="新建转发线路")).to_be_disabled()
            expect(page.get_by_role("button", name="编辑")).to_be_disabled()
            expect(page.get_by_role("button", name="删除")).to_be_disabled()
            page.get_by_role("link", name="高级设置").click()
            page.locator("#maintenance > summary").click()
            page.get_by_text("客户、采集源与账号高级管理", exact=True).click()
            expect(page.get_by_role("switch", name="Fixture 客户启用")).to_be_disabled()

        page.get_by_role("button", name="重新读取配置").click()
        expect(page.locator("#cold-state")).to_have_text("已停服 · 可编辑")
        page.get_by_role("link", name="运行与规则").click()
        page.get_by_role("button", name="编辑").click()
        wizard = page.get_by_role("dialog", name="编辑线路")
        wizard_next(wizard)
        with file_lock(engine_lock(db)):
            expect(wizard.get_by_role("button", name="下一步")).to_be_disabled(timeout=8000)
            expect(wizard.get_by_label("采集账号 Profile 路径")).to_be_disabled()
        expect(wizard.get_by_role("button", name="下一步")).to_be_enabled(timeout=8000)
        wizard_next(wizard)
        wizard.get_by_role("button", name="真人小号代发").click()
        expect(wizard.get_by_role("checkbox", name="转发图片")).to_be_checked()
        wizard.get_by_label("真人发送账号 Profile").select_option("sender")
        wizard.get_by_role("button", name="刷新群列表").click()
        chat = wizard.get_by_role("radio", name="真人接收群 " + picked)
        manual_id = wizard.get_by_label("手动输入目标群 ID")
        chat.check()
        manual_id.fill(manual)
        expect(chat).not_to_be_checked()
        chat.check()
        expect(manual_id).to_have_value("")
        wizard.get_by_role("button", name="Webhook 机器人").click()
        wizard.get_by_role("button", name="填写新 Webhook 地址").click()
        wizard.get_by_role("radio", name="真人接收群 " + picked).check()
        webhook_id = wizard.get_by_label("目标群会话 ID")
        expect(webhook_id).to_have_value(picked)
        webhook_id.fill(manual)
        expect(webhook_id).to_have_value(manual)
        wizard.get_by_role("button", name="真人小号代发").click()
        wizard.get_by_label("真人发送账号 Profile").select_option("sender")
        wizard.get_by_role("button", name="刷新群列表").click()
        chat.check()
        wizard.get_by_role("checkbox", name="转发图片").check()
        wizard_next(wizard)
        marker = wizard.get_by_role("checkbox", name="编辑补发时加 [已编辑]")
        expect(marker).not_to_be_checked()
        marker.check()
        wizard.get_by_label("发言人白名单").fill("speaker")
        wizard.get_by_role("button", name="完成编辑").click()
        save_cold(page, 1)
        line = page.locator(".cold-line")
        expect(line).to_contain_text("真人接收群")
        expect(line).to_contain_text("图文")
        expect(line).to_contain_text("Fixture")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    applied = applied_rules(db)
    rule = applied.rules[0]
    assert len(applied.sources) == 1 and rule.rule_id == "forward" and rule.source_id == "s"
    assert rule.allow_image and rule.mark_edit_fallback and rule.speaker_whitelist == ("speaker",)
    assert [target.sender_account_id for target in rule.targets] == ["sender"]
    bindings = yaml.safe_load(deployment.read_bytes())["conversations"]
    assert {binding["conversation_id"] for binding in bindings} == {picked}



def test_empty_console_layout_optional_environment_and_rule_application(tmp_path, port, page):
    with serve(tmp_path, port, companion=False) as (url, _):
        res = page.goto(url)
        assert "script-src 'self'" in res.headers["content-security-policy"]
        assert "style-src 'self'" in res.headers["content-security-policy"]
        css = page.request.get(url + "/console.css").text().lower()
        assert not any(effect in css for effect in ("backdrop-filter", "gradient(", "text-shadow"))
        shadows = [rule.split("{")[0].strip() for rule in css.split("}") if "box-shadow" in rule]
        assert shadows == [".panel:not(#activity .panel)", ".primary-btn:enabled"]
        expect(page.get_by_role("button", name="新增规则")).to_be_visible()
        expect(page.get_by_role("button", name="重启服务", exact=True)).to_be_disabled()
        expect(page.locator("#notifications")).to_be_hidden()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("style, script:not([src]), [style]").count() == 0
        assert not page.evaluate(
            "Array.from(document.querySelectorAll('*')).some(el => "
            "el.getAttributeNames().some(name => name.startsWith('on')))"
        )
        page.get_by_role("link", name="高级设置").click()
        expect(page.locator("#maintenance")).not_to_have_attribute("open", "")
        expect(page.locator("#notifications")).to_be_visible()
        page.locator("#maintenance > summary").click()
        expect(page.get_by_text("告警全空时仅记本地日志", exact=False)).to_be_visible()
        memory = field(page, "env.FEISHU_MEMORY_LIMIT_BYTES")
        memory.fill("bad")
        page.locator("#maintenance").get_by_role("button", name="保存环境配置").click()
        expect(memory).to_be_focused()
        expect(memory).to_have_attribute("aria-invalid", "true")
        assert not (tmp_path / ".env").exists()
        memory.fill("800000000")
        page.get_by_role("link", name="运行与规则").click()
        expect(page.locator("#config-status")).to_contain_text("环境")
        expect(page.locator("#config-apply")).to_be_disabled()
        page.get_by_role("link", name="高级设置").click()
        expect(memory).to_have_value("800000000")
        page.locator("#maintenance").get_by_role("button", name="保存环境配置").click()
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
        expect(page.locator("#overview")).to_be_hidden()
        page.get_by_role("link", name="运行记录").click()
        expect(page.locator("#overview")).to_be_visible()
        page.get_by_role("link", name="查看日志").click()
        expect(page.locator("#journal")).to_be_visible()
        expect(page.locator("#tab-journal")).to_have_attribute("aria-selected", "true")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("cold", [False, True], ids=["standalone", "cold"])
def test_config_reload_reports_one_error_and_recovers(tmp_path, port, page, cold):
    seed_rules(tmp_path)
    with serve(tmp_path, port, cold=cold) as (url, _):
        page.goto(url)
        if cold:
            page.get_by_role("link", name="高级设置").click()
            page.locator("#maintenance > summary").click()
            page.get_by_text("客户、采集源与账号高级管理", exact=True).click()
        reload_button = page.locator("#config-reload")
        expect(reload_button).to_be_enabled()
        page.route("**/api/config", lambda route: route.fulfill(
            status=503, json={"error": "暂时无法读取配置"},
        ))
        reload_button.click()

        alert = page.locator("#config-error")
        toast = page.locator("#config-toast")
        expect(page.get_by_role("alert")).to_have_count(1)
        expect(alert if cold else toast).to_contain_text("暂时无法读取配置")
        expect(toast if cold else alert).to_be_hidden()
        if not cold:
            expect(toast).to_have_class("config-toast is-error")

        page.unroute("**/api/config")
        reload_button.click()
        expect(toast).to_contain_text("已重新读取磁盘配置")
        expect(toast).to_have_attribute("role", "status")
        expect(toast).to_have_class("config-toast")


def test_rule_list_uses_persisted_names_and_id_fallback(tmp_path, port, page):
    seed_rules(tmp_path)
    path = tmp_path / "rules.yaml"
    fixture = yaml.safe_load(path.read_bytes())
    source = fixture["sources"][0]
    source.update(source_id="src_fixture", source_name="生产通知群")
    rule = fixture["rules"][0]
    rule.update(rule_id="rule_fixture", source_id="src_fixture", rule_name="生产日报")
    rule["targets"][0].update(target_id="target_fixture", target_name="客户通知群", sender_account_id="ops")
    fallback = yaml.safe_load(yaml.safe_dump(rule))
    fallback.update(rule_id="rule_fallback", rule_name="")
    fallback["targets"][0]["target_name"] = ""
    fixture["rules"].append(fallback)
    path.write_text(yaml.safe_dump(fixture), encoding="utf-8")
    with serve(tmp_path, port) as (url, _):
        page.goto(url)
        summaries = page.locator(".rule-summary")
        expect(summaries.nth(0).locator("strong")).to_have_text("生产日报")
        expect(summaries.nth(0)).to_contain_text("生产通知群 → 客户通知群")
        expect(summaries.nth(0)).to_contain_text("Fixture · 收 profile · 发 ops")
        expect(summaries.nth(1).locator("strong")).to_have_text("生产通知群 → target_fixture")
        search = page.get_by_role("searchbox", name="搜索转发规则")
        search.fill("客户通知群")
        expect(summaries.nth(0)).to_be_visible()
        expect(summaries.nth(1)).to_be_hidden()
        search.clear()
        page.get_by_text("客户与采集源", exact=True).click()
        field(page, "sources.0.source_name").fill("")
        field(page, "sources.0.source_name").blur()
        expect(summaries.nth(1).locator("strong")).to_have_text("src_fixture → target_fixture")


def test_running_console_filters_same_chat_and_keeps_conflict_off_disk(tmp_path, port, page):
    seed_rules(tmp_path)
    path = tmp_path / "rules.yaml"
    rules = yaml.safe_load(path.read_bytes())
    source = rules["sources"][0]
    rules["sources"].append({**source, "source_id": "receiver-source",
                             "target_endpoint": "1000000000000000002"})
    path.write_text(yaml.safe_dump(rules), encoding="utf-8")
    deployment = tmp_path / "deployment.yaml"
    bindings = yaml.safe_load(deployment.read_bytes())
    bindings["target_conversations"].append(
        {"sender_type": "FEISHU_WEBHOOK", "target_id": "self_hook", "conversation_id": source["target_endpoint"]}
    )
    deployment.write_text(yaml.safe_dump(bindings), encoding="utf-8")
    original = path.read_bytes()
    requests = []
    page.on("request", lambda req: requests.append(req) if req.url.endswith("/api/config/rules") else None)
    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url + "/#advanced")
        page.locator("#maintenance > summary").click()
        expect(page.locator("#advanced-rules")).to_be_visible()
        page.locator(".rule-item summary").first.click()
        target = field(page, "rules.0.targets.0.target_id")
        target_list = page.locator("#" + target.get_attribute("list"))
        expect(target_list.locator('option[value="self_hook"]')).to_have_count(0)
        expect(field(page, "rules.0.source_id").locator('option[value="receiver-source"]')).to_have_attribute(
            "disabled", ""
        )
        target.fill("self_hook")
        page.get_by_role("button", name="保存规则", exact=True).click()
        expect(page.locator("#config-error")).to_contain_text("源群与目标群不能是同一个群聊")
        assert not requests
        assert path.read_bytes() == original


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
        page.get_by_role("link", name="高级设置").click()
        page.locator("#maintenance > summary").click()
        expect(page.locator("#advanced-rules")).to_be_visible()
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


def test_running_console_starts_empty_and_hot_applies_first_configuration(tmp_path, port, page):
    (tmp_path / "rules.yaml").write_text("customers: []\nsources: []\nrules: []\n", encoding="utf-8")
    (tmp_path / "deployment.yaml").write_text("{}\n", encoding="utf-8")
    with serve(tmp_path, port, companion=True, restart_mode="docker") as (url, process):
        page.goto(url)
        expect(page.locator("#cold-state")).to_have_text("待机就绪")
        expect(page.locator("#service-state")).to_have_text("待机")
        expect(page.locator("#apply-step")).to_be_hidden()
        expect(page.get_by_role("link", name="运行记录")).to_be_visible()
        expect(page.get_by_role("button", name="扫码登录新账号")).to_be_enabled()
        expect(page.locator("#customer-new")).to_be_hidden()
        expect(page.locator("#cold-new")).to_be_disabled()
        expect(page.locator("#line-progress")).to_have_text("请先完成第 1 步扫码登录")
        expect(page.locator("#cold-new")).to_have_css("background-color", "rgb(229, 231, 235)")
        expect(page.locator("#cold-new")).to_have_css("cursor", "not-allowed")
        expect(page.locator("#cold-new")).to_have_css("box-shadow", "none")
        expect(page.locator("#apply-step #cold-save")).to_be_disabled()
        page.route("**/api/config/profile-login", lambda route: route.fulfill(status=400, json={"error": "offline"}))
        with page.expect_request("**/api/config/profile-login") as request:
            page.locator("#cold-login").click()
        assert request.value.post_data_json == {}
        for name in ("customer", "customer-name", "name", "home"):
            expect(page.locator("#profile-login-" + name)).to_be_hidden()
        page.locator("#profile-login-close").click()
        initial = page.request.get(url + "/api/config").json()
        data = initial["rules"]["data"]
        data["customers"].append({"customer_id": "first", "customer_name": "启动测试客户", "status": "ENABLED"})
        result = page.request.post(
            url + "/api/config/save-apply", headers={"X-Console-Token": initial["token"]},
            data={"data": data, "revisions": {key: initial[key]["revision"] for key in ("rules", "env", "deployment")},
                  "webhooks": []},
        )
        assert result.ok and result.json()["version"] == 1
        db = tmp_path / "forwarder.db"
        assert [row.customer_name for row in applied_rules(db).customers] == ["启动测试客户"]
        config = page.request.get(url + "/api/config").json()
        response = page.request.post(
            url + "/api/config/save-apply", headers={"X-Console-Token": config["token"]},
            data={
                "data": config["rules"]["data"],
                "revisions": {name: config[name]["revision"] for name in ("rules", "env", "deployment")},
                "webhooks": [{"target_id": "synthetic", "conversation_id": "1000000000000000001",
                              "webhook_url": "https://example.test/private-fixture-hook-address"}],
            },
        )
        assert response.ok and response.json()["version"] == 2
        updated = page.request.get(url + "/api/config").json()
        assert updated["token"] == config["token"] and process.poll() is None
        assert "synthetic" in (tmp_path / "deployment.yaml").read_text(encoding="utf-8")


def test_running_console_account_refresh_reports_count_and_searches_conversation_id(tmp_path, port, page):
    seed_rules(tmp_path)
    stub_sidebar(page, {"profile": [("1000000000000000001", "已核验源群"), ("1000000000000000002", "已核验目标群")]})
    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url)
        card = page.locator(".customer-profile").filter(has_text="profile")
        card.get_by_role("button", name="刷新会话列表").click()
        expect(card).to_contain_text("2 个可核验会话")
        expect(card.get_by_text("查看会话")).to_be_visible()
        expect(card.get_by_role("searchbox")).to_be_visible()
        card.get_by_role("searchbox").fill("1000000000000000002")
        result = card.get_by_role("listitem")
        expect(result).to_have_count(1)
        expect(result.locator("strong")).to_have_text("已核验目标群")
        expect(result.locator(".chat-id")).to_have_text("1000000000000000002")
        expect(result.locator(".chat-kind")).to_have_text("未判型")
        expect(page.locator("#login-step")).to_have_text("已登录")
        expect(page.locator("#customer-profiles h3")).to_have_count(0)
        page.locator("#cold-new").click()
        expect(page.locator("#wizard-back")).to_be_hidden()
        expect(page.locator("#wizard-steps [aria-current]")).to_have_text("从哪收")
        page.locator("#wizard-close").click()
        page.locator(".cold-line-actions").get_by_role("button", name="删除").click()
        expect(page.locator("#apply-step #cold-dirty")).to_be_visible()
        page.locator("#apply-step #cold-save").click()
        expect(page.locator("#config-toast")).to_contain_text("规则库版本")
        expect(page.locator("#cold-dirty")).to_be_hidden()
        expect(page.locator("#apply-step #cold-save")).to_be_disabled()


def test_companion_preserves_explicit_management_for_multiple_owners(tmp_path, port, page):
    # Profile discovery also scans the config directory's siblings.
    tmp_path = tmp_path / "config"
    tmp_path.mkdir()
    seed_rules(tmp_path)
    rules = yaml.safe_load((tmp_path / "rules.yaml").read_bytes())
    rules["customers"].append({"customer_id": "other", "customer_name": "第二客户", "status": "ENABLED"})
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    deployment = yaml.safe_load((tmp_path / "deployment.yaml").read_bytes())
    deployment["feishu_profiles"] = {"other": {"customer_id": "other", "user_data_dir": "other"}}
    (tmp_path / "deployment.yaml").write_text(yaml.safe_dump(deployment), encoding="utf-8")
    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url)
        expect(page.locator("#customer-new")).to_be_enabled()
        expect(page.locator("#customer-profiles h3")).to_have_text(["Fixture", "第二客户"])
        page.locator("#cold-login").click()
        expect(page.locator("#profile-login-customer")).to_be_visible()
        expect(page.locator("#profile-login-name")).to_be_visible()


def test_typed_chat_filters_and_pinned_controls(tmp_path, port, page):
    root = tmp_path / "config"
    root.mkdir()
    seed_rules(root)
    (root / "rules.yaml").write_text(
        "customers: [{customer_id: demo, customer_name: Fixture, status: ENABLED}]\nsources: []\nrules: []\n",
        encoding="utf-8",
    )
    deployment = yaml.safe_load(DEPLOYMENT)
    deployment["feishu_profiles"] = {"source": {"customer_id": "demo", "user_data_dir": "profile"}}
    (root / "deployment.yaml").write_text(yaml.safe_dump(deployment), encoding="utf-8")
    kinds = ["group", "topic", "bot", "direct", "unknown"]
    chats = [(str(1000000000000000100 + i), f"测试会话 {i}") for i in range(30)]
    stub_sidebar(page, {"profile": chats}, {key: kinds[i % 5] for i, (key, _) in enumerate(chats)})
    page.set_viewport_size({"width": 390, "height": 520})
    with serve(root, port, companion=True) as (url, _):
        page.goto(url)
        page.locator(".customer-profile").get_by_role("button", name="刷新会话列表").click()
        expect(page.get_by_text("查看会话")).to_be_visible()
        expect(page.locator(".account-chat-list .chat-kind")).to_have_count(30)
        create = page.locator("#cold-new")
        expect(create).to_have_css("color", "rgb(255, 255, 255)")
        expect(create).to_have_css("background-color", "rgb(37, 99, 235)")
        expect(create).to_have_css("font-weight", "600")
        expect(create).not_to_have_css("box-shadow", "none")
        create.hover()
        expect(create).to_have_css("background-color", "rgb(29, 78, 216)")
        expect(create).to_have_css("color", "rgb(255, 255, 255)")
        create.click()
        wizard = page.locator("#cold-wizard")
        expect(wizard.get_by_label("手动输入源群 ID")).to_have_count(0)
        expect(wizard.locator(".chat-choice:visible")).to_have_count(30)
        filters = wizard.get_by_role("group", name="会话类型")
        for label, kind in zip(["群聊", "讨论组", "机器人", "单聊"], kinds, strict=False):
            filters.get_by_role("button", name=label, exact=True).click()
            expect(wizard.get_by_role("radio")).to_have_count(6)
            expect(wizard.locator(f".chat-choice:visible [data-kind={kind}]")).to_have_count(6)
        filters.get_by_role("button", name="全部").click()
        expect(wizard.get_by_role("radio")).to_have_count(30)
        filters.get_by_role("button", name="群聊").click()
        wizard.get_by_role("searchbox").fill(chats[5][0])
        expect(wizard.get_by_role("radio")).to_have_count(1)
        wizard.get_by_role("radio").check()
        wizard_next(wizard)
        wizard.get_by_role("button", name="真人小号代发").click()
        filters.get_by_role("button", name="机器人").click()
        expect(wizard.get_by_role("radio")).to_have_count(6)
        selected = wizard.get_by_role("radio").first
        selected.check()
        filters.get_by_role("button", name="全部").click()
        expect(wizard.locator("input:checked[type=radio]")).to_have_value(chats[2][0])
        expect(wizard.locator(f'input[value="{chats[5][0]}"]')).to_be_disabled()
        scroll = wizard.locator("#wizard-fields")
        pinned = [wizard.locator(selector) for selector in [".wizard-head", "#wizard-steps", ".wizard-foot"]]
        scroll.evaluate("el => el.scrollTop = 0")
        before = [node.bounding_box() for node in pinned]
        assert scroll.evaluate("el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0; }")
        assert before == [node.bounding_box() for node in pinned]
        assert wizard.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")
        for node in pinned:
            expect(node).to_be_in_viewport(ratio=1)


def test_companion_login_wait_timer_qr_and_cancel(tmp_path, port, page):
    (tmp_path / "rules.yaml").write_text("customers: []\nsources: []\nrules: []\n", encoding="utf-8")
    (tmp_path / "deployment.yaml").write_text("{}\n", encoding="utf-8")
    pending = []
    page.route("**/api/config/profile-login", lambda route: pending.append(route))
    pixel = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    states = [{"state": "starting"}]
    page.route("**/api/config/profile-login/status", lambda route: route.fulfill(
        json=states.pop() if states else {"state": "qr_ready", "qr": pixel},
    ))
    page.route("**/api/config/profile-login/cancel", lambda route: route.fulfill(json={}))
    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url)
        page.locator("#cold-login").click()
        progress = page.locator("#login-progress")
        expect(progress).to_contain_text("正在启动无头浏览器")
        expect(progress.locator(".spinner")).to_have_css("animation-name", "rotate-ring")
        expect(progress).to_contain_text("已等待 1s")
        pending.pop().fulfill(json={"job": "fixture"})
        expect(progress).to_contain_text("正在加载飞书登录页")
        expect(progress).to_contain_text("等待手机飞书扫码确认")
        expect(progress.locator("img")).to_be_visible()
        expect(progress.locator(".spinner")).to_be_hidden()
        with page.expect_request("**/api/config/profile-login/cancel"):
            page.locator("#profile-login-close").click()
        expect(progress).to_be_hidden()
        expect(page.locator("#login-elapsed")).to_be_hidden()


@pytest.mark.parametrize("verification", ["existing", "automatic", "source_retry"])
def test_same_profile_collection_and_real_delivery(tmp_path, port, page, verification):
    initially_verified = verification == "existing"
    seed_rules(tmp_path)  # Disabled source keeps the real daemon offline even after saving.
    if not initially_verified:
        verify_profile_fixture(tmp_path / "profile", None)
    pending = []
    page.route("**/api/config/chats", lambda route: pending.append(route))
    chats = [
        {"chat_id": "1000000000000000001", "name": "采集群", "chat_type": "group"},
        {"chat_id": "1000000000000000004", "name": "代发群", "chat_type": "group"},
    ]

    def complete(verified):
        assert len(pending) == 1
        request = pending.pop()
        assert request.request.post_data_json == {"profile": "profile", "customer_id": "demo"}
        request.fulfill(json={"scope": "visible", "chats": chats, "sender_verified": verified,
                              "refreshed_at_ms": 1765000000000, "chat_count": 2})

    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url)
        card = page.locator(".customer-profile")
        card.get_by_role("button", name="刷新会话列表").click()
        expect(card.get_by_role("button", name="正在读取会话…")).to_be_disabled()
        expect(card.locator(".chat-skeleton span")).to_have_count(3)
        complete(initially_verified)
        expect(card.get_by_role("listitem")).to_have_count(2)
        page.locator("#cold-new").click()
        wizard = page.locator("#cold-wizard")
        wizard.get_by_role("radio", name="采集群").check()
        wizard_next(wizard)
        wizard.get_by_role("button", name="真人小号代发").click()
        if not initially_verified:
            expect(wizard).to_contain_text("正在读取会话与校验账号身份，请稍候")
            expect(wizard.locator("#wizard-next")).to_be_disabled()
            expect(wizard.locator("#wizard-error")).to_be_hidden()
            if verification == "source_retry":
                complete(False)
                expect(wizard).to_contain_text("暂未获取发送身份")
                expect(wizard.locator("#wizard-next")).to_be_disabled()
                wizard.locator("#wizard-back").click()
                wizard.get_by_role("button", name="刷新群列表").click()
                expect(wizard.locator(".chat-skeleton")).to_be_visible()
            verify_profile_fixture(tmp_path / "profile")
            complete(True)
            if verification == "source_retry":
                wizard_next(wizard)
        expect(wizard.locator("#wizard-next")).to_be_enabled()
        expect(wizard.get_by_label("真人发送账号 Profile")).to_have_value("profile:profile")
        wizard.get_by_role("radio", name="代发群").check()
        wizard_next(wizard)
        expect(wizard.locator("#wizard-steps [aria-current]")).to_have_text("过滤规则")
        wizard.get_by_role("button", name="添加线路").click()
        page.locator("#cold-save").click()
        expect(page.locator("#config-toast")).to_contain_text("保存并热重载成功 · 已生效 0 条转发线路", timeout=15000)
        assert not pending
    deployment = yaml.safe_load((tmp_path / "deployment.yaml").read_text(encoding="utf-8"))
    rule = yaml.safe_load((tmp_path / "rules.yaml").read_text(encoding="utf-8"))["rules"][-1]
    alias = rule["targets"][0]["sender_account_id"]
    assert rule["source_id"] == "s" and rule["targets"][0]["sender_type"] == "FEISHU_REAL_ACCOUNT"
    assert deployment["real_accounts"][alias] == {
        "user_data_dir": "profile", "expected_account_id": "1000000000000000003",
    }
    assert deployment["conversations"][0]["conversation_id"] == chats[1]["chat_id"]


def test_hot_save_progress_failure_retry_and_receipt(tmp_path, port, page):
    seed_rules(tmp_path)
    pending = []
    page.route("**/api/config/save-apply", lambda route: pending.append(route))
    with serve(tmp_path, port, companion=True) as (url, _):
        page.goto(url)
        page.locator(".cold-line-actions").get_by_role("button", name="删除").click()
        save = page.locator("#cold-save")
        toast = page.locator("#config-toast")
        progress = page.locator("#apply-progress")
        save.click()
        expect(save).to_be_disabled()
        expect(save).to_have_text("正在保存并热重载…")
        expect(save.locator(".spinner")).to_be_visible()
        save.evaluate("button => button.click()")
        assert len(pending) == 1
        pending.pop().fulfill(status=422, json={"error": "账号绑定已变化，请重新选择。"})
        expect(toast).to_contain_text("保存并热重载失败 · 账号绑定已变化")
        expect(toast).to_have_css("background-color", "rgb(254, 226, 226)")
        expect(progress).not_to_contain_text("已热重载生效")
        expect(save).to_be_enabled()
        save.click()
        expect(toast).to_be_hidden()
        expect(save).to_be_disabled()
        pending.pop().continue_()
        expect(toast).to_contain_text("保存并热重载成功 · 已生效 0 条转发线路")
        expect(toast).to_have_css("position", "fixed")
        expect(toast).to_have_css("background-color", "rgb(220, 252, 231)")
        expect(toast).to_be_in_viewport(ratio=1)
        expect(progress).to_have_text(re.compile(r"已保存 · \d{2}:\d{2}:\d{2} 已热重载生效"))
        expect(save).to_be_disabled()
        expect(page.locator("#apply-step")).to_be_hidden()
        expect(save.locator(".spinner")).to_have_count(0)


def test_console_navigation_and_generated_references(tmp_path, port, page):
    seed_rules(tmp_path)
    key = "11a20652-703d-400e-875a-35f1582ca6bc"
    with serve(tmp_path, port, companion=True) as (url, _):
        config = page.request.get(url + "/api/config").json()
        data = config["rules"]["data"]
        source, rule = data["sources"][0], data["rules"][0]
        source.update(source_id="src_" + key, source_name="订单通知", status="ENABLED")
        rule.update(rule_id="rule_" + key, source_id=source["source_id"], status="ENABLED")
        target = rule["targets"][0]
        target.update(target_id="target_" + key, target_name="交付跟进", sender_type="FEISHU_REAL_ACCOUNT",
                      sender_account_id="profile-demo-" + key)
        config["deployment"]["data"].update(
            real_accounts={target["sender_account_id"]: {"user_data_dir": "profile"}},
            conversations=[{**target, "conversation_id": "1000000000000000002"}],
        )
        page.route("**/api/config", lambda route: route.fulfill(json=config))
        page.route("**/api/config/save-apply", lambda route: route.fulfill(status=422, json={"error": "模拟失败"}))
        page.goto(url)
        expect(page.locator(".cold-line strong")).to_have_text(["订单通知", "交付跟进"])
        expect(page.locator(".cold-line")).to_contain_text("真人小号")
        expect(page.locator(".cold-line")).not_to_contain_text(key)
        for selector in ("#engineering", "#overview", "#cold-advanced", "#apply-step"):
            expect(page.locator(selector)).to_be_hidden()
        page.get_by_role("link", name="运行记录").click()
        expect(page.locator("#overview .metrics dt")).to_have_count(5)
        assert page.locator("#overview").bounding_box()["y"] < page.locator("#activity").bounding_box()["y"]
        page.get_by_role("link", name="高级设置").click()
        expect(page.locator("#engineering")).to_contain_text("伴随运行")
        expect(page.locator("#engineering")).to_contain_text("SQLite 可读")
        expect(page.locator("#engineering")).to_contain_text("配置版本")
        expect(page.locator("#engineering button")).to_have_count(0)
        expect(page.locator(".mast")).not_to_contain_text("SQLite")
        expect(page.locator("#channels")).to_be_visible()
        expect(page.locator("#notifications")).to_be_visible()
        page.locator("#maintenance > summary").click()
        page.locator("#cold-advanced summary").click()
        for section in ("deployment-fields", "runtime-fields", "advanced-rules"):
            expect(page.locator("#" + section)).to_be_visible()
            if section == "advanced-rules":
                page.locator(".rule-item > summary").click()
                page.locator(".entity-group > summary").click()
                expect(field(page, "rules.0.source_id")).to_have_value(source["source_id"])
            assert key not in page.locator("body").inner_text()
            assert key not in page.locator("input:visible, textarea:visible").evaluate_all(
                "els => els.map(el => el.value).join(' ')"
            )
        page.get_by_role("link", name="运行与规则").click()
        page.locator(".cold-line").get_by_role("switch").click()
        expect(page.locator("#apply-step")).to_be_in_viewport(ratio=1)
        with page.expect_request("**/api/config/save-apply") as request:
            page.locator("#cold-save").click()
        sent = request.value.post_data_json["data"]["rules"][0]
        assert sent == {**rule, "status": "DISABLED"}
        expect(page.locator("#cold-save")).to_be_enabled()


def test_activity_filters_copy_and_health(tmp_path, port, page):
    seed_rules(tmp_path)
    with serve(tmp_path, port) as (url, _):
        snapshot = page.request.get(url + "/api/snapshot").json()
        snapshot["overview"].update(database="ready", failed_today=1, routes_total=1)
        for path in snapshot["doctor"]["paths"].values():
            path.update(exists=True, readable=True, writable=True)
        key = "src_12345678-aaaa-bbbb-cccc-000000000000"
        snapshot["deliveries"] = [
            dict(source=key, target="通知群", channel="FEISHU_WEBHOOK", status=status,
                 at_ms=1765000000000, elapsed_ms=elapsed, error_reason=reason, sync=None, sync_pending=False)
            for status, elapsed, reason in [
                ("SUCCESS", 1240, ""), ("RETRY_WAIT", None, "retryable: 网络超时"),
                ("DEAD_LETTER", None, "rejected: 无发送权限"),
            ]
        ]
        snapshot["logs"] = {"state": "ready", "invalid": 0, "items": [
            dict(level=level, logger="dispatcher", event=level + " " + key, timestamp=None)
            for level in ["info", "warning", "error", "critical"]
        ]}
        snapshot["alerts"] = {"total": 1, "items": [
            dict(category="DEAD_LETTER", message="投递失败", at_ms=1765000000000)
        ]}
        page.route("**/api/snapshot", lambda route: route.fulfill(json=snapshot))
        page.add_init_script("navigator.clipboard.writeText = async text => {window.copied = text}")
        page.goto(url + "/#activity")
        page.locator("#auto").uncheck()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.get_by_role("tab")).to_have_count(4)
        expect(page.locator("#tab-deliveries")).to_have_attribute("aria-selected", "true")
        deliveries = page.locator("#delivery-rows")
        expect(deliveries).to_contain_text("1.24 秒")
        expect(deliveries).not_to_contain_text(key)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert deliveries.locator("tr").first.evaluate("row => getComputedStyle(row).display") == "grid"
        expect(page.locator("#failed-total")).to_have_class("bad-ink")
        expect(page.locator("#issues")).to_have_text("1")
        page.locator("#delivery-filter").select_option("failed")
        expect(deliveries.locator("tr")).to_have_count(2)
        page.locator("#delivery-search").fill("权限")
        expect(deliveries.locator("tr")).to_have_count(1)
        expect(deliveries).to_contain_text("死信")
        expect(deliveries).to_contain_text("投递被拒绝")
        page.locator("#tab-deliveries").press("ArrowRight")
        page.locator("#log-level").select_option("warning")
        expect(page.locator("#log-rows li")).to_have_count(3)
        page.locator("#log-search").fill("ERROR")
        page.locator("#copy-logs").click()
        copied = page.evaluate("window.copied")
        assert "ERROR" in copied and "dispatcher" in copied and "WARN" not in copied and key not in copied
        assert "monospace" in page.locator("#log-rows").evaluate("el => getComputedStyle(el).fontFamily")
        page.locator("#tab-sessions").click()
        expect(page.locator("#applied")).to_be_visible()
        page.locator("#tab-alerts").click()
        expect(page.locator("#alert-rows")).to_contain_text("投递失败")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        snapshot["alerts"] = {"total": 0, "items": []}
        snapshot["overview"]["failed_today"] = 0
        snapshot["doctor"]["paths"]["logs"]["readable"] = False
        page.locator("#refresh").click()
        expect(page.locator("#issues")).to_have_text("!")
        expect(page.locator("#health")).to_contain_text("需检查")
        snapshot["doctor"]["paths"]["logs"]["readable"] = True
        page.locator("#refresh").click()
        expect(page.locator("#issues")).to_be_hidden()
        expect(page.locator("#health")).to_contain_text("环境正常")
        expect(page.locator("#failed-total")).not_to_have_class("bad-ink")
        expect(page.locator("#alert-total")).not_to_have_class("bad-ink")


def test_advanced_preserves_other_file_drafts(tmp_path, port, page):
    seed_rules(tmp_path)
    with serve(tmp_path, port) as (url, _):
        page.goto(url + "/#advanced")
        expect(page.locator("#maintenance")).not_to_have_attribute("open", "")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(field(page, "env.FEISHU_MEMORY_LIMIT_BYTES")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(field(page, "webhooks.0.webhook_url")).to_have_value("")
        field(page, "env.ADMIN_FEISHU_WEBHOOK_URL").fill("https://example.invalid/alerts")
        page.get_by_role("button", name="添加Webhook 绑定").click()
        field(page, "webhooks.1.target_id").fill("news")
        field(page, "webhooks.1.webhook_url").fill("https://example.invalid/news")
        with page.expect_request("**/api/config/deployment") as request:
            page.get_by_role("button", name="保存部署配置").click()
        assert request.value.post_data_json["data"]["webhooks"][1]["target_id"] == "news"
        expect(page.locator("#config-toast")).to_contain_text("配置已保存")
        expect(field(page, "env.ADMIN_FEISHU_WEBHOOK_URL")).to_have_value("https://example.invalid/alerts")
        expect(page.get_by_role("button", name="保存环境配置")).to_be_enabled()
        expect(page.get_by_role("button", name="保存部署配置")).to_be_disabled()
        assert "ADMIN_FEISHU_WEBHOOK_URL" not in (tmp_path / ".env").read_text(encoding="utf-8")
        page.locator("#maintenance > summary").click()
        expect(field(page, "env.FEISHU_MEMORY_LIMIT_BYTES")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
