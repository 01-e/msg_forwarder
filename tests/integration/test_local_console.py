import asyncio
import io
import json
import signal
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fwd.adapters import local_console as transport
from fwd.adapters.console_snapshot import ConsoleInputs, ConsoleSnapshot
from fwd.adapters.db.connection import open_database
from fwd.application.alert_service import AlertCategory, AlertEvent, AlertService
from fwd.cli import main as cli
from fwd.domain.models import SenderType

APP_SECRET = "fake-app-security-canary"
SMTP_PASSWORD = "fake-smtp-security-canary"
HOOK = "https://hook.example.invalid/custom/fake-hook-path-canary"
HOOK_SIGNING = "fake-signature-security-canary"
AUTH_CODE = "fake-oauth-authorization-canary"
NOW = int(datetime(2026, 7, 20, 12).timestamp() * 1000)
SOURCE_AT = NOW - 10_000
DELIVERED_AT = SOURCE_AT + 1_180


class MemoryRequest:
    def __init__(self, request: bytes):
        self.incoming = io.BytesIO(request)
        self.outgoing = io.BytesIO()

    def makefile(self, mode, size):
        assert mode == "rb"
        return self.incoming

    def sendall(self, data):
        self.outgoing.write(data)


def http(view, request):
    root = Path(transport.__file__).parent
    server = SimpleNamespace(
        snapshot=view,
        assets={
            path: (media_type, (root / filename).read_bytes())
            for path, (filename, media_type) in transport._ASSETS.items()
        },
        stopping=threading.Event(),
    )
    stream = MemoryRequest(request)
    transport._Handler(stream, ("127.0.0.1", 49152), server)
    headers, _, body = stream.outgoing.getvalue().partition(b"\r\n\r\n")
    return headers, body


def console_view(tmp_path, *, log=None, database=None):
    return ConsoleSnapshot(
        ConsoleInputs(
            tmp_path / "forwarder.db" if database is None else database,
            tmp_path / "logs" / "fwd.log" if log is None else log,
            tmp_path,
            "standalone",
            "deployment.yaml",
            "YAML",
            "ready",
            {
                "FEISHU_APP_SECRET": APP_SECRET,
                "ADMIN_SMTP_PASSWORD": SMTP_PASSWORD,
                "FEISHU_DELIVERY_WEBHOOK_URL": HOOK,
            },
            ((SenderType.FEISHU_REAL_ACCOUNT, "configured-account"),),
            (HOOK_SIGNING,),
        )
    )


async def seed_database(path):
    async with open_database(path) as db:
        await db.execute(
            "INSERT INTO customers VALUES (?, ?, ?, ?, ?)",
            ("demo", "不出现在 API 中的名称", "ENABLED", NOW, NOW),
        )
        await db.execute(
            """INSERT INTO source_channels
               (source_id, source_type, target_endpoint, session_status)
               VALUES (?, ?, ?, ?)""",
            ("source-demo", "FEISHU_CHAT", "1000000000000000001", "RECONNECTING"),
        )
        await db.execute(
            """INSERT INTO forward_rules
            (rule_id, customer_id, source_id, target_list_json, include_keywords_json,
             speaker_whitelist_json, dispatch_mode, effective_start_time_ms, rule_updated_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "rule-demo",
                "demo",
                "source-demo",
                json.dumps(
                    [
                        {
                            "target_id": "delivery-target",
                            "sender_type": "FEISHU_APP_BOT",
                        },
                        {
                            "target_id": "target-webhook",
                            "sender_type": "FEISHU_WEBHOOK",
                            "sender_account_id": "",
                        },
                    ]
                ),
                json.dumps([APP_SECRET, "filter-private-value"]),
                json.dumps(["speaker-native-value"]),
                "PARALLEL",
                SOURCE_AT,
                SOURCE_AT,
            ),
        )
        await db.execute(
            """INSERT INTO source_messages
            (msg_uid, source_id, raw_text, msg_type, source_state,
             source_created_ms, ingested_at_ms, updated_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "message-demo",
                "source-demo",
                "message-content-private",
                "TEXT",
                "EDITED",
                SOURCE_AT,
                SOURCE_AT,
                SOURCE_AT,
            ),
        )
        frozen_fields = ("message-demo", "demo", "rule-demo")
        await db.executemany(
            """INSERT INTO delivery_tasks
            (idempotency_key, msg_uid, customer_id, rule_id, target_id, sender_type,
             dispatch_mode, status, error_reason, created_at_ms, delivered_at_ms, updated_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                (
                    "good",
                    *frozen_fields,
                    "delivery-target",
                    "FEISHU_APP_BOT",
                    "PARALLEL",
                    "SUCCESS",
                    "",
                    SOURCE_AT,
                    DELIVERED_AT,
                    DELIVERED_AT,
                ),
                (
                    "failed",
                    *frozen_fields,
                    "target-webhook",
                    "FEISHU_WEBHOOK",
                    "PARALLEL",
                    "DEAD_LETTER",
                    f"SMTP {SMTP_PASSWORD} {HOOK} authorization code={AUTH_CODE}",
                    SOURCE_AT,
                    None,
                    NOW - 5,
                ),
            ),
        )
        await db.execute(
            """INSERT INTO target_syncs
               (msg_uid, sender_type, target_id, delivery_task_id, event, event_at_ms, pending, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "message-demo",
                "FEISHU_APP_BOT",
                "delivery-target",
                1,
                "EDITED",
                NOW - 5,
                1,
                1,
            ),
        )
        await db.executemany(
            """INSERT INTO channel_session_events
            (source_id, account_id, from_status, to_status, reason, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (
                (
                    "source-demo",
                    None,
                    "ONLINE",
                    "RECONNECTING",
                    "source reason not projected",
                    NOW - 12,
                ),
                (
                    None,
                    "known-account",
                    "ONLINE",
                    "OFFLINE_ALERTED",
                    "account reason not projected",
                    NOW - 11,
                ),
                (None, "known-account", "OFFLINE_ALERTED", "ONLINE", "", NOW - 11),
            ),
        )
        await db.execute(
            "UPDATE system_meta SET value = 2 WHERE key = ?", ("config_version",)
        )
        journal = AlertService(
            cli.SQLiteRepositoryStore(path),
            primary=None,
            fallback=None,
        )

        class Journal:
            async def append_alert(self, *, redacted_text, created_at_ms):
                await db.execute(
                    "INSERT INTO pending_alerts (redacted_text, created_at_ms) VALUES (?, ?)",
                    (redacted_text, created_at_ms),
                )

        await journal.record(
            Journal(),
            AlertEvent(
                category=AlertCategory.DISK_PRESSURE,
                occurred_at_ms=NOW - 9,
                text=f"磁盘告警 {HOOK_SIGNING}",
            ),
        )
        await db.commit()


def request(method="GET", path="/api/snapshot", host="127.0.0.1:8765", extra=""):
    return f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n{extra}\r\n".encode("ascii")


def test_address_rejects_invalid_values_before_creating_server(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail("A rejected binding must not reach the server")

    monkeypatch.setattr(transport, "_Server", forbidden)
    for host, port in (
        ("0.0.0.0", 8765),
        ("192.168.1.23", 8765),
        ("localhost", 8765),
        ("::1", 8765),
        ("127.0.0.2", 8765),
        ("127.0.0.1", 0),
        ("127.0.0.1", 65536),
    ):
        with (
            pytest.raises(ValueError),
            transport.start_console(host, port, console_view(tmp_path)),
        ):
            pytest.fail("An invalid binding reached the context")


@pytest.mark.parametrize(
    "method",
    ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT", "RANDOM"],
)
def test_http_rejects_every_non_get_method(tmp_path, method):
    headers, _ = http(console_view(tmp_path), request(method))
    assert b" 405 " in headers
    assert b"Allow: GET" in headers


@pytest.mark.parametrize(
    "host, extra",
    [
        ("bad.example", ""),
        ("127.0.0.1:99999", ""),
        ("127.0.0.1", "Origin: https://outside.example\r\n"),
        ("127.0.0.1", "Host: 127.0.0.1\r\n"),
        ("127.0.0.1", "Sec-Fetch-Site: cross-site\r\n"),
    ],
)
def test_http_rejects_wrong_host_or_origin(tmp_path, host, extra):
    headers, _ = http(console_view(tmp_path), request(host=host, extra=extra))
    assert b" 403 " in headers
    assert b"Access-Control-Allow-Origin" not in headers


def test_local_static_routes_are_self_contained_and_do_not_embed_data(tmp_path):
    view = console_view(tmp_path)
    headers, html = http(view, request(path="/"))
    assert b" 200 " in headers and b"Content-Type: text/html" in headers
    assert b"Cache-Control: no-store" in headers
    assert b"frame-ancestors 'none'" in headers
    assert b"defer" in html and b"/console.js" in html and b"/console.css" in html
    for path in ("/console.css", "/console.js"):
        headers, asset = http(view, request(path=path))
        assert b" 200 " in headers and asset
        assert b"http://" not in asset and b"https://" not in asset
    assert b" 404 " in http(view, request(path="/.env"))[0]
    assert b" 404 " in http(view, request(path="/../.env"))[0]
    assert b" 404 " in http(view, request(path="/api/snapshot?file=.env"))[0]
    for credential in (APP_SECRET, SMTP_PASSWORD, HOOK, HOOK_SIGNING, AUTH_CODE):
        assert credential.encode() not in html


@pytest.mark.parametrize("db_state", ["missing", "empty", "unavailable"])
def test_snapshot_degrades_without_modifying_empty_or_missing_database(
    tmp_path, db_state
):
    path = tmp_path / "forwarder.db"
    if db_state == "empty":
        path.touch()
    elif db_state == "unavailable":
        path.write_bytes(b"not a sqlite file")
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir()}
    view = console_view(tmp_path)
    headers, body = http(view, request())
    assert b" 200 " in headers
    data = json.loads(body)
    assert set(data) == {
        "overview",
        "doctor",
        "rules",
        "sessions",
        "deliveries",
        "alerts",
        "logs",
    }
    assert data["overview"]["database"] == db_state
    assert data["rules"] == data["deliveries"] == data["alerts"]["items"] == []
    assert data["sessions"]["sources"] == []
    assert data["sessions"]["accounts"][0]["state"] == "UNKNOWN"
    assert data["logs"] == {"state": "missing", "invalid": 0, "items": []}
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == before


async def test_snapshot_projected_data_latency_and_credential_canaries(
    tmp_path, monkeypatch
):
    await seed_database(tmp_path / "forwarder.db")
    monkeypatch.setattr(transport, "time_ns", lambda: NOW * 1_000_000)
    logfile = tmp_path / "log"
    logfile.write_text(
        json.dumps(
            {
                "event": f"transfer {APP_SECRET} {HOOK} {HOOK_SIGNING}",
                "level": "info",
                "timestamp": "2026-07-20T12:00:00Z",
                "cookie": "structured-private-cookie",
            }
        )
        + "\nnot-json raw-invalid-private-line\n"
        + json.dumps(
            {
                "event": f"failure {SMTP_PASSWORD} authorization code={AUTH_CODE}",
                "level": "warning",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    view = console_view(tmp_path, log=logfile)
    before = (tmp_path / "forwarder.db").read_bytes()
    before_files = {item.name for item in tmp_path.iterdir()}
    headers, body = http(view, request(extra="Origin: http://127.0.0.1:8765\r\n"))
    assert b" 200 " in headers
    data = json.loads(body)
    overview = data["overview"]
    assert (
        overview["version"],
        overview["routes_total"],
        overview["succeeded_today"],
        overview["failed_today"],
    ) == (2, 2, 1, 1)
    assert data["rules"][0]["include"] == 2 and data["rules"][0]["allow_speakers"] == 1
    assert data["sessions"]["sources"] == [
        {
            "name": "source-demo",
            "state": "RECONNECTING",
            "enabled": True,
            "at_ms": NOW - 12,
        }
    ]
    assert data["sessions"]["accounts"][-1]["state"] == "ONLINE"
    assert data["sessions"]["accounts"][-1]["at_ms"] == NOW - 11
    failed, sent = data["deliveries"]
    assert failed["status"] == "DEAD_LETTER" and failed["elapsed_ms"] is None
    assert "SMTP" in failed["error_reason"] and failed["sync"] is None
    assert (sent["elapsed_ms"], sent["sync"], sent["sync_pending"]) == (
        1180,
        "EDITED",
        True,
    )
    assert (
        data["alerts"]["total"] == 1
        and data["alerts"]["items"][0]["category"] == "DISK_PRESSURE"
    )
    assert (
        data["doctor"]["env"]["FEISHU_APP_SECRET"]
        and data["doctor"]["env"]["ADMIN_SMTP_PASSWORD"]
    )
    assert data["logs"]["invalid"] == 1
    assert [row["level"] for row in data["logs"]["items"]] == ["info", "warning"]
    banned = (
        APP_SECRET,
        SMTP_PASSWORD,
        HOOK,
        "fake-hook-path-canary",
        HOOK_SIGNING,
        AUTH_CODE,
        "filter-private-value",
        "speaker-native-value",
        "message-content-private",
        "structured-private-cookie",
        "raw-invalid-private-line",
        "1000000000000000001",
        "source reason not projected",
    )
    assert all(value.encode() not in body for value in banned)
    assert b"****" in body
    assert (tmp_path / "forwarder.db").read_bytes() == before
    assert {item.name for item in tmp_path.iterdir()} == before_files


def test_snapshot_limits_log_tail(tmp_path):
    logfile = tmp_path / "log"
    logfile.write_text(
        "".join(
            json.dumps({"event": f"event {index}", "level": "info"}) + "\n"
            for index in range(120)
        ),
        encoding="utf-8",
    )
    view = console_view(tmp_path, log=logfile)
    data = view.read(now_ms=NOW, stopped=lambda: False)["logs"]
    assert len(data["items"]) == 100
    assert data["items"][0]["event"] == "event 20"
    assert data["items"][-1]["event"] == "event 119"


def test_standalone_cli_rejects_host_before_start(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli, "start_console", lambda *args: pytest.fail("Unexpected server start")
    )
    result = CliRunner().invoke(cli.app, ["console", "--host", "0.0.0.0"])
    assert result.exit_code == 2
    assert "Console host must be 127.0.0.1" in result.output


def test_standalone_cli_signal_stops_console_without_loading_legacy(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "private.py").write_text(
        "from pathlib import Path\nPath('executed').touch()\nraise RuntimeError\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "FWD_DEPLOYMENT=private.py\nFEISHU_APP_SECRET=" + APP_SECRET,
        encoding="utf-8",
    )
    monkeypatch.delenv("FWD_DEPLOYMENT", raising=False)
    callbacks = {}
    events = []

    def register(sig, callback):
        previous = callbacks.get(sig, signal.SIG_DFL)
        callbacks[sig] = callback
        return previous

    @contextmanager
    def server(host, port, view):
        assert (host, port) == ("127.0.0.1", 8976)
        assert (
            view.read(now_ms=NOW, stopped=lambda: False)["doctor"]["config_state"]
            == "legacy"
        )
        events.append("start")
        yield SimpleNamespace(is_alive=lambda: True)
        events.append("stop")

    async def waiting(worker):
        callbacks[signal.SIGTERM](signal.SIGTERM, None)
        try:
            await asyncio.Event().wait()
        finally:
            events.append("cancel")

    monkeypatch.setattr(cli.signal, "signal", register)
    monkeypatch.setattr(cli, "start_console", server)
    monkeypatch.setattr(cli, "_wait_for_console", waiting)
    monkeypatch.setattr(
        cli, "_settings", lambda *args: pytest.fail("Legacy loader reached")
    )
    monkeypatch.setattr(cli, "_daemon", lambda *args: pytest.fail("Engine reached"))
    result = CliRunner().invoke(cli.app, ["console", "--port", "8976"])
    assert result.exit_code == 0, result.output
    assert "127.0.0.1:8976" in result.stderr and APP_SECRET not in result.output
    assert events == ["start", "cancel", "stop"]
    assert not Path("executed").exists()
    assert not Path("forwarder.db").exists()


@pytest.mark.parametrize("listener_fails", [False, True])
def test_run_companion_starts_and_cleans_up_or_continues(
    tmp_path, monkeypatch, listener_fails
):
    settings = cli.Settings(
        tmp_path / "forwarder.db",
        {"FWD_LOG_PATH": str(tmp_path / "fwd.log")},
        cli.Deployment(),
    )
    events = []

    @contextmanager
    def server(host, port, view):
        assert (host, port) == ("127.0.0.1", 9456)
        if listener_fails:
            raise OSError("private-listener-error")
        assert (
            view.read(now_ms=NOW, stopped=lambda: False)["overview"]["mode"]
            == "companion"
        )
        events.append("start")
        try:
            yield SimpleNamespace(is_alive=lambda: True)
        finally:
            events.append("stop")

    async def daemon(given):
        assert given is settings
        events.append("engine")
        await asyncio.sleep(0)

    async def opener(url):
        events.append("browser")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("cancel-browser")

    monkeypatch.setattr(cli, "_settings", lambda _: settings)
    monkeypatch.setattr(cli, "start_console", server)
    monkeypatch.setattr(cli, "_daemon", daemon)
    monkeypatch.setattr(cli, "_open_console_browser", opener)
    result = CliRunner().invoke(
        cli.app, ["run", "--console", "--console-port", "9456", "--open-browser"]
    )
    assert result.exit_code == 0, result.output
    expected = (
        ["engine"]
        if listener_fails
        else ["start", "engine", "browser", "cancel-browser", "stop"]
    )
    assert events == expected
    if listener_fails:
        assert "forwarding continues" in result.stderr
        assert "private-listener-error" not in result.stderr


def test_browser_failure_is_only_a_safe_diagnostic(monkeypatch, capsys):
    async def unavailable(*args, **kwargs):
        raise OSError("browser-secret")

    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":fixture")
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", unavailable)
    restore = cli.configure_logging()
    try:
        asyncio.run(cli._open_console_browser("http://127.0.0.1:8765/"))
    finally:
        restore()
    diagnostic = capsys.readouterr().err
    assert "browser could not be opened" in diagnostic
    assert "browser-secret" not in diagnostic


def test_listener_thread_is_joined_and_active_client_interrupted(tmp_path, monkeypatch):
    in_handler = threading.Event()
    interrupt = threading.Event()
    events = []

    class Client:
        def settimeout(self, timeout):
            assert timeout == 1

        def shutdown(self, direction):
            interrupt.set()

        def close(self):
            events.append("client closed")

    def handle_request(server):
        server.process_request(Client(), ("127.0.0.1", 49152))
        assert server.stopping.wait(2)

    def active_request(server, sock, address):
        in_handler.set()
        assert interrupt.wait(2), "console shutdown failed to interrupt blocked request"

    monkeypatch.setattr(transport._Server, "server_bind", lambda *_: None)
    monkeypatch.setattr(transport._Server, "server_activate", lambda *_: None)
    monkeypatch.setattr(transport._Server, "handle_request", handle_request)
    monkeypatch.setattr(transport._Server, "finish_request", active_request)
    with transport.start_console("127.0.0.1", 8765, console_view(tmp_path)) as thread:
        assert in_handler.wait(2)
        assert thread.is_alive()
    assert not thread.is_alive() and events == ["client closed"]


def test_unstarted_browser_does_not_change_signal_handlers(monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        cli.asyncio,
        "create_subprocess_exec",
        lambda *args, **kw: pytest.fail("No graphical session"),
    )
    before = signal.getsignal(signal.SIGINT)
    restore = cli.configure_logging()
    try:
        asyncio.run(cli._open_console_browser("http://127.0.0.1:8765/"))
    finally:
        restore()
    assert signal.getsignal(signal.SIGINT) == before
    assert "unavailable without a graphical session" in capsys.readouterr().err


async def test_live_wal_reads_uncheckpointed_values_in_single_snapshot(tmp_path):
    database = tmp_path / "forwarder.db"
    async with open_database(database) as writer:
        await writer.execute(
            "UPDATE system_meta SET value = 11 WHERE key = ?", ("config_version",)
        )
        await writer.commit()
        assert (tmp_path / "forwarder.db-wal").stat().st_size > 0
        assert (tmp_path / "forwarder.db-shm").is_file()
        data = console_view(tmp_path).read(now_ms=NOW, stopped=lambda: False)
        assert data["overview"]["database"] == "ready"
        assert data["overview"]["version"] == 11
        assert data["alerts"] == {"total": 0, "items": []}


async def test_incomplete_wal_is_reported_without_recreating_sidecars(tmp_path):
    database = tmp_path / "forwarder.db"
    await seed_database(database)
    wal = tmp_path / "forwarder.db-wal"
    wal.write_bytes(b"fixture orphan mode")
    before = {item.name for item in tmp_path.iterdir()}
    data = console_view(tmp_path).read(now_ms=NOW, stopped=lambda: False)
    assert data["overview"]["database"] == "unavailable"
    assert {item.name for item in tmp_path.iterdir()} == before
    assert wal.read_bytes() == b"fixture orphan mode"


def test_console_assets_separate_disabled_and_busy_button_states_and_surface_errors(
    tmp_path,
):
    view = console_view(tmp_path)
    _, html_bytes = http(view, request(path="/"))
    _, css_bytes = http(view, request(path="/console.css"))
    _, js_bytes = http(view, request(path="/console.js"))
    html = html_bytes.decode("utf-8")
    css = css_bytes.decode("utf-8")
    js = js_bytes.decode("utf-8")

    for marker in (
        'id="config-error"',
        'role="alert"',
        'id="config-toast"',
        'id="config-restart"',
        'id="config-restart-hint"',
        'id="config-restart-wrap"',
    ):
        assert marker in html

    disabled_block = css.split(".action-btn:disabled {", 1)[1].split("}", 1)[0]
    assert "cursor: not-allowed" in disabled_block
    assert "cursor: wait" not in disabled_block
    list_disabled = css.split(".config-add:disabled, .config-delete:disabled {", 1)[1].split("}", 1)[0]
    assert "cursor: not-allowed" in list_disabled
    assert "cursor: wait" not in list_disabled

    assert ".action-btn:not(:disabled):hover" in css
    assert ".primary-btn:not(:disabled):hover" in css
    assert '.action-btn[aria-busy="true"]' in css
    assert ".action-btn.is-loading" in css
    assert "cursor: wait" in css
    assert ".config-alert" in css
    assert ".config-toast.is-error" in css

    assert "当前为独立查看模式，未托管转发引擎，无法触发重启" in js
    assert "restart.title = tip" in js
    assert 'setAttribute("aria-busy", "true")' in js
    assert 'classList.toggle("is-loading", busy)' in js
    assert "function failConfig(error)" in js
    assert 'configToast(title + "：" + error.message, "error")' in js


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_only_fleet_can_embed_console_home(tmp_path, monkeypatch, host):
    view = console_view(tmp_path)
    monkeypatch.delenv("FWD_FLEET_EMBED_PORT", raising=False)

    def policy(parent, path="/", extra="", dest="iframe"):
        fields = f"Sec-Fetch-Dest: {dest}\r\nReferer: {parent}/\r\n{extra}"
        headers, _ = http(view, request(path=path, host=f"{host}:8765", extra=fields))
        assert b"Access-Control-Allow-Origin" not in headers
        assert b"connect-src 'self'" in headers
        return headers

    parent = f"http://{host}:8700"
    headers = policy(parent)
    assert f"frame-ancestors {parent}\r\n".encode() in headers
    assert b"X-Frame-Options" not in headers
    for blocked in [
        policy("http://example.invalid:8700"),
        policy(parent + ".example.invalid"),
        policy(parent, "/console.js"),
        policy(parent, "/api/snapshot"),
        policy(parent, dest="document"),
        policy(parent, extra=f"Referer: {parent}/\r\n"),
        policy(parent, extra="Sec-Fetch-Site: cross-site\r\n"),
    ]:
        assert b"frame-ancestors 'none'" in blocked
        assert b"X-Frame-Options: DENY" in blocked
    monkeypatch.setenv("FWD_FLEET_EMBED_PORT", "8888")
    assert b"frame-ancestors 'none'" in policy(parent)
    custom = f"http://{host}:8888"
    assert f"frame-ancestors {custom}".encode() in policy(custom)
    for port in ("", "*", "0", "65536", "8700; frame-src *"):
        monkeypatch.setenv("FWD_FLEET_EMBED_PORT", port)
        assert b"frame-ancestors 'none'" in policy(parent)
