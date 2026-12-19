"""Browser acceptance with real loopback HTTP, disposable files and simulated containers."""

import socket
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from fwd.adapters.fleet_files import FleetFiles
from fwd.adapters.local_console import FleetRoutes, start_console
from fwd.application.fleet import ROUTES, Fleet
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


def test_fleet_browser(tmp_path):
    engine = Engine()
    service = Fleet(FleetFiles(tmp_path), engine)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    service.origin = f"http://127.0.0.1:{port}"
    errors = []
    try:
        with (
            start_console("127.0.0.1", port, FleetRoutes(service, ROUTES)),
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
                    if r.request.url.startswith(service.origin + "/")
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
            click("#guide")
            click("#accept")
            for i, label in enumerate(["张三商贸", "Blue River"]):
                if i:
                    page.fill("#image", "registry.example.invalid/team/fwd:v2")
                    click("#defaults button")
                    finish("默认镜像已保存")
                    page.reload()
                    expect(page.locator("#image")).to_have_value(
                        "registry.example.invalid/team/fwd:v2"
                    )
                page.fill("#name", label)
                click("#create button")
                finish("转发总台已就绪")
            cards = page.locator("article")
            expect(cards).to_have_count(2)
            a = cards.filter(has_text="张三商贸")
            b = cards.filter(has_text="Blue River")
            expect(a.locator(".version")).to_have_text("msg-forwarder:local")
            assert a.locator(".port").inner_text() != b.locator(".port").inner_text()
            assert (
                a.locator("a").get_attribute("href")
                == f"http://127.0.0.1:{a.locator('.port').inner_text()}/"
            )

            def action(card, kind):
                card.locator(f'[data-action="{kind}"]').click()

            action(a, "toggle")
            click("#accept")
            finish("已停止")
            assert not a.locator("a").get_attribute("href")
            for width in [1440, 1024, 820, 768, 390, 320]:
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
            click('[data-filter="off"]')
            expect(cards).to_have_count(1)
            click('[data-filter="all"]')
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
            expect(a.locator(".version")).to_have_text("fwd:next")
            expect(b.locator(".version")).to_have_text(
                "registry.example.invalid/team/fwd:v2"
            )
            engine.offline = True
            click("#refresh")
            expect(page.locator("#warning")).to_contain_text("Docker")
            expect(a.locator('[data-action="delete"]')).to_be_disabled()
            engine.offline = False
            click("#refresh")
            action(a, "delete")
            assert not page.is_checked("#purge")
            expect(page.locator("#deleteName")).to_have_text("张三商贸")
            expect(page.locator("#deletePort")).to_have_text(a.locator(".port").inner_text())
            expect(page.locator("#deletePath")).to_have_text(a.locator(".directory").inner_text())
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
