import asyncio
import io
import json
import os
from threading import Event
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fwd.adapters import local_console
from fwd.adapters.config_files import engine_lock, file_lock
from fwd.adapters.console_snapshot import applied_rules
from fwd.cli import main as cli
from fwd.cli.console_configuration import ConsoleConfiguration, RestartPlan
from fwd.cli.console_env import effective_env

APP_SECRET = "synthetic-app-canary-private"
SMTP_PASSWORD = "synthetic-smtp-canary-private"
WEBHOOK = "https://hook.example.invalid/secret-path-canary"
HOOK_SECRET = "synthetic-webhook-signature-canary"
ORIGIN = "http://127.0.0.1:8765"
DEPLOYMENT = f"""webhooks:
  - target_id: hook
    webhook_url: {WEBHOOK}
    secret: {HOOK_SECRET}
target_conversations:
  - sender_type: FEISHU_WEBHOOK
    target_id: hook
    conversation_id: "1000000000000000002"
"""
RULES = """customers:
  - {customer_id: demo, customer_name: Fixture, status: ENABLED}
sources:
  - source_id: s
    source_type: FEISHU_CHAT
    target_endpoint: "1000000000000000001"
    auth_profile_path: profile
rules:
  - rule_id: forward
    source_id: s
    customer_id: demo
    dispatch_mode: PARALLEL
    targets:
      - {target_id: hook, sender_type: FEISHU_WEBHOOK, sender_account_id: ""}
"""
ENV = f"""# Keep comments and private extension keys
FWD_DEPLOYMENT=deployment.yaml
FEISHU_WEB_HOME_URL=https://fixture.feishu.cn/next/messenger/
FEISHU_APP_SECRET={APP_SECRET}
ADMIN_FEISHU_WEBHOOK_URL=https://admin.example.invalid/private
ADMIN_SMTP_HOST=mail.example.invalid
ADMIN_SMTP_PORT=587
ADMIN_SMTP_USERNAME=fixture-admin
ADMIN_SMTP_PASSWORD={SMTP_PASSWORD} # preserve this comment
ADMIN_EMAIL_FROM=from@example.invalid
ADMIN_EMAIL_TO=to@example.invalid
UNKNOWN_EXTENSION='preserve me'
"""


class MemoryConnection:
    def __init__(self, wire):
        self.input = io.BytesIO(wire)
        self.output = io.BytesIO()

    def makefile(self, mode, size):
        assert mode == "rb"
        return self.input

    def sendall(self, data):
        self.output.write(data)


def send(
    configuration,
    method,
    path,
    data=None,
    *,
    token=None,
    extra=(),
    host="127.0.0.1:8765",
):
    fields = [("Host", host), *extra]
    if token is not None:
        fields.append(("X-Console-Token", token))
    body = b"" if data is None else json.dumps(data).encode()
    if data is not None:
        fields.extend(
            [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        )
    headers = "".join(f"{name}: {value}\r\n" for name, value in fields)
    socket = MemoryConnection(
        (f"{method} {path} HTTP/1.1\r\n{headers}\r\n").encode() + body
    )
    server = SimpleNamespace(
        snapshot=SimpleNamespace(configuration=configuration),
        assets={},
        stopping=Event(),
    )
    local_console._Handler(socket, ("127.0.0.1", 49152), server)
    head, _, body = socket.output.getvalue().partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body)


@pytest.fixture
def folder(tmp_path):
    (tmp_path / ".env").write_bytes(ENV.replace("\n", "\r\n").encode())
    (tmp_path / "deployment.yaml").write_text(DEPLOYMENT, encoding="utf-8")
    (tmp_path / "rules.yaml").write_text(RULES, encoding="utf-8")
    return tmp_path


def editor(
    folder, *, startup=None, restart=None, reference="deployment.yaml", overrides=None
):
    db = folder / "fwd.db"
    return ConsoleConfiguration(
        origin=ORIGIN,
        root=folder,
        db=db,
        reference=reference,
        overrides=overrides or {},
        restart=restart,
        build=lambda values, env, previous: cli._console_candidate(
            db, values, env, previous, startup
        ),
    )


def get(configuration):
    status, data = send(configuration, "GET", "/api/config")
    assert status == 200
    return data


def save(configuration, new, name, data):
    return send(
        configuration,
        "POST",
        "/api/config/" + name,
        {"data": data, "revision": new[name]["revision"]},
        token=new["token"],
        extra=(("Origin", ORIGIN), ("Referer", ORIGIN + "/")),
    )


def action(configuration, snapshot, route):
    revisions = {
        section: snapshot[section]["revision"]
        for section in ("deployment", "rules", "env")
    }
    return send(
        configuration, "POST", route, {"revisions": revisions}, token=snapshot["token"]
    )


@pytest.mark.parametrize(
    "token, headers, host",
    [
        (None, (), "127.0.0.1:8765"),
        ("wrong", (), "127.0.0.1:8765"),
        ("valid", (("Origin", "https://foreign.invalid"),), "127.0.0.1:8765"),
        (
            "valid",
            (("Origin", ORIGIN), ("Referer", "http://127.0.0.1:7777/")),
            "127.0.0.1:8765",
        ),
        ("valid", (("Referer", "http://someone@127.0.0.1:8765/"),), "127.0.0.1:8765"),
        ("valid", (), "127.0.0.1:9999"),
        ("valid", (("Sec-Fetch-Site", "cross-site"),), "127.0.0.1:8765"),
    ],
)
def test_csrf_rejection_leaves_files_intact(folder, token, headers, host):
    configuration = editor(folder)
    original = get(configuration)
    before = (folder / ".env").read_bytes()
    status, _ = send(
        configuration,
        "POST",
        "/api/config/env",
        {"revision": original["env"]["revision"], "data": {}},
        token=configuration.token if token == "valid" else token,
        extra=headers,
        host=host,
    )
    assert status == 403 and (folder / ".env").read_bytes() == before
    assert not (folder / ".env.bak").exists()


def test_get_config_redacts_passwords_urls_and_known_literals(folder):
    configuration = editor(folder)
    data = get(configuration)
    assert get(editor(folder))["token"] != data["token"]
    encoded = json.dumps(data)
    for value in (
        APP_SECRET,
        SMTP_PASSWORD,
        WEBHOOK,
        HOOK_SECRET,
        "fixture-admin",
        "https://admin.example.invalid/private",
    ):
        assert value not in encoded
    data_fields = data["env"]["fields"]
    assert data_fields["FEISHU_APP_SECRET"]["is_set"] is True
    assert data_fields["FEISHU_APP_SECRET"]["mask"] == "****"
    assert "value" not in data_fields["ADMIN_SMTP_PASSWORD"]
    assert data["deployment"]["data"]["webhooks"][0]["webhook_url"] == ""
    assert data["deployment"]["protected"][0]["secret"]["is_set"]


def test_rules_web_endpoints_are_write_only(folder):
    path = folder / "rules.yaml"
    path.write_text(
        RULES.replace(
            'target_endpoint: "1000000000000000001"', f'target_endpoint: "{WEBHOOK}"'
        ),
        encoding="utf-8",
    )
    configuration = editor(folder)
    data = get(configuration)
    assert data["rules"]["data"]["sources"][0]["target_endpoint"] == ""
    assert data["rules"]["protected"][0]["is_set"]
    assert WEBHOOK not in json.dumps(data)


def test_save_env_preserves_password_comments_and_other_keys(folder):
    configuration = editor(folder)
    env = folder / ".env"
    original = env.read_bytes()
    data = get(configuration)
    status, _ = save(configuration, data, "env", {"ADMIN_SMTP_PASSWORD": ""})
    assert status == 200 and env.read_bytes() == original
    assert not (folder / ".env.bak").exists()
    next_password = r"new'private\credentials"
    status, response = save(
        configuration, data, "env", {"ADMIN_SMTP_PASSWORD": next_password}
    )
    assert status == 200 and next_password not in json.dumps(response)
    saved = env.read_bytes()
    assert b"# preserve this comment\r\n" in saved
    assert b"UNKNOWN_EXTENSION='preserve me'\r\n" in saved
    assert (
        b"\r\n" in saved
        and effective_env(saved.decode(), {})["ADMIN_SMTP_PASSWORD"] == next_password
    )
    assert (folder / ".env.bak").read_bytes() == original
    assert SMTP_PASSWORD not in json.dumps(get(configuration))


@pytest.mark.parametrize(
    "name, invalid, file",
    [
        ("env", {"ADMIN_SMTP_PORT": "65536"}, ".env"),
        ("env", {"CUSTOM_TOKEN": "cannot-appear"}, ".env"),
        ("env", {"FWD_DB_PATH": "other.db"}, ".env"),
        (
            "deployment",
            {"webhooks": [{"target_id": "broken", "webhook_url": "not-a-url"}]},
            "deployment.yaml",
        ),
        (
            "rules",
            {"customers": [], "sources": [], "rules": [{"rule_id": "broken"}]},
            "rules.yaml",
        ),
    ],
)
def test_invalid_configuration_never_replaces_files(folder, name, invalid, file):
    configuration = editor(folder)
    before = (folder / file).read_bytes()
    status, data = save(configuration, get(configuration), name, invalid)
    assert status == 422 and data["code"] == "invalid_config"
    assert "cannot-appear" not in json.dumps(data)
    assert (folder / file).read_bytes() == before
    assert not (folder / (file + ".bak")).exists()
    assert not (folder / "fwd.db").exists()


def test_rule_references_and_cycle_are_checked_before_save(folder):
    configuration = editor(folder)
    snapshot = get(configuration)
    rules = snapshot["rules"]["data"]
    rules["rules"][0]["targets"][0]["target_id"] = "unknown"
    status, detail = save(configuration, snapshot, "rules", rules)
    assert status == 422 and "binding" in detail["error"]
    assert not (folder / "rules.yaml.bak").exists()
    assert not (folder / "fwd.db").exists()


def test_save_deployment_preserves_blank_secrets_and_rejects_stale_revisions(folder):
    configuration = editor(folder)
    before = (folder / "deployment.yaml").read_bytes()
    snapshot = get(configuration)
    data = snapshot["deployment"]["data"]
    data["target_conversations"].append(
        {
            "sender_type": "FEISHU_APP_BOT",
            "target_id": "example",
            "conversation_id": "1000000000000000003",
        }
    )
    status, _ = save(configuration, snapshot, "deployment", data)
    assert status == 200
    assert WEBHOOK.encode() in (folder / "deployment.yaml").read_bytes()
    assert HOOK_SECRET.encode() in (folder / "deployment.yaml").read_bytes()
    assert (folder / "deployment.yaml.bak").read_bytes() == before
    status, data = save(configuration, snapshot, "deployment", data)
    assert status == 409 and data["code"] == "stale_config"


def test_atomic_write_failure_keeps_working_configuration(folder, monkeypatch):
    configuration = editor(folder)
    original = (folder / ".env").read_bytes()
    replaced = os.replace

    def fail_once(source, target):
        if target == folder / ".env":
            raise OSError("should-not-be-disclosed")
        return replaced(source, target)

    monkeypatch.setattr(os, "replace", fail_once)
    status, payload = save(
        configuration, get(configuration), "env", {"ADMIN_SMTP_PORT": "2525"}
    )
    assert status == 503
    assert "should-not-be-disclosed" not in json.dumps(payload)
    assert (folder / ".env").read_bytes() == original
    assert (folder / ".env.bak").read_bytes() == original


def test_legacy_python_and_standalone_restart_are_blocked(folder):
    (folder / "legacy.py").write_text(
        "raise RuntimeError('must never be executed')", encoding="utf-8"
    )
    configuration = editor(
        folder, reference="legacy.py", overrides={"FWD_DEPLOYMENT": "legacy.py"}
    )
    snapshot = get(configuration)
    assert not snapshot["deployment"]["editable"] and not snapshot["rules"]["editable"]
    assert "convert-deployment" in snapshot["deployment"]["error"]
    assert save(configuration, snapshot, "deployment", {})[0] == 409
    assert (
        action(configuration, snapshot, "/api/control/restart")[1]["code"]
        == "restart_unavailable"
    )


def test_write_then_apply_and_same_database_lock(folder):
    configuration = editor(folder)
    snapshot = get(configuration)
    candidate = snapshot["rules"]["data"]
    candidate["rules"][0]["include_keywords"] = ["BTC"]
    assert save(configuration, snapshot, "rules", candidate)[0] == 200
    assert (folder / "rules.yaml.bak").is_file()
    db = folder / "fwd.db"
    assert not db.exists()
    current = get(configuration)
    with file_lock(engine_lock(db)):
        failed = action(configuration, current, "/api/config/apply")
    assert failed[0] == 409 and not db.exists()
    status, result = action(configuration, current, "/api/config/apply")
    assert status == 200 and result == {"applied": True, "version": 1}
    assert applied_rules(db).rules[0].include_keywords == ("BTC",)


def test_companion_defers_stale_runtime_bindings_until_after_acknowledgement(
    folder, monkeypatch
):
    monkeypatch.chdir(folder)
    for name in list(os.environ):
        if name.startswith(("FWD_", "FEISHU_", "ADMIN_")):
            monkeypatch.delenv(name)
    startup = cli._settings(folder / "fwd.db")
    plans = []
    configuration = editor(
        folder, startup=startup, restart=plans.append, overrides=os.environ
    )
    snapshot = get(configuration)
    assert (
        save(
            configuration,
            snapshot,
            "env",
            {"ADMIN_SMTP_PASSWORD": "next-credential-canary"},
        )[0]
        == 200
    )
    latest = get(configuration)
    status, response = action(configuration, latest, "/api/config/apply")
    assert status == 409 and response["code"] == "restart_required"
    revisions = {
        name: latest[name]["revision"] for name in ("deployment", "rules", "env")
    }
    abandoned = configuration.post("/api/control/restart", {"revisions": revisions})
    assert abandoned.status == 202 and not plans and not (folder / "fwd.db").exists()
    assert abandoned.after_send is not None
    abandoned.after_send(False)
    assert not plans
    status, response = action(configuration, latest, "/api/control/restart")
    assert status == 202 and response == {"accepted": True}
    assert len(plans) == 1 and not (folder / "fwd.db").exists()
    try:
        assert plans[0].apply() == 1
    finally:
        plans[0].close()
    assert applied_rules(folder / "fwd.db").rules[0].rule_id == "forward"


@pytest.mark.parametrize("fail_commit", [False, True])
async def test_companion_waits_for_engine_shutdown_and_restores_on_apply_error(
    folder, monkeypatch, fail_commit
):
    running = asyncio.Event()
    requested = asyncio.Queue()
    events = []
    settings = cli.Settings(folder / "fwd.db", {}, cli.Deployment())
    config = editor(folder, startup=settings, restart=lambda _: None)

    async def engine(current):
        assert current is settings
        events.append("engine")
        if events.count("engine") > 1:
            return
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("engine cleaned")

    def apply():
        events.append("apply")
        if fail_commit:
            raise RuntimeError("synthetic error")
        return 1

    monkeypatch.setattr(cli, "_daemon", engine)
    process = asyncio.create_task(
        cli._serve_companion(settings, requested, config, None)
    )
    await asyncio.wait_for(running.wait(), 2)
    requested.put_nowait(RestartPlan(apply, lambda: events.append("released")))
    assert await asyncio.wait_for(process, 2) is not fail_commit
    assert events[:4] == ["engine", "engine cleaned", "apply", "released"]
    assert events.count("engine") == (2 if fail_commit else 1)
    assert bool(config.get_config()["restart_error"]) is fail_commit


def test_systemd_restart_exit_status_is_explicit(folder, monkeypatch):
    monkeypatch.setenv("FWD_CONSOLE_RESTART_MODE", "systemd")
    monkeypatch.setattr(
        cli,
        "_settings",
        lambda _: cli.Settings(
            folder / "fwd.db",
            {"FWD_LOG_PATH": str(folder / "runtime.log")},
            cli.Deployment(),
        ),
    )

    async def ready(*args, **kwargs):
        return True

    monkeypatch.setattr(cli, "_serve_local_console", ready)
    monkeypatch.setattr(
        cli.os, "execv", lambda *args: pytest.fail("systemd should own restart")
    )
    result = CliRunner().invoke(cli.app, ["run", "--console"])
    assert result.exit_code == 75
