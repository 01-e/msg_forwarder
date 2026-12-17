"""Profile discovery and QR login through the authenticated cold-console routes."""

import asyncio
import base64
import time
from contextlib import AsyncExitStack
from threading import Event

import httpx
import pytest
import yaml
from test_console_configuration import RULES, cold_body, editor, get, send

from fwd.adapters.config_files import engine_lock, file_lock
from fwd.adapters.senders import feishu_real_acct
from fwd.application.config_service import ConfigError
from fwd.cli import console_profiles, feishu_chats, feishu_login, main
from fwd.cli.deployment_config import load_deployment_yaml
from fwd.domain.models import ForwardTarget, SenderType

HOME = "https://tenant.feishu.cn/next/messenger/"
ACCOUNT = "1000000000000000042"
PNG = b"\x89PNG\r\n\x1a\nfixture"


def request(config, path, data):
    return send(config, "POST", "/api/config/" + path, data, token=config.token)


def wait_for(config, job, state):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, data = request(config, "profile-login/status", {"job": job})
        assert status == 200
        if data["state"] == state:
            return data
        assert data["state"] in {"starting", "qr_ready"}, data
        time.sleep(0.02)
    raise AssertionError(f"Login never reached {state}")


def test_scans_runtime_directory_and_resolves_registered_sender_relative_to_yaml(tmp_path):
    root = tmp_path / "config"
    nested = root / "settings"
    nested.mkdir(parents=True)
    (root / ".env").write_text("FWD_DEPLOYMENT=settings/deployment.yaml\n", encoding="utf-8")
    (root / "rules.yaml").write_text(RULES, encoding="utf-8")
    (nested / "deployment.yaml").write_text(
        f'real_accounts:\n  named-sender:\n    user_data_dir: sender\n    expected_account_id: "{ACCOUNT}"\n',
        encoding="utf-8",
    )
    profile = tmp_path / "profiles" / "new-account"
    profile.mkdir(parents=True)
    (profile.parent / "README.txt").write_text("ignored", encoding="utf-8")
    console_profiles.record_login(profile, HOME, ACCOUNT)
    config = editor(root, reference="settings/deployment.yaml", cold=True)

    status, data = request(config, "profiles", {})
    assert status == 200
    rows = {row["path"]: row for row in data["profiles"]}
    assert set(rows) == {"../profiles/new-account", "profile", "settings/sender"}
    assert rows["../profiles/new-account"]["logged_in"] and rows["../profiles/new-account"]["sender_verified"]
    assert not rows["profile"]["logged_in"]
    assert data["sender_paths"] == {"named-sender": "settings/sender"}
    assert ACCOUNT not in repr(data)


def test_qr_login_verifies_profile_and_can_register_real_sender(tmp_path, monkeypatch):
    root = tmp_path / "config"
    root.mkdir()
    (root / "rules.yaml").write_text(RULES, encoding="utf-8")
    (root / "deployment.yaml").write_text("{}\n", encoding="utf-8")
    (root / ".env").write_text("FWD_DEPLOYMENT=deployment.yaml\n", encoding="utf-8")
    config = editor(root, cold=True)
    scanned = Event()

    async def login(directory, home, publish):
        assert directory == tmp_path / "profiles" / "feishu_source"
        assert home == HOME
        publish(PNG)
        while not scanned.is_set():
            await asyncio.sleep(0.02)
        return HOME, ACCOUNT

    monkeypatch.setattr(feishu_login, "login_web", login)
    monkeypatch.setattr(feishu_chats, "profile_busy", lambda _: False)
    try:
        owner = {"home": HOME, "customer_id": "demo"}
        assert request(config, "profile-login", {"name": "missing-owner", "home": HOME})[0] == 400
        assert request(config, "profile-login", {"name": "../outside", **owner})[0] == 422
        with file_lock(engine_lock(root / "fwd.db")):
            assert request(config, "profile-login", {"name": "blocked", **owner})[0] == 409
        status, response = request(config, "profile-login", {"name": "feishu_source", **owner})
        assert status == 202
        job = response["job"]
        assert send(config, "POST", "/api/config/profile-login/status", {"job": job})[0] == 403
        assert base64.b64decode(wait_for(config, job, "qr_ready")["qr"]) == PNG
        assert request(config, "profile-login", {"name": "second", **owner})[0] == 409
        scanned.set()
        done = wait_for(config, job, "succeeded")
        assert done["profile"] == "../profiles/feishu_source" and done["qr"] == ""
        profile = console_profiles.verified_profile(tmp_path / "profiles" / "feishu_source")
        assert profile is not None and profile.account == ACCOUNT
        assert HOME in (root / ".env").read_text(encoding="utf-8")
        initial_deployment = yaml.safe_load((root / "deployment.yaml").read_bytes())
        assert initial_deployment["feishu_profiles"]["feishu_source"]["customer_id"] == "demo"
        assert initial_deployment["real_accounts"]["feishu_source"]["expected_account_id"] == ACCOUNT

        snapshot = get(config)
        rules = snapshot["rules"]["data"]
        rules["sources"][0]["auth_profile_path"] = done["profile"]
        rules["rules"][0]["targets"] = [
            {"target_id": "receiver", "sender_type": "FEISHU_REAL_ACCOUNT", "sender_account_id": "feishu_source"},
        ]
        status, _ = request(config, "save-apply", {**cold_body(snapshot, rules), "bindings": [{
            "target_id": "receiver", "sender_account_id": "feishu_source", "profile": done["profile"],
            "conversation_id": "1000000000000000002", "url": HOME,
        }]})
        assert status == 200
        deployed = yaml.safe_load((root / "deployment.yaml").read_bytes())
        assert deployed["real_accounts"]["feishu_source"] == {
            "user_data_dir": "../profiles/feishu_source", "expected_account_id": ACCOUNT,
        }
        assert "profile" not in deployed["conversations"][0]
        profiles = request(config, "profiles", {})[1]["profiles"]
        active = next(row for row in profiles if row["path"] == done["profile"])
        assert active["customer_id"] == "demo" and active["collecting"] and active["sending"]
    finally:
        config.close()


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_incomplete_qr_login_cleans_only_new_profiles(tmp_path, monkeypatch, existing, outcome):
    root = tmp_path / "config"
    root.mkdir()
    directory = tmp_path / "profiles" / "unfinished"
    previous = directory / "previous"
    if existing:
        directory.mkdir(parents=True)
        previous.write_text("keep this existing profile", encoding="utf-8")
    config = editor(root, reference=None, cold=True, overrides={"FEISHU_WEB_HOME_URL": HOME})

    message = "未找到 Playwright Chromium，请检查浏览器安装和 PLAYWRIGHT_BROWSERS_PATH"

    async def login(profile, _home, publish):
        assert profile == directory
        (profile / "Cache").mkdir()
        (profile / "Cache" / "fixture").write_bytes(b"partial Chromium data")
        if outcome == "failed":
            raise ConfigError(message)
        publish(PNG)
        await asyncio.Future()

    monkeypatch.setattr(feishu_login, "login_web", login)
    monkeypatch.setattr(feishu_chats, "profile_busy", lambda _: False)
    try:
        status, response = request(config, "profile-login", {"name": directory.name, "new_customer": "Fixture"})
        assert status == 202
        job = response["job"]
        if outcome == "cancelled":
            wait_for(config, job, "qr_ready")
            assert request(config, "profile-login/cancel", {"job": job})[1]["qr"] == ""
        done = wait_for(config, job, outcome)
        assert done["qr"] == "" and done["profile"] is None
        assert done["message"] == (message if outcome == "failed" else "")
        assert console_profiles.verified_profile(directory) is None
        assert directory.exists() is existing
        if existing:
            assert previous.read_text(encoding="utf-8") == "keep this existing profile"
        assert bool(request(config, "profiles", {})[1]["profiles"]) is existing
        with file_lock(engine_lock(root / "fwd.db")):
            pass
    finally:
        config.close()


def test_profile_status_is_cleared_after_a_detected_logout(tmp_path, monkeypatch):
    root = tmp_path / "config"
    root.mkdir()
    directory = tmp_path / "profiles" / "expired"
    directory.mkdir(parents=True)
    console_profiles.record_login(directory, HOME, ACCOUNT)
    config = editor(root, reference=None, cold=True, overrides={"FEISHU_WEB_HOME_URL": HOME})

    async def logged_out(*_args, **_kwargs):
        raise feishu_chats.ProfileLoginRequired("fixture logged out")

    monkeypatch.setattr(feishu_chats, "read_visible", logged_out)
    code, result = request(config, "chats", {"profile": "../profiles/expired"})
    assert code == 422 and "配置台的扫码登录" in result["error"]
    assert request(config, "profiles", {})[1]["profiles"][0]["logged_in"] is False


def test_conversation_switch_is_canonical_and_refuses_other_rule_conflicts(tmp_path):
    root = tmp_path / "config"
    root.mkdir()
    (root / ".env").write_text("FWD_DEPLOYMENT=deployment.yaml\n", encoding="utf-8")
    rules = yaml.safe_load(RULES)
    first_chat = "1000000000000000002"
    real = {"target_id": "receiver", "sender_type": "FEISHU_REAL_ACCOUNT", "sender_account_id": "a"}
    rules["rules"][0]["targets"] = [real]
    rules["rules"].append({**rules["rules"][0], "rule_id": "other-route", "targets": [dict(real)]})
    (root / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    a = root / "profile"
    b = root / "profile-b"
    other_account = "1000000000000000043"
    for path, account in ((a, ACCOUNT), (b, other_account)):
        path.mkdir()
        console_profiles.record_login(path, HOME, account)
    binding = {"target_id": "receiver", "sender_account_id": "a", "conversation_id": first_chat, "url": HOME}
    path = root / "deployment.yaml"
    path.write_text(yaml.safe_dump({
        "real_accounts": {
            "a": {"user_data_dir": "profile", "expected_account_id": ACCOUNT},
            "b": {"user_data_dir": "profile-b", "expected_account_id": other_account},
        },
        "feishu_profiles": {"b": {"user_data_dir": "profile-b", "customer_id": "demo"}},
        "conversations": [binding],
    }), encoding="utf-8")
    config = editor(root, cold=True, overrides={"FEISHU_WEB_HOME_URL": HOME})
    try:
        snapshot = get(config)
        draft = snapshot["rules"]["data"]
        draft["rules"][0]["targets"] = [{**real, "sender_account_id": "b"}]
        new_binding = {**binding, "sender_account_id": "b"}
        before = path.read_bytes()
        status, message = request(config, "save-apply", {**cold_body(snapshot, draft), "bindings": [new_binding]})
        assert status == 422 and "other-route" in message["error"]
        assert path.read_bytes() == before

        draft["rules"].pop()
        status, _ = request(config, "save-apply", {**cold_body(snapshot, draft), "bindings": [new_binding]})
        assert status == 200
        data = yaml.safe_load(path.read_bytes())
        assert data["conversations"] == [new_binding]
        assert data["retired_conversations"] == [binding]

        snapshot = get(config)
        draft = snapshot["rules"]["data"]
        draft["rules"].clear()
        assert request(config, "save-apply", cold_body(snapshot, draft))[0] == 200
        data = yaml.safe_load(path.read_bytes())
        assert data["conversations"] == []
        assert {row["sender_account_id"] for row in data["retired_conversations"]} == {"a", "b"}

        async def resolve_old_receipt():
            key = "fixture-receipt-key-00000000000000000"
            settings = main.Settings(
                root / "fwd.db", {"FEISHU_RECEIPT_HMAC_KEY": key},
                main.Deployment(**load_deployment_yaml(path)),
            )
            old = ForwardTarget(target_id="receiver", sender_account_id="a", sender_type=SenderType.FEISHU_REAL_ACCOUNT)
            receipt = feishu_real_acct._receipt(key.encode(), old, first_chat, ["1000000000000000044"])
            async with AsyncExitStack() as resources, httpx.AsyncClient() as http:
                routes = main.Routes(settings, http, root, resources)
                with pytest.raises(ConfigError, match="Missing real account target binding"):
                    routes.resolve(old)
                adapter = routes.resolve_mutation(old)
                assert isinstance(adapter, feishu_real_acct.FeishuRealAccountSender)
                target, decoded = adapter._history(old, receipt)
                assert (target.conversation_id, target.url, decoded.ids) == (first_chat, HOME, ["1000000000000000044"])
                assert ".v1." in receipt and not decoded.split_images
                assert adapter._accounts[old.sender_account_id].profile.expected_account_id == ACCOUNT

        asyncio.run(resolve_old_receipt())
    finally:
        config.close()


def test_owner_inference_claim_and_cross_customer_validation(tmp_path):
    path = tmp_path / "deployment.yaml"
    rules = yaml.safe_load(RULES)
    rules["customers"].append({"customer_id": "other", "customer_name": "Other", "status": "ENABLED"})
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    (tmp_path / ".env").write_text(
        f"FWD_DEPLOYMENT=deployment.yaml\nFEISHU_WEB_HOME_URL={HOME}\n", encoding="utf-8",
    )
    path.write_text(yaml.safe_dump({
        "webhooks": [{"target_id": "hook", "webhook_url": "https://example.test/fixture"}],
        "target_conversations": [
            {"target_id": "hook", "sender_type": "FEISHU_WEBHOOK", "conversation_id": "1000000000000000002"},
        ],
    }), encoding="utf-8")
    for profile in (tmp_path / "profile", tmp_path.parent / "profiles" / tmp_path.name):
        profile.mkdir(parents=True)
        console_profiles.record_login(profile, HOME, ACCOUNT)
    config = editor(tmp_path, cold=True)
    try:
        rows = {item["name"]: item for item in request(config, "profiles", {})[1]["profiles"]}
        assert rows["profile"]["customer_id"] == "demo"
        orphan = rows[tmp_path.name]
        assert orphan["customer_id"] is None
        status, _ = request(config, "profile-claim", {"profile": orphan["path"], "customer_id": "other"})
        assert status == 200

        snapshot = get(config)
        draft = snapshot["rules"]["data"]
        draft["rules"][0]["customer_id"] = "other"
        before = (tmp_path / "rules.yaml").read_bytes()
        status, result = request(config, "save-apply", cold_body(snapshot, draft))
        assert status == 422 and "归属该客户" in result["error"]
        assert (tmp_path / "rules.yaml").read_bytes() == before
    finally:
        config.close()


def test_companion_first_scan_persists_implicit_owner_and_relogin_reuses_profile(tmp_path, monkeypatch):
    root = tmp_path / "config"
    root.mkdir()
    (root / "deployment.yaml").write_text("{}\n", encoding="utf-8")
    (root / ".env").write_text("FWD_DEPLOYMENT=deployment.yaml\n", encoding="utf-8")
    config = editor(root)
    config._hot_apply = lambda commit, _: commit()
    entries = []

    async def login(directory, home, publish):
        entries.append((directory, home))
        publish(PNG)
        return HOME, ACCOUNT

    monkeypatch.setattr(feishu_login, "login_web", login)
    monkeypatch.setattr(feishu_chats, "profile_busy", lambda _: False)
    try:
        assert get(config)["single_customer"] == ""
        status, first = request(config, "profile-login", {})
        assert status == 202
        wait_for(config, first["job"], "succeeded")
        owner = first["customer_id"]
        assert get(config)["single_customer"] == owner
        directory, initial = entries[0]
        assert initial == "https://www.feishu.cn/next/messenger/"
        assert directory.parent == tmp_path / "profiles" and directory.name.startswith("feishu_")
        status, second = request(config, "profile-login", {"relogin": directory.name})
        assert status == 202 and second["customer_id"] == owner
        wait_for(config, second["job"], "succeeded")
        assert entries[1] == (directory, HOME)
        assert [row["customer_id"] for row in get(config)["rules"]["data"]["customers"]] == [owner]
        profiles = request(config, "profiles", {})[1]["profiles"]
        assert len(profiles) == 1 and profiles[0]["logged_in"] and profiles[0]["customer_id"] == owner
    finally:
        config.close()
