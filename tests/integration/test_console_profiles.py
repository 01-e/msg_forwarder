"""Profile discovery and QR login through the authenticated cold-console routes."""

import asyncio
import base64
import time
from threading import Event

import pytest
import yaml
from test_console_configuration import RULES, cold_body, editor, get, send

from fwd.adapters.config_files import engine_lock, file_lock
from fwd.application.config_service import ConfigError
from fwd.cli import console_profiles, feishu_chats, feishu_login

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
        assert request(config, "profile-login", {"name": "../outside", "home": HOME})[0] == 422
        with file_lock(engine_lock(root / "fwd.db")):
            assert request(config, "profile-login", {"name": "blocked", "home": HOME})[0] == 409
        status, response = request(config, "profile-login", {"name": "feishu_source", "home": HOME})
        assert status == 202
        job = response["job"]
        assert send(config, "POST", "/api/config/profile-login/status", {"job": job})[0] == 403
        assert base64.b64decode(wait_for(config, job, "qr_ready")["qr"]) == PNG
        assert request(config, "profile-login", {"name": "second", "home": HOME})[0] == 409
        scanned.set()
        done = wait_for(config, job, "succeeded")
        assert done["profile"] == "../profiles/feishu_source" and done["qr"] == ""
        profile = console_profiles.verified_profile(tmp_path / "profiles" / "feishu_source")
        assert profile is not None and profile.account == ACCOUNT
        assert HOME in (root / ".env").read_text(encoding="utf-8")

        snapshot = get(config)
        rules = snapshot["rules"]["data"]
        rules["rules"][0]["targets"] = [
            {"target_id": "receiver", "sender_type": "FEISHU_REAL_ACCOUNT", "sender_account_id": "qr-sender"},
        ]
        status, _ = request(config, "save-apply", {**cold_body(snapshot, rules), "bindings": [{
            "target_id": "receiver", "sender_account_id": "qr-sender", "profile": done["profile"],
            "conversation_id": "1000000000000000002", "url": HOME,
        }]})
        assert status == 200
        deployed = yaml.safe_load((root / "deployment.yaml").read_bytes())
        assert deployed["real_accounts"]["qr-sender"] == {
            "user_data_dir": "../profiles/feishu_source", "expected_account_id": ACCOUNT,
        }
        assert "profile" not in deployed["conversations"][0]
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
        status, response = request(config, "profile-login", {"name": directory.name})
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
