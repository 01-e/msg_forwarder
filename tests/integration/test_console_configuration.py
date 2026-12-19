import asyncio
import copy
import io
import json
import os
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from fwd.adapters import local_console
from fwd.adapters.config_files import engine_lock, file_lock
from fwd.adapters.console_snapshot import applied_rules
from fwd.cli import console_configuration, console_profiles, feishu_chats
from fwd.cli import main as cli
from fwd.cli.console_configuration import ConsoleConfiguration, RestartPlan
from fwd.cli.console_env import effective_env
from fwd.ports.console_config import ConsoleConfigError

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
FEISHU_RECEIPT_HMAC_KEY=existing-test-receipt-key-0000000000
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
    verify_profile_fixture(tmp_path / "profile")
    return tmp_path


def verify_profile_fixture(path, account="1000000000000000003"):
    path.mkdir(parents=True, exist_ok=True)
    console_profiles.record_login(path, "https://fixture.feishu.cn/next/messenger/", account)


def editor(
    folder, *, startup=None, restart=None, reference="deployment.yaml", overrides=None, cold=False,
    origin=ORIGIN,
):
    db = folder / "fwd.db"
    return ConsoleConfiguration(
        origin=origin,
        root=folder,
        db=db,
        reference=reference,
        overrides=overrides or {},
        restart=restart,
        cold=cold,
        build=lambda values, env, previous: cli._console_candidate(
            db, values, env, previous, startup
        ),
    )


def get(configuration):
    status, data = send(configuration, "GET", "/api/config")
    assert status == 200
    return data


@pytest.mark.parametrize("existing_account", [None, "1000000000000000008"])
async def test_companion_refresh_reuses_loop_while_engine_lock_is_held(folder, monkeypatch, existing_account):
    profile = folder / "profile"
    verify_profile_fixture(profile, existing_account)
    loop = asyncio.get_running_loop()
    chat_id, account = "1000000000000000001", "1000000000000000003"

    async def read_visible(directory, home, *, managed, verified):
        assert asyncio.get_running_loop() is loop
        assert directory == profile and managed
        verified(home, account)
        return [{"chat_id": chat_id, "name": "fixture", "chat_type": "unknown", "home_url": home}]

    monkeypatch.setattr(feishu_chats, "read_visible", read_visible)
    db = folder / "fwd.db"
    configuration = ConsoleConfiguration(
        origin=ORIGIN, root=folder, db=db, reference="deployment.yaml", overrides={},
        build=lambda values, env, previous: cli._console_candidate(db, values, env, previous, None),
        hot_apply=lambda operation, _: operation(), browser_loop=loop,
    )
    config = get(configuration)
    with file_lock(engine_lock(db)):
        status, data = await asyncio.to_thread(
            send, configuration, "POST", "/api/config/chats",
            {"profile": "profile", "customer_id": "demo"}, token=config["token"],
        )
    marker = console_profiles.verified_profile(profile)
    if existing_account is None:
        assert status == 200 and data["sender_verified"]
        assert data["chats"][0]["chat_id"] == chat_id and data["chat_count"] == 1
        assert data["refreshed_at_ms"] > 0 and marker.account == account
    else:
        assert status == 422 and marker.account == existing_account


@pytest.mark.parametrize("case", ["preserve", "missing", "mismatch", "tenant"])
def test_refresh_sender_identity_is_scoped_to_profile_and_tenant(folder, monkeypatch, case):
    account = "1000000000000000003"
    home = "https://fixture.feishu.cn/next/messenger/"
    initial = None if case == "missing" else account
    verify_profile_fixture(folder / "profile", initial)

    async def read_visible(directory, url, *, verified):
        assert url == home and directory == folder / "profile"
        verified("https://other.feishu.cn/next/messenger/" if case == "tenant" else url,
                 "1000000000000000004" if case == "mismatch" else None)
        return []

    monkeypatch.setattr(feishu_chats, "read_visible", read_visible)
    config = editor(folder, cold=True)
    token = get(config)["token"]
    status, data = send(config, "POST", "/api/config/chats", {"profile": "profile", "customer_id": "demo"},
                        token=token)
    if case in ("tenant", "mismatch"):
        assert status == 422
    else:
        assert status == 200 and data["sender_verified"] is bool(initial)
        assert account not in json.dumps(data)
    assert console_profiles.verified_profile(folder / "profile") == (home, initial)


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


def cold_body(snapshot, rules):
    return {"revisions": {key: snapshot[key]["revision"] for key in ("deployment", "rules", "env")},
            "data": rules}


@pytest.mark.parametrize("keep_customer", [False, True])
@pytest.mark.parametrize("retiring_routes", [False, True])
def test_empty_cold_config_preflight_skips_webhook_bindings(tmp_path, keep_customer, retiring_routes):
    db = tmp_path / "fwd.db"
    previous = cli._config(db).parse(RULES if retiring_routes else "customers: []\nsources: []\nrules: []")
    rules = """customers:
  - {customer_id: demo, customer_name: Fixture, status: ENABLED}
sources: []
rules: []
""" if keep_customer else "customers: []\nsources: []\nrules: []"
    env = {"FEISHU_DELIVERY_TARGET_ID": "reserved", "FEISHU_DELIVERY_WEBHOOK_URL": WEBHOOK}
    candidate = cli._console_candidate(db, None, env, previous, None)

    candidate.rules.validate(rules, previous)
    with pytest.raises(cli.ConfigError, match="FEISHU_DELIVERY_TARGET_ID"):
        candidate.rules.validate(RULES, previous)


def test_empty_cold_config_is_written_and_applied(tmp_path):
    configuration = editor(tmp_path, reference=None, cold=True, overrides={
        "FEISHU_DELIVERY_TARGET_ID": "reserved", "FEISHU_DELIVERY_WEBHOOK_URL": WEBHOOK,
    })
    snapshot = get(configuration)
    empty = {"customers": [], "sources": [], "rules": []}
    status, result = send(
        configuration, "POST", "/api/config/save-apply", cold_body(snapshot, empty), token=snapshot["token"]
    )

    assert status == 200
    assert result == {"saved": True, "applied": True, "version": 1}
    assert (tmp_path / "rules.yaml").is_file()
    assert get(configuration)["rules"]["data"] == empty
    applied = applied_rules(tmp_path / "fwd.db")
    assert (applied.customers, applied.sources, applied.rules) == ((), (), ())


def test_cold_configuration_blocks_saves_and_profile_access_while_running(folder, monkeypatch):
    monkeypatch.setattr(cli.feishu_chats, "read_visible", lambda *_: pytest.fail("Running service profile opened"))
    configuration = editor(folder, cold=True)
    baseline = configuration.get_config()
    before = (folder / "rules.yaml").read_bytes()
    with file_lock(engine_lock(folder / "fwd.db")):
        current = configuration.get_config()
        assert current["cold_locked"] and not current["rules"]["editable"]
        with pytest.raises(ConsoleConfigError, match="只读锁定") as error:
            configuration.post("/api/config/save-apply", cold_body(baseline, current["rules"]["data"]))
        assert error.value.code == "engine_running"
        choices = configuration.post("/api/config/chats", {"profile": "profile"}).data
        assert choices["scope"] == "configured"
        assert choices["chats"][0]["chat_id"] == "1000000000000000001"
    assert (folder / "rules.yaml").read_bytes() == before
    assert not (folder / "rules.yaml.bak").exists()


def test_cold_rule_save_validates_before_write_and_restores_if_apply_fails(folder, monkeypatch):
    configuration = editor(folder, cold=True)
    snapshot = configuration.get_config()
    original = (folder / "rules.yaml").read_bytes()
    rules = snapshot["rules"]["data"]
    rules["rules"][0]["allow_image"] = True
    with pytest.raises(ConsoleConfigError, match="FEISHU_WEBHOOK"):
        configuration.post("/api/config/save-apply", cold_body(snapshot, rules))
    assert not (folder / "rules.yaml.bak").exists()
    rules["rules"][0].update(allow_image=False, include_keywords=["ETH"])
    with monkeypatch.context() as patch:
        async def fail(*_):
            raise sqlite3.OperationalError("fixture interrupted apply")

        patch.setattr(cli.ConfigService, "apply", fail)
        with pytest.raises(ConsoleConfigError) as error:
            configuration.post("/api/config/save-apply", cold_body(snapshot, rules))
        assert error.value.status == 503
    assert (folder / "rules.yaml").read_bytes() == original
    reply = configuration.post("/api/config/save-apply", cold_body(snapshot, rules))
    assert reply.data == {"saved": True, "applied": True, "version": 1}
    assert (folder / "rules.yaml.bak").read_bytes() == original
    assert applied_rules(folder / "fwd.db").rules[0].include_keywords == ("ETH",)


@pytest.mark.parametrize("cold", [False, True], ids=["running-console", "cold-console"])
@pytest.mark.parametrize("missing_id", [False, True], ids=["same-chat-id", "same-name-fallback"])
def test_console_rejects_same_group_before_writing_rules(folder, cold, missing_id):
    data = yaml.safe_load(RULES)
    source = data["sources"][0]
    target = data["rules"][0]["targets"][0]
    if missing_id:
        deployment = yaml.safe_load(DEPLOYMENT)
        deployment.pop("target_conversations")
        (folder / "deployment.yaml").write_text(yaml.safe_dump(deployment), encoding="utf-8")
        source["source_name"] = " ＯＰＳ　 群 "
        target["target_name"] = "ops 群"
    else:
        source["target_endpoint"] = "1000000000000000002"
        source["source_name"], target["target_name"] = "原群名", "新群名"
    configuration = editor(folder, cold=cold)
    before = {name: (folder / name).read_bytes() for name in ("rules.yaml", "deployment.yaml")}
    snapshot = get(configuration)
    if cold:
        status, error = send(
            configuration, "POST", "/api/config/save-apply", cold_body(snapshot, data),
            token=snapshot["token"],
        )
    else:
        status, error = save(configuration, snapshot, "rules", data)
    assert status == 422 and "源群与目标群不能是同一个群聊" in error["error"]
    assert {name: (folder / name).read_bytes() for name in before} == before
    assert not (folder / "rules.yaml.bak").exists()


def test_config_ui_command_binds_only_to_loopback(folder, monkeypatch):
    monkeypatch.chdir(folder)
    served = []

    async def fake_serve(host, port, open_browser, *, db, cold):
        served.append((host, port, open_browser, db, cold))

    monkeypatch.setattr(cli, "_serve_local_console", fake_serve)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["config-ui", "--port", "8876"])
    assert result.exit_code == 0 and served == [("127.0.0.1", 8876, False, None, True)]
    assert runner.invoke(cli.app, ["config-ui", "--host", "0.0.0.0"]).exit_code == 2
    assert len(served) == 1


@pytest.mark.parametrize("args", [["run", "--console"], ["config-ui"], ["console"]])
@pytest.mark.parametrize("host", [None, "0.0.0.0", "192.0.2.1"])
def test_console_host_process_environment(folder, monkeypatch, args, host):
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli, "_settings", lambda _: cli.Settings(
        folder / "fwd.db", {"FWD_LOG_PATH": str(folder / "runtime.log")}, cli.Deployment(),
    ))
    served = []

    async def fake_serve(address, port, open_browser, **kwargs):
        served.append(address)
        return False

    monkeypatch.setattr(cli, "_serve_local_console", fake_serve)
    if host is None:
        monkeypatch.delenv("FWD_CONSOLE_HOST", raising=False)
    else:
        monkeypatch.setenv("FWD_CONSOLE_HOST", host)
    result = CliRunner().invoke(cli.app, args)
    if host == "192.0.2.1":
        assert result.exit_code == 2 and "FWD_CONSOLE_HOST" in result.output
        assert not served
    else:
        assert result.exit_code == 0, result.output
        assert served == [host or "127.0.0.1"]


def test_docker_cold_lock_hint_uses_compose_and_preserves_engine_lock(folder, monkeypatch):
    monkeypatch.setattr(console_configuration, "_service_active", lambda: pytest.fail("systemd probe"))
    configuration = editor(folder, cold=True, overrides={"FWD_CONSOLE_RESTART_MODE": "docker"})
    before = get(configuration)
    assert not before["cold_locked"]
    with file_lock(engine_lock(folder / "fwd.db")):
        snapshot = get(configuration)
        assert snapshot["cold_locked"] and not snapshot["rules"]["editable"]
        assert "docker compose stop fwd" in snapshot["cold_lock_hint"]
        assert "systemctl" not in snapshot["cold_lock_hint"]
        with pytest.raises(ConsoleConfigError, match="docker compose stop fwd") as error:
            configuration.post("/api/config/save-apply", cold_body(before, before["rules"]["data"]))
        assert error.value.code == "engine_running"
    assert not get(configuration)["cold_locked"]


@pytest.mark.parametrize("problem", ["image", "loop"])
def test_cold_batch_wizard_payload_is_rejected_as_a_unit(folder, problem):
    configuration = editor(folder, cold=True)
    snapshot = get(configuration)
    path = folder / "rules.yaml"
    original = path.read_bytes()
    data = snapshot["rules"]["data"]
    second_chat = "1000000000000000002" if problem == "loop" else "1000000000000000005"
    for index, chat_id in enumerate(("1000000000000000004", second_chat)):
        source_id = f"src_batch_{index}"
        data["sources"].append({
            "source_id": source_id, "source_type": "FEISHU_CHAT", "auth_profile_path": "profile",
            "target_endpoint": chat_id,
        })
        data["rules"].append({
            **data["rules"][0], "rule_id": f"rule_batch_{index}", "source_id": source_id,
            "allow_image": problem == "image" and index == 1,
        })
    status, response = send(
        configuration, "POST", "/api/config/save-apply", cold_body(snapshot, data), token=snapshot["token"]
    )
    assert status == 422
    assert ("FEISHU_WEBHOOK" if problem == "image" else "环路") in response["error"]
    assert path.read_bytes() == original
    assert not path.with_suffix(".yaml.bak").exists()
    assert not (folder / "fwd.db").exists()


def test_cold_http_guards_save_and_applies_a_new_real_account_alias(folder):
    deployment = folder / "deployment.yaml"
    deployment.write_text(DEPLOYMENT + """
real_accounts:
  account:
    user_data_dir: profile
    expected_account_id: "1000000000000000003"
""", encoding="utf-8")
    original_deployment = deployment.read_bytes()
    configuration = editor(folder, cold=True)
    snapshot = get(configuration)
    rules = snapshot["rules"]["data"]
    target = {"target_id": "picked", "sender_type": "FEISHU_REAL_ACCOUNT", "sender_account_id": "account"}
    rules["rules"][0]["targets"].append(target)
    binding = {
        "target_id": "picked", "sender_account_id": "account", "conversation_id": "1000000000000000004",
        "url": "https://fixture.feishu.cn/next/messenger/",
    }
    payload = {**cold_body(snapshot, rules), "bindings": [binding]}
    route = "/api/config/save-apply"
    assert send(configuration, "POST", route, payload, token="wrong")[0] == 403
    with file_lock(engine_lock(folder / "fwd.db")):
        assert get(configuration)["cold_locked"]
        status, data = send(configuration, "POST", route, payload, token=snapshot["token"])
        assert status == 409 and data["code"] == "engine_running"
    status, data = send(configuration, "POST", route, payload, token=snapshot["token"])
    assert status == 200 and data["applied"]
    targets = applied_rules(folder / "fwd.db").rules[0].targets
    assert [(item.target_id, item.sender_account_id) for item in targets] == [("hook", ""), ("picked", "account")]
    assert (folder / "deployment.yaml.bak").read_bytes() == original_deployment
    assert "1000000000000000004" in deployment.read_text(encoding="utf-8")


@pytest.mark.parametrize("explicit_reference", [True, False])
def test_cold_first_line_applies_a_new_webhook_with_a_registered_profile(tmp_path, explicit_reference):
    (tmp_path / ".env").write_text(
        ("FWD_DEPLOYMENT=deployment.yaml\n" if explicit_reference else "")
        + "FEISHU_WEB_HOME_URL=https://fixture.feishu.cn/next/messenger/\n",
        encoding="utf-8",
    )
    deployment = tmp_path / "deployment.yaml"
    deployment.write_text("feishu_profiles: {profile: {user_data_dir: profile, customer_id: demo}}\n", encoding="utf-8")
    verify_profile_fixture(tmp_path / "profile")
    configuration = editor(tmp_path, cold=True, reference="deployment.yaml" if explicit_reference else None)
    snapshot = get(configuration)
    assert snapshot["rules"]["data"] == {"customers": [], "sources": [], "rules": []}
    rules = yaml.safe_load(RULES)
    rules["rules"][0]["targets"][0]["target_id"] = "webhook_01"
    hook = {"target_id": "webhook_01", "webhook_url": "https://example.test/first-webhook-fixture",
            "conversation_id": "1000000000000000009"}
    status, result = send(configuration, "POST", "/api/config/save-apply",
        {**cold_body(snapshot, rules), "webhooks": [hook]}, token=snapshot["token"])
    assert status == 200 and result["version"] == 1
    assert yaml.safe_load((tmp_path / "rules.yaml").read_bytes()) == rules
    deployed = yaml.safe_load(deployment.read_bytes())
    assert deployed["webhooks"] == [{"target_id": "webhook_01", "webhook_url": hook["webhook_url"]}]
    assert deployed["target_conversations"] == [{"sender_type": "FEISHU_WEBHOOK",
        "target_id": "webhook_01", "conversation_id": hook["conversation_id"]}]
    assert applied_rules(tmp_path / "fwd.db").rules[0].targets[0].target_id == "webhook_01"
    if os.name == "posix":
        assert deployment.stat().st_mode & 0o777 == 0o600


def test_cold_webhook_binding_is_applied_and_can_be_rotated_without_resupplying_identity(folder):
    configuration = editor(folder, cold=True)
    deployment = folder / "deployment.yaml"
    before = deployment.read_bytes()
    snapshot = get(configuration)
    rules = snapshot["rules"]["data"]
    rules["rules"][0]["targets"][0]["target_id"] = "new-hook"
    path = "/api/config/save-apply"
    chat_id = "1000000000000000004"
    address = "https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-hook-canary"
    hook = {"target_id": "new-hook", "webhook_url": address, "conversation_id": chat_id}

    status, result = send(configuration, "POST", path,
        {**cold_body(snapshot, rules), "webhooks": [hook]}, token=snapshot["token"])
    assert status == 200 and result["version"] == 1
    assert (folder / "deployment.yaml.bak").read_bytes() == before
    deployed = yaml.safe_load(deployment.read_bytes())
    assert any(row["webhook_url"] == address and row["target_id"] == "new-hook" for row in deployed["webhooks"])
    assert {"target_id": "new-hook", "sender_type": "FEISHU_WEBHOOK", "conversation_id": chat_id} in (
        deployed["target_conversations"]
    )
    if os.name == "posix":
        assert deployment.stat().st_mode & 0o777 == 0o600
        assert (folder / "deployment.yaml.bak").stat().st_mode & 0o777 == 0o600
    assert applied_rules(folder / "fwd.db").rules[0].targets[0].target_id == "new-hook"
    snapshot = get(configuration)
    assert "synthetic-hook-canary" not in json.dumps(snapshot)

    before_rotation = deployment.read_bytes()
    rotated = {**hook, "webhook_url": address + "-rotated"}
    del rotated["conversation_id"]
    rules = snapshot["rules"]["data"]
    status, result = send(configuration, "POST", path,
        {**cold_body(snapshot, rules), "webhooks": [rotated]}, token=snapshot["token"])
    assert status == 200 and result["version"] == 2
    assert (folder / "deployment.yaml.bak").read_bytes() == before_rotation
    current = yaml.safe_load(deployment.read_bytes())
    assert current["target_conversations"] == deployed["target_conversations"]
    assert len(current["webhooks"]) == len(deployed["webhooks"])
    assert any(row["webhook_url"] == rotated["webhook_url"] for row in current["webhooks"])


@pytest.mark.parametrize(("url", "chat_id", "error"), [
    ("http://example.test/private-canary", "1000000000000000004", "HTTPS"),
    ("https://example.test/private-canary", None, "缺少实际会话映射"),
    ("https://example.test/private-canary", "1000000000000000001", "检测到转发环路"),
])
def test_cold_webhook_preflight_failure_keeps_both_files(folder, url, chat_id, error):
    configuration = editor(folder, cold=True)
    snapshot = get(configuration)
    paths = [folder / "rules.yaml", folder / "deployment.yaml"]
    before = [path.read_bytes() for path in paths]
    rules = snapshot["rules"]["data"]
    rules["rules"][0]["targets"][0]["target_id"] = "new-hook"
    hook = {"target_id": "new-hook", "webhook_url": url, "conversation_id": chat_id}
    status, result = send(configuration, "POST", "/api/config/save-apply",
        {**cold_body(snapshot, rules), "webhooks": [hook]}, token=snapshot["token"])
    assert status == 422 and error in result["error"]
    assert "private-canary" not in json.dumps(result)
    assert [path.read_bytes() for path in paths] == before
    assert not any(path.with_suffix(".yaml.bak").exists() for path in paths)
    assert not (folder / "fwd.db").exists()


def test_cold_webhook_rolls_back_deployment_and_rules_if_apply_fails(folder, monkeypatch):
    configuration = editor(folder, cold=True)
    snapshot = get(configuration)
    deployment = folder / "deployment.yaml"
    rules_path = folder / "rules.yaml"
    before = deployment.read_bytes(), rules_path.read_bytes()
    rules = snapshot["rules"]["data"]
    rules["rules"][0]["targets"][0]["target_id"] = "new-hook"
    hook = {"target_id": "new-hook", "webhook_url": "https://example.test/private-canary",
            "conversation_id": "1000000000000000004"}

    async def fail(*_):
        assert before[0] != deployment.read_bytes()
        assert before[1] != rules_path.read_bytes()
        raise sqlite3.OperationalError("fixture interrupted apply")

    monkeypatch.setattr(cli.ConfigService, "apply", fail)
    status, _ = send(configuration, "POST", "/api/config/save-apply",
        {**cold_body(snapshot, rules), "webhooks": [hook]}, token=snapshot["token"])
    assert status == 503
    assert (deployment.read_bytes(), rules_path.read_bytes()) == before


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


@pytest.mark.parametrize("host", ["127.0.0.1:8766", "localhost:8766", "localhost:9123"])
def test_wildcard_listener_allows_mapped_loopback_origin(folder, host):
    configuration = editor(folder, origin="http://0.0.0.0:8765")
    request_origin = f"http://{host}"
    headers = (("Origin", request_origin), ("Referer", request_origin + "/"))
    status, data = send(configuration, "GET", "/api/config", host=host, extra=headers)
    assert status == 200 and data["token"] == configuration.token
    status, data = send(
        configuration, "POST", "/api/control/restart",
        {"revisions": {key: data[key]["revision"] for key in ("rules", "deployment", "env")}},
        host=host, extra=headers, token=configuration.token,
    )
    assert status == 409 and data["code"] == "restart_unavailable"


@pytest.mark.parametrize(
    "host, headers, valid_token",
    [
        ("0.0.0.0:8766", (), True),
        ("localhost.attacker.invalid:8766", (), True),
        ("localhost:65536", (), True),
        ("localhost:8766", (("Host", "localhost:8766"),), True),
        ("localhost:8766", (("Origin", "http://localhost:8765"),), True),
        ("localhost:8766", (("Referer", "http://127.0.0.1:8766/"),), True),
        ("localhost:8766", (("Sec-Fetch-Site", "cross-site"),), True),
        ("localhost:8766", (), False),
    ],
)
def test_wildcard_listener_keeps_host_origin_and_token_checks(folder, host, headers, valid_token):
    configuration = editor(folder, origin="http://0.0.0.0:8765")
    status, _ = send(
        configuration, "POST", "/api/control/restart", {},
        host=host, extra=headers, token=configuration.token if valid_token else None,
    )
    assert status == 403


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


@pytest.mark.parametrize("initial", [None, b"# private\r\nOTHER=yes\r\n", b"FEISHU_RECEIPT_HMAC_KEY='' # keep\r\n"])
def test_empty_receipt_key_save_generates_once(folder, initial):
    env = folder / ".env"
    env.unlink()
    if initial is not None:
        env.write_bytes(initial)
    configuration = editor(folder, reference=None)
    snapshot = get(configuration)
    assert env.exists() == (initial is not None)
    name = "FEISHU_RECEIPT_HMAC_KEY"
    status, response = save(configuration, snapshot, "env", {name: ""})
    assert status == 200
    saved = env.read_bytes()
    key = effective_env(saved.decode(), {})[name]
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
    assert effective_env(saved.decode(), {name: ""})[name] == key
    if initial:
        assert (folder / ".env.bak").read_bytes() == initial
        assert initial.split(b"#", 1)[1] in saved
    if os.name == "posix":
        assert env.stat().st_mode & 0o777 == 0o600
    latest = get(configuration)
    assert key not in json.dumps([response, latest])
    assert save(configuration, latest, "env", {name: ""})[0] == 200
    assert env.read_bytes() == saved


@pytest.mark.parametrize("process_key", [None, "", "process-owned-stable-test-receipt-key"])
def test_daemon_persists_key_in_working_directory_before_start(tmp_path, monkeypatch, process_key):
    name = "FEISHU_RECEIPT_HMAC_KEY"
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("FWD_", "FEISHU_", "ADMIN_")):
            monkeypatch.delenv(key)
    if process_key is not None:
        monkeypatch.setenv(name, process_key)
    observed = []

    async def engine(settings):
        observed.append(settings.receipt_key().decode())

    monkeypatch.setattr(cli, "_daemon", engine)
    runner = CliRunner()
    env = tmp_path / ".env"
    for _ in range(2):
        result = runner.invoke(cli.app, ["run"])
        assert result.exit_code == 0, result.output
        generated = effective_env(env.read_text(encoding="utf-8"), {})[name]
        assert len(generated) == 64 and bytes.fromhex(generated)
        assert generated not in result.output and observed[-1] not in result.output
        assert observed[-1] == (process_key or generated)
    assert observed[0] == observed[1]
    assert not (tmp_path / ".env.bak").exists()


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


@pytest.mark.parametrize("mode", ["systemd", "docker"])
def test_supervised_restart_exit_status_is_explicit(folder, monkeypatch, mode):
    monkeypatch.setenv("FWD_CONSOLE_RESTART_MODE", mode)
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
        cli.os, "execv", lambda *args: pytest.fail("The supervisor should own restart")
    )
    result = CliRunner().invoke(cli.app, ["run", "--console"])
    assert result.exit_code == 75


def _assert_rejected_chinese(folder, configuration, snapshot, name, data, file, field_hint, forbidden=()):
    before = (folder / file).read_bytes()
    status, body = save(configuration, snapshot, name, data)
    assert status == 422 and body["code"] == "invalid_config"
    assert any("\u4e00" <= ch <= "\u9fff" for ch in body["error"]), body
    assert field_hint in body["error"], body
    for token in forbidden:
        assert token not in json.dumps(body)
    assert (folder / file).read_bytes() == before
    assert not (folder / (file + ".bak")).exists()
    assert not (folder / "fwd.db").exists()


@pytest.mark.parametrize(
    "mutate, field_hint, forbidden",
    [
        (
            lambda d: d["webhooks"][0].update(webhook_url="not-a-url-canary"),
            "webhook_url",
            ("not-a-url-canary",),
        ),
        (
            lambda d: d["webhooks"][0].update(webhook_url="ftp://example.invalid/hook"),
            "webhook_url",
            ("ftp://example.invalid/hook",),
        ),
        (
            lambda d: d["webhooks"][0].update(webhook_url="https://example.invalid/bad path"),
            "webhook_url",
            ("https://example.invalid/bad path",),
        ),
        (
            lambda d: d["webhooks"][0].update(
                webhook_url="https://open.feishu.cn/open-apis/bot/hook/legacy-canary"
            ),
            "webhook_url",
            ("legacy-canary",),
        ),
        (
            lambda d: d["webhooks"][0].update(target_id="  "),
            "target_id",
            (),
        ),
        (
            lambda d: d["webhooks"][0].update(sender_account_id="  "),
            "sender_account_id",
            (),
        ),
        (
            lambda d: d.update(app_bot_destinations={"bot": {"receive_id": " "}}),
            "receive_id",
            (),
        ),
        (
            lambda d: d.update(app_bot_destinations={"": {"receive_id": "oc_123"}}),
            "应用机器人目标",
            (),
        ),
        (
            lambda d: d.update(
                real_accounts={
                    "acct": {"user_data_dir": ".", "expected_account_id": "1000000000000000009"}
                }
            ),
            "user_data_dir",
            (),
        ),
        (
            lambda d: d.update(
                real_accounts={
                    "acct": {"user_data_dir": "profile", "expected_account_id": "not19digits"}
                }
            ),
            "expected_account_id",
            ("not19digits",),
        ),
        (
            lambda d: d.update(
                real_accounts={
                    "acct": {"user_data_dir": "profile", "expected_account_id": "1000000000000000009"}
                },
                conversations=[
                    {
                        "target_id": "real",
                        "sender_account_id": "missing_acct",
                        "url": "https://fixture.feishu.cn/next/messenger/",
                        "conversation_id": "1000000000000000010",
                    }
                ],
            ),
            "sender_account_id",
            ("missing_acct",),
        ),
        (
            lambda d: d.update(
                real_accounts={
                    "acct": {"user_data_dir": "profile", "expected_account_id": "1000000000000000009"}
                },
                conversations=[
                    {
                        "target_id": "real",
                        "sender_account_id": "acct",
                        "url": "https://example.invalid/other",
                        "conversation_id": "1000000000000000010",
                    }
                ],
            ),
            "url",
            ("example.invalid",),
        ),
        (
            lambda d: d.update(
                real_accounts={
                    "acct": {"user_data_dir": "profile", "expected_account_id": "1000000000000000009"}
                },
                conversations=[
                    {
                        "target_id": "real",
                        "sender_account_id": "acct",
                        "url": "https://fixture.feishu.cn/next/messenger/",
                        "conversation_id": "bad_cid",
                    }
                ],
            ),
            "conversation_id",
            ("bad_cid",),
        ),
        (
            lambda d: d.update(feishu_home_url="https://example.invalid/other"),
            "feishu_home_url",
            ("example.invalid",),
        ),
        (
            lambda d: d.update(source_conversations={"s": ""}),
            "conversation_id",
            (),
        ),
        (
            lambda d: d["target_conversations"][0].update(conversation_id=" "),
            "conversation_id",
            (),
        ),
    ],
)
def test_deployment_validation_rejects_illegal_inputs_with_chinese_reason(
    folder, mutate, field_hint, forbidden
):
    configuration = editor(folder)
    snapshot = get(configuration)
    data = copy.deepcopy(snapshot["deployment"]["data"])
    mutate(data)
    _assert_rejected_chinese(
        folder, configuration, snapshot, "deployment", data, "deployment.yaml", field_hint, forbidden
    )


@pytest.mark.parametrize(
    "mutate, field_hint",
    [
        (lambda r: r["sources"][0].update(source_id=""), "source_id"),
        (lambda r: r["sources"][0].update(source_id="bad source"), "source_id"),
        (lambda r: r["rules"][0].update(customer_id=""), "customer_id"),
        (lambda r: r["customers"][0].update(customer_name="   "), "customer_name"),
        (lambda r: r["rules"][0].update(rule_id="bad rule"), "rule_id"),
        (lambda r: r["rules"][0]["targets"][0].update(target_id=" "), "target_id"),
        (lambda r: r["sources"][0].update(target_endpoint=" "), "target_endpoint"),
        (lambda r: r["sources"][0].update(target_endpoint="bad endpoint"), "target_endpoint"),
        (lambda r: r["rules"][0]["targets"][0].update(sender_account_id="  "), "sender_account_id"),
        (lambda r: r["sources"][0].update(auth_profile_path="   "), "auth_profile_path"),
        (lambda r: r["rules"][0]["targets"][0].update(sender_type="BAD"), "sender_type"),
        (lambda r: r["sources"][0].update(source_type="BAD"), "source_type"),
        (lambda r: r["rules"][0].update(dispatch_mode="BAD"), "dispatch_mode"),
        (lambda r: r["rules"][0].update(status="ON"), "status"),
        (lambda r: r["rules"][0].update(allow_image="true"), "allow_image"),
        (lambda r: r["rules"][0].update(allow_image=1), "allow_image"),
        (lambda r: r["rules"][0].update(allow_image=None), "allow_image"),
        (lambda r: r["rules"][0].update(include_keywords="BTC"), "include_keywords"),
        (lambda r: r["rules"][0].update(include_keywords=[123]), "包含关键词"),
        (lambda r: r["rules"][0].update(include_keywords=["   "]), "包含关键词"),
        (lambda r: r["rules"][0].update(speaker_whitelist=["\t"]), "发言人白名单"),
        (lambda r: r["sources"][0].update(own_account_ids=["bad id"]), "自有账号 ID"),
        (lambda r: r["sources"][0].update(own_account_ids=[" "]), "自有账号 ID"),
        (lambda r: r["sources"][0].update(heartbeat_interval_sec=0), "heartbeat_interval_sec"),
        (lambda r: r["sources"][0].update(heartbeat_interval_sec=-5), "heartbeat_interval_sec"),
        (lambda r: r["sources"][0].update(heartbeat_interval_sec="30"), "heartbeat_interval_sec"),
        (lambda r: r["sources"][0].update(heartbeat_interval_sec=True), "heartbeat_interval_sec"),
        (lambda r: r["sources"][0].update(silent_alert_hours=0), "silent_alert_hours"),
        (lambda r: r["rules"][0].update(serial_interval_ms=-1), "serial_interval_ms"),
        (lambda r: r["rules"][0].update(serial_interval_ms="fast"), "serial_interval_ms"),
        (lambda r: r["sources"][0].update(active_window="EVERYDAY"), "active_window"),
        (lambda r: r["sources"][0].update(active_window="MON-FRI 23:00-08:00"), "active_window"),
        (lambda r: r["rules"][0].update(targets=[]), "投递目标"),
    ],
)
def test_rules_validation_rejects_illegal_inputs_and_preserves_literal_keywords(
    folder, mutate, field_hint
):
    configuration = editor(folder)
    snapshot = get(configuration)
    data = copy.deepcopy(snapshot["rules"]["data"])
    mutate(data)
    _assert_rejected_chinese(
        folder, configuration, snapshot, "rules", data, "rules.yaml", field_hint
    )


def test_rules_preserves_literal_keyword_padding_on_valid_save(folder):
    configuration = editor(folder)
    snapshot = get(configuration)
    data = copy.deepcopy(snapshot["rules"]["data"])
    data["rules"][0]["include_keywords"] = [" BTC "]
    status, _ = save(configuration, snapshot, "rules", data)
    assert status == 200
    assert get(configuration)["rules"]["data"]["rules"][0]["include_keywords"] == [" BTC "]


@pytest.mark.parametrize(
    "updates, field_hint, forbidden",
    [
        ({"ADMIN_SMTP_PORT": "abc"}, "ADMIN_SMTP_PORT", ()),
        ({"ADMIN_SMTP_PORT": "0"}, "ADMIN_SMTP_PORT", ()),
        ({"ADMIN_SMTP_PORT": "65536"}, "ADMIN_SMTP_PORT", ()),
        ({"ADMIN_SMTP_PORT": 587}, "ADMIN_SMTP_PORT", ()),
        ({"FEISHU_MEMORY_LIMIT_BYTES": "lots"}, "FEISHU_MEMORY_LIMIT_BYTES", ()),
        ({"FEISHU_MEMORY_LIMIT_BYTES": "1024"}, "FEISHU_MEMORY_LIMIT_BYTES", ()),
        ({"FEISHU_MEMORY_LIMIT_BYTES": "99999999999999"}, "FEISHU_MEMORY_LIMIT_BYTES", ()),
        ({"ADMIN_SMTP_TLS_MODE": "true"}, "ADMIN_SMTP_TLS_MODE", ()),
        ({"ADMIN_SMTP_TLS_MODE": "1"}, "ADMIN_SMTP_TLS_MODE", ()),
        ({"ADMIN_SMTP_TLS_MODE": "ssl"}, "ADMIN_SMTP_TLS_MODE", ()),
        ({"ADMIN_SMTP_TLS_MODE": True}, "ADMIN_SMTP_TLS_MODE", ()),
        ({"ADMIN_EMAIL_TO": "nobody"}, "ADMIN_EMAIL_TO", ()),
        ({"ADMIN_EMAIL_TO": "user@localhost"}, "ADMIN_EMAIL_TO", ()),
        ({"ADMIN_EMAIL_FROM": "a,b@example.com"}, "ADMIN_EMAIL_FROM", ()),
        ({"ADMIN_SMTP_HOST": "::::"}, "ADMIN_SMTP_HOST", ()),
        ({"ADMIN_SMTP_HOST": "bad host"}, "ADMIN_SMTP_HOST", ()),
        ({"ADMIN_SMTP_HOST": "1.2.3.4.5"}, "ADMIN_SMTP_HOST", ()),
        ({"ADMIN_FEISHU_WEBHOOK_URL": "not-a-url"}, "ADMIN_FEISHU_WEBHOOK_URL", ()),
        (
            {"ADMIN_FEISHU_WEBHOOK_URL": "http://insecure.example/hook"},
            "ADMIN_FEISHU_WEBHOOK_URL",
            ("http://insecure.example/hook",),
        ),
        (
            {"FEISHU_DELIVERY_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/hook/v1-canary"},
            "FEISHU_DELIVERY_WEBHOOK_URL",
            ("v1-canary",),
        ),
        (
            {"FEISHU_WEB_HOME_URL": "https://feishu.cn/other"},
            "FEISHU_WEB_HOME_URL",
            ("https://feishu.cn/other",),
        ),
        ({"FWD_MEDIA_ROOT": "   "}, "FWD_MEDIA_ROOT", ()),
        ({"FWD_LOG_PATH": " logs/fwd.log "}, "FWD_LOG_PATH", ()),
        ({"ADMIN_SMTP_PASSWORD": "   "}, "ADMIN_SMTP_PASSWORD", ()),
        ({"FEISHU_APP_ID": "cli bad!"}, "FEISHU_APP_ID", ()),
    ],
)
def test_env_validation_enforces_types_ranges_and_clearable_numbers(
    folder, updates, field_hint, forbidden
):
    configuration = editor(folder)
    snapshot = get(configuration)
    _assert_rejected_chinese(
        folder, configuration, snapshot, "env", updates, ".env", field_hint, forbidden
    )


def test_env_malformed_request_returns_400_and_empty_port_clears_assignment(folder):
    (folder / ".env").write_text("FWD_DEPLOYMENT=deployment.yaml\nADMIN_SMTP_PORT=587\n", encoding="utf-8")
    configuration = editor(folder)
    snapshot = get(configuration)
    before = (folder / ".env").read_bytes()
    for bad_body in ({"revision": snapshot["env"]["revision"]}, {"revision": snapshot["env"]["revision"], "data": ["not-dict"]}):
        status, body = send(
            configuration,
            "POST",
            "/api/config/env",
            bad_body,
            token=snapshot["token"],
            extra=(("Origin", ORIGIN), ("Referer", ORIGIN + "/")),
        )
        assert status == 400 and body["code"] == "bad_request"
        assert (folder / ".env").read_bytes() == before
        assert not (folder / ".env.bak").exists()

    status, _ = save(configuration, snapshot, "env", {"ADMIN_SMTP_PORT": ""})
    assert status == 200
    assert "ADMIN_SMTP_PORT" not in effective_env((folder / ".env").read_text(encoding="utf-8"), {})


@pytest.mark.parametrize("initial,updates,hint", [
    ("", {"ADMIN_SMTP_PORT": "587"}, "ADMIN_SMTP_HOST"),
    ("ADMIN_SMTP_TLS_MODE=obsolete\n", {}, "ADMIN_SMTP_TLS_MODE"),
    ("ADMIN_FEISHU_WEBHOOK_URL=https://ops.invalid/hook\n", {"ADMIN_EMAIL_TO": "ops@example.org"}, "ADMIN_EMAIL_FROM"),
    ("ADMIN_SMTP_HOST=mail.invalid\nADMIN_SMTP_PORT=587\nADMIN_EMAIL_FROM=a@example.org\nADMIN_EMAIL_TO=b@example.org\n",
     {"ADMIN_SMTP_PASSWORD": "synthetic-private-value"}, "ADMIN_SMTP_USERNAME"),
])
def test_env_save_validates_complete_candidate_before_writing_generated_key(folder, initial, updates, hint):
    env = folder / ".env"
    env.write_text(initial, encoding="utf-8")
    configuration = editor(folder, reference=None)
    _assert_rejected_chinese(
        folder, configuration, get(configuration), "env", updates, ".env", hint, ("synthetic-private-value",)
    )


@pytest.mark.parametrize("webhook,smtp", [(False, False), (True, False), (False, True), (True, True)])
def test_env_save_allows_each_complete_channel_independently(folder, webhook, smtp):
    (folder / ".env").unlink()
    updates = {"FEISHU_RECEIPT_HMAC_KEY": ""}
    if webhook:
        updates["ADMIN_FEISHU_WEBHOOK_URL"] = "https://ops.example.org/secret"
    if smtp:
        updates.update(ADMIN_SMTP_HOST="mail.example.org", ADMIN_SMTP_PORT="587",
                       ADMIN_EMAIL_FROM="from@example.org", ADMIN_EMAIL_TO="to@example.org")
    configuration = editor(folder, reference=None)
    status, _ = save(configuration, get(configuration), "env", updates)
    assert status == 200
    values = effective_env((folder / ".env").read_text(encoding="utf-8"), {})
    assert bool(values.get("ADMIN_FEISHU_WEBHOOK_URL")) == webhook
    assert bool(values.get("ADMIN_SMTP_HOST")) == smtp


def test_automatic_login_uses_only_business_owner_or_first_success(folder, monkeypatch):
    configuration = editor(folder)
    configuration._hot_apply = lambda operation, _: operation()
    started = []
    monkeypatch.setattr(configuration._profile_logins, "start", lambda *args: started.append(args) or "job")
    path = folder / "rules.yaml"
    path.write_text(RULES.replace("customers:", "customers:\n  - {customer_id: spare, customer_name: Empty, status: ENABLED}"),
                    encoding="utf-8")
    config = get(configuration)
    assert config["single_customer"] == "demo"

    def login(body):
        return send(configuration, "POST", "/api/config/profile-login", body, token=config["token"])

    assert login({})[1]["customer_id"] == "demo"
    assert started[0][0].startswith("feishu_")
    assert started[0][1] == "https://www.feishu.cn/next/messenger/"
    assert login({"relogin": "unregistered"})[0] == 400
    assert len(get(configuration)["rules"]["data"]["customers"]) == 2
    (folder / "deployment.yaml").write_text(
        "feishu_profiles: {second: {user_data_dir: other, customer_id: spare}}\n", encoding="utf-8"
    )
    assert get(configuration)["single_customer"] is None
    assert login({})[0] == 400
    (folder / "deployment.yaml").write_text("{}\n", encoding="utf-8")
    path.unlink()
    assert get(configuration)["single_customer"] == ""
    assert login({})[1]["customer_id"].startswith("customer_")
    assert started[1][0] != started[0][0]
    assert not path.exists()  # Cancelled login creates no customer.


@pytest.mark.parametrize("action", ["status", "cancel"])
def test_qr_job_poll_does_not_open_files_during_login_commit(folder, monkeypatch, action):
    configuration = editor(folder, cold=True)
    path = "/api/config/profile-login/" + action
    monkeypatch.setattr(configuration, "_files", lambda: pytest.fail("configuration read during login commit"))
    assert send(configuration, "POST", path, {"job": "missing"})[0] == 403
    assert send(configuration, "POST", path, {}, token=configuration.token)[0] == 400
    assert send(configuration, "POST", path, {"job": "missing"}, token=configuration.token)[0] == 404
