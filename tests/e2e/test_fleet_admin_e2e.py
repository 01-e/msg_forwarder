"""Browser acceptance with real loopback HTTP, disposable files and simulated containers."""

import socket
from contextlib import ExitStack
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from fwd.adapters.fleet_files import FleetFiles
from fwd.adapters.local_console import FleetRoutes, start_console
from fwd.application.fleet import ROUTES, Fleet
from fwd.cli.main import _console_snapshot
from fwd.ports.fleet import Instance, Inventory


class Engine:
    def __init__(self):
        self.live = {}
        self.offline = False

    def inventory(self, clients, *, metrics=True):
        if self.offline:
            raise OSError()
        return Inventory(
            set(self.live),
            set(),
            {
                c["CLIENT_NAME"]: self.live.get(c["CLIENT_NAME"], Instance())
                for c in clients
            },
        )

    def prepare(self, image):
        return "demo"

    def execute(self, item, action):
        name = item["CLIENT_NAME"]
        if action == "delete":
            self.live.pop(name, None)
        else:
            active = action != "stop"
            self.live[name] = Instance(
                name,
                "running" if active else "exited",
                item["FWD_IMAGE"],
                "demo",
                "318 MiB" if active else "",
                active,
            )

    def empty(self, item, image_id):
        assert not self.live and image_id == "demo"


def test_fleet_browser(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    engine = Engine()
    service = Fleet(FleetFiles(tmp_path), engine)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    service.origin = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("FWD_FLEET_EMBED_PORT", str(port))
    allowed = {service.origin + "/"}
    errors = []
    try:
        with (
            start_console("127.0.0.1", port, FleetRoutes(service, ROUTES)),
            ExitStack() as consoles,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(
                channel=None
                if Path(pw.chromium.executable_path).is_file()
                else "chrome",
                args=["--disable-background-networking", "--no-proxy-server"],
            )
            page = browser.new_page(locale="zh-CN")
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route(
                "**/*",
                lambda r: (
                    r.continue_()
                    if r.request.url.startswith(tuple(allowed))
                    else r.abort()
                ),
            )
            page.set_default_timeout(20000)
            page.goto(service.origin)

            def click(selector):
                page.locator(selector).click()

            def finish(phrase):
                expect(page.locator("#notice")).to_contain_text(phrase, timeout=20000)

            expect(page.locator("#empty")).to_be_visible()
            expect(page.locator("#stateTitle")).to_have_text("尚未添加客户")
            expect(page.locator("iframe")).to_have_count(0)
            click("#guide")
            click("#accept")
            for i, label in enumerate(["张三商贸", "Blue River"]):
                if i:
                    click("#settings")
                    page.fill("#image", "registry.example.invalid/team/fwd:v2")
                    click("#accept")
                    finish("默认镜像已保存")
                    page.reload()
                    click("#settings")
                    expect(page.locator("#image")).to_have_value(
                        "registry.example.invalid/team/fwd:v2"
                    )
                    click("#cancel")
                click("#add")
                page.fill("#name", label)
                click("#accept")
                finish("转发总台已就绪")
            cards = page.locator("article")
            expect(cards).to_have_count(2)
            a = cards.filter(has_text="张三商贸")
            b = cards.filter(has_text="Blue River")
            a.locator("button").click()
            expect(page.locator("#version")).to_have_text("msg-forwarder:local")
            assert a.locator(".port").inner_text() != b.locator(".port").inner_text()
            assert (
                page.locator("#open").get_attribute("href")
                == f"http://127.0.0.1:{a.locator('.port').inner_text()}/"
            )

            customer_port = int(a.locator(".port").inner_text())
            allowed.add(f"http://127.0.0.1:{customer_port}/")
            consoles.enter_context(start_console(
                "127.0.0.1", customer_port, _console_snapshot(tmp_path / "test.db", {})
            ))
            b.locator("button").click()
            a.locator("button").click()
            expect(page.locator("#console")).to_be_visible()
            expect(page.locator("iframe")).to_have_count(1)
            expect(page.locator("#open")).to_have_attribute("target", "_blank")
            child = page.frame_locator("#console")
            expect(child.locator(".mast h1")).to_be_hidden()
            child.get_by_role("link", name="运行记录").click()
            with page.expect_response("**/api/fleet"):
                click("#refresh")
            page.fill("#search", str(customer_port))
            expect(cards).to_have_count(1)
            expect(child.locator("#activity")).to_be_visible()
            page.fill("#search", "")

            def action(card, kind):
                card.locator("button").click()
                click(f'[data-action="{kind}"]')

            action(a, "toggle")
            click("#accept")
            finish("已停止")
            assert not page.locator("#open").get_attribute("href")
            expect(page.locator("iframe")).to_have_count(0)
            expect(page.locator("#stateTitle")).to_have_text("实例已停止")
            for width in [1440, 1024, 820, 768, 390, 320]:
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
            click('[data-filter="off"]')
            expect(cards).to_have_count(1)
            click('[data-filter="all"]')
            item = engine.live.pop("fwd-client-blue-river")
            click("#refresh")
            b.locator("button").click()
            expect(page.locator("#stateTitle")).to_have_text("实例尚未创建")
            expect(page.locator("iframe")).to_have_count(0)
            expect(page.locator("#next")).to_have_text("创建并启动")
            engine.live["fwd-client-blue-river"] = item
            action(a, "toggle")
            click("#accept")
            finish("总台已就绪")
            action(a, "restart")
            click("#accept")
            finish("重启完成")
            action(a, "update")
            page.fill("#newImage", "fwd:next")
            click("#accept")
            finish("更新完成")
            expect(page.locator("#version")).to_have_text("fwd:next")
            b.locator("button").click()
            expect(page.locator("#version")).to_have_text(
                "registry.example.invalid/team/fwd:v2"
            )
            engine.offline = True
            click("#refresh")
            expect(page.locator("#warning")).to_contain_text("Docker")
            expect(page.locator('[data-action="delete"]')).to_be_disabled()
            engine.offline = False
            click("#refresh")
            action(a, "delete")
            assert not page.is_checked("#purge")
            expect(page.locator("#deleteName")).to_have_text("张三商贸")
            expect(page.locator("#deletePort")).to_have_text(a.locator(".port").inner_text())
            expect(page.locator("#deletePath")).to_have_text(page.locator("#directory").text_content())
            expect(page.locator("#accept")).to_be_disabled()
            page.fill("#typed", "fwd-client-e98977ab2fb1f338")
            expect(page.locator("#accept")).to_be_disabled()
            page.fill("#typed", "张三商贸")
            expect(page.locator("#accept")).to_have_css("color", "rgb(255, 255, 255)")
            click("#cancel")
            expect(cards).to_have_count(2)
            action(a, "delete")
            expect(page.locator("#typed")).to_have_value("")
            page.fill("#typed", "张三商贸")
            click("#accept")
            finish("数据已保留")
            expect(cards).to_have_count(1)
            action(b, "delete")
            click("#purge")
            page.fill("#typed", "wrong")
            expect(page.locator("#accept")).to_be_disabled()
            page.fill("#typed", "fwd-client-blue-river")
            expect(page.locator("#accept")).to_be_disabled()
            expect(page.locator("#accept")).to_have_css("cursor", "not-allowed")
            page.set_viewport_size({"width": 360, "height": 420})
            page.fill("#typed", "Blue River")
            footer = page.locator("#modal .buttons")
            before = footer.bounding_box()
            scroller = page.locator("#modal .modal-body")
            assert scroller.evaluate("el => el.scrollHeight > el.clientHeight")
            scroller.evaluate("el => el.scrollTop = 0")
            assert footer.bounding_box() == before
            expect(page.locator("#accept")).to_be_in_viewport(ratio=1)
            expect(page.locator("#title")).to_be_in_viewport(ratio=1)
            click("#accept")
            finish("数据已清除")
            expect(cards).to_have_count(0)
            assert service.registry.runtime("fwd-client-e98977ab2fb1f338").is_dir()
            assert not service.registry.runtime("fwd-client-blue-river").exists()
            browser.close()
    finally:
        service.close()
    assert not errors
