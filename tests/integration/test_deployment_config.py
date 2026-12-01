import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fwd.application.config_service import ConfigError
from fwd.cli import deployment_config as config
from fwd.cli import main as cli
from fwd.domain.models import SenderType

DOCUMENT = """
webhooks:
  - target_id: hook
    webhook_url: https://example.invalid/hook/synthetic-url
    secret: synthetic-signing-value
app_bot_destinations:
  bot:
    receive_id: oc_fixture
real_accounts:
  sender:
    user_data_dir: ../profiles/sender
    expected_account_id: "2000000000000000001"
conversations:
  - target_id: real
    sender_account_id: sender
    url: https://example.feishu.cn/next/messenger/
    conversation_id: "1000000000000000002"
feishu_home_url: https://example.feishu.cn/next/messenger/
source_conversations:
  input: "1000000000000000001"
target_conversations:
  - sender_type: FEISHU_WEBHOOK
    target_id: hook
    conversation_id: "1000000000000000003"
  - sender_type: FEISHU_APP_BOT
    target_id: bot
    conversation_id: "1000000000000000004"
  - sender_type: FEISHU_REAL_ACCOUNT
    target_id: real
    conversation_id: "1000000000000000002"
"""
LEGACY = """from fwd.cli.main import Deployment
from fwd.adapters.senders.feishu_webhook import WebhookEndpoint

deployment = Deployment(webhooks={
    ("hook", ""): WebhookEndpoint(
        webhook_url="https://example.invalid/hook/synthetic-url",
        secret="synthetic-signing-value",
    )
})
"""


@pytest.fixture(autouse=True)
def private_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("FWD_DEPLOYMENT", "FWD_DB_PATH", "FEISHU_WEB_HOME_URL"):
        monkeypatch.delenv(key, raising=False)


def test_load_yaml_preserves_all_data_bindings(tmp_path):
    path = tmp_path / "config" / "deployment.yml"
    path.parent.mkdir()
    path.write_text(DOCUMENT, encoding="utf-8")
    values = config.load_deployment_yaml(path)
    deployment = cli.Deployment(**values)

    assert deployment.webhooks[("hook", "")].secret == "synthetic-signing-value"
    assert deployment.app_bot_destinations["bot"].receive_id_type == "chat_id"
    assert deployment.app_bot_destinations["bot"].receive_id == "oc_fixture"
    assert (
        deployment.real_accounts["sender"].user_data_dir == tmp_path / "profiles/sender"
    )
    assert (
        deployment.conversations[("real", "sender")].conversation_id
        == "1000000000000000002"
    )
    assert deployment.feishu_home_url == "https://example.feishu.cn/next/messenger/"
    assert deployment.source_conversations == {"input": "1000000000000000001"}
    assert (
        deployment.target_conversations[(SenderType.FEISHU_APP_BOT, "bot")]
        == "1000000000000000004"
    )
    assert deployment.sources == {} and deployment.senders == {}

    exported = tmp_path / "export.yaml"
    config.save_deployment_yaml(exported, config.deployment_yaml(deployment))
    assert config.load_deployment_yaml(exported) == values


@pytest.mark.parametrize(
    "contents",
    [
        "[1, 2]",
        "webhooks:\n- target_id: hook",
        "webhooks: {hook: some-url}",
        "webhooks:\n- target_id: 123\n  webhook_url: https://example.invalid",
        "webhooks:\n- target_id: hook\n  webhook_url: https://example.invalid\n  secret: false",
        "webhooks:\n- target_id: hook\n  webhook_url: https://example.invalid\n  bogus: 123",
        "webhooks:\n- {target_id: hook, webhook_url: https://example.invalid}\n"
        "- {target_id: hook, webhook_url: https://other.invalid}",
        "webhooks:\n- {target_id: hook, webhook_url: https://open.feishu.cn/open-apis/bot/hook/old}",
        "real_accounts:\n  worker: {user_data_dir: profile, expected_account_id: not-native}",
        DOCUMENT.replace("sender_account_id: sender", "sender_account_id: missing"),
        DOCUMENT.replace(
            'conversation_id: "1000000000000000002"',
            'conversation_id: "1000000000000000099"',
            1,
        ),
        DOCUMENT.replace("FEISHU_WEBHOOK", "other"),
        "app_bot_destinations:\n  bot: {receive_id: oc_fixture, receive_id_type: open_id}",
        "feishu_home_url: https://example.feishu.cn/not-messenger/",
        "admin_smtp_password: synthetic-cannot-be-displayed",
        "webhooks: []\nwebhooks: []",
        "app_bot_destinations:\n  bot: {receive_id: one, receive_id: two}",
        "webhooks: &x []\nconversations: *x",
        "feishu_home_url: !synthetic another",
        "webhooks: [",
    ],
)
def test_rejects_invalid_yaml_without_disclosing_input(tmp_path, contents):
    path = tmp_path / "deployment.yaml"
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        config.load_deployment_yaml(path)
    assert "synthetic" not in str(error.value)


def test_validates_before_backing_up_and_preserves_original_bytes(tmp_path):
    path = tmp_path / "deployment.yaml"
    backup = tmp_path / "deployment.yaml.bak"
    original = b"# previous format\r\n{}\r\n"
    path.write_bytes(original)
    backup.write_bytes(b"previous backup")

    with pytest.raises(ConfigError):
        config.save_deployment_yaml(path, "sources: invalid")
    assert path.read_bytes() == original
    assert backup.read_bytes() == b"previous backup"

    config.save_deployment_yaml(path, DOCUMENT)
    assert path.read_text(encoding="utf-8") == DOCUMENT
    assert backup.read_bytes() == original
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == backup.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failed_name", ["deployment.yaml.bak", "deployment.yaml"])
def test_atomic_replace_failure_leaves_old_deployment(
    tmp_path, monkeypatch, failed_name
):
    path = tmp_path / "deployment.yaml"
    path.write_text("# current\n{}", encoding="utf-8")
    previous = path.read_bytes()
    replace = os.replace

    def fail_replace(source, target):
        if target.name == failed_name:
            raise OSError("synthetic value that must not be printed")
        replace(source, target)

    monkeypatch.setattr(config.os, "replace", fail_replace)
    with pytest.raises(ConfigError, match="Cannot safely save deployment YAML"):
        config.save_deployment_yaml(path, DOCUMENT)
    assert path.read_bytes() == previous
    assert not list(tmp_path.glob("*.tmp"))
    if failed_name == "deployment.yaml":
        assert (tmp_path / "deployment.yaml.bak").read_bytes() == previous


def test_concurrent_writer_cannot_change_deployment_or_backup(tmp_path):
    path = tmp_path / "deployment.yaml"
    path.write_bytes(b"{}\n")
    lock = tmp_path / "deployment.yaml.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        config._lock_file(descriptor)
        with pytest.raises(ConfigError, match="Cannot safely save deployment YAML"):
            config.save_deployment_yaml(path, DOCUMENT)
        assert path.read_bytes() == b"{}\n"
        assert not (tmp_path / "deployment.yaml.bak").exists()
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("suffix", [".yaml", ".yml"])
def test_apply_and_run_share_yaml_settings(tmp_path, monkeypatch, suffix):
    path = tmp_path / f"active{suffix}"
    path.write_text(DOCUMENT, encoding="utf-8")
    (tmp_path / ".env").write_text(
        "FWD_DEPLOYMENT=missing.yaml\nFEISHU_APP_ID=fixture\nFEISHU_APP_SECRET=synthetic\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FWD_DEPLOYMENT", path.name)
    rules = tmp_path / "rules.yaml"
    rules.write_text(
        """
customers:
  - {customer_id: owner, customer_name: 测试, status: ENABLED}
sources:
  - source_id: input
    source_type: FEISHU_CHAT
    target_endpoint: "1000000000000000001"
    auth_profile_path: profile
rules:
  - customer_id: owner
    source_id: input
    rule_id: example
    dispatch_mode: PARALLEL
    targets:
      - target_id: bot
        sender_type: FEISHU_APP_BOT
        sender_account_id: ""
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(cli.app, ["apply", "-f", str(rules)])
    assert result.exit_code == 0, result.output
    assert result.stdout == "Applied config version 1\n"

    async def check_daemon(settings):
        assert (
            settings.deployment.app_bot_destinations["bot"].receive_id == "oc_fixture"
        )

    monkeypatch.setattr(cli, "_daemon", check_daemon)
    result = runner.invoke(cli.app, ["run"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("reference", ["legacy_probe", "legacy_probe.py"])
def test_cli_preserves_python_bindings_and_warns(tmp_path, monkeypatch, reference):
    (tmp_path / "legacy_probe.py").write_text(LEGACY, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("FWD_DEPLOYMENT", reference)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Legacy Python deployment loaded" in result.stderr
    assert "synthetic-signing-value" not in result.output
    assert (
        cli._settings(None).deployment.webhooks[("hook", "")].secret
        == "synthetic-signing-value"
    )


def test_convert_uses_explicit_source_without_loading_current_deployment(
    tmp_path, monkeypatch
):
    source = tmp_path / "legacy.py"
    source.write_text(LEGACY, encoding="utf-8")
    monkeypatch.setenv("FWD_DEPLOYMENT", "nonexistent.yaml")
    arguments = [
        "convert-deployment",
        "--source",
        source.name,
        "--output",
        "deployment.yml",
    ]
    runner = CliRunner()
    result = runner.invoke(cli.app, arguments)
    assert result.exit_code == 0, result.output
    assert "synthetic-signing-value" not in result.output
    destination = tmp_path / "deployment.yml"
    assert config.load_deployment_yaml(destination)["webhooks"][
        ("hook", "")
    ].secret == ("synthetic-signing-value")
    previous = destination.read_bytes()
    result = runner.invoke(cli.app, arguments)
    assert result.exit_code == 2 and "--overwrite" in result.stderr
    assert destination.read_bytes() == previous
    result = runner.invoke(cli.app, [*arguments, "--overwrite"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "deployment.yml.bak").read_bytes() == previous
    assert source.read_text(encoding="utf-8") == LEGACY


def test_convert_names_all_enabled_python_fields_without_touching_destination(tmp_path):
    source = tmp_path / "advanced.py"
    source.write_text(
        "from fwd.cli.main import Deployment\n"
        "deployment = Deployment("
        "sources={'fixture': object()}, senders={'fixture': object()}, "
        "history=lambda _: None, web_ui=lambda _: None, api_sites={'fixture': object()}, "
        "browser_sites={'fixture': object()}, feishu_pages={'fixture': object()})\n",
        encoding="utf-8",
    )
    target = tmp_path / "deployment.yaml"
    target.write_bytes(b"{}\n")
    result = CliRunner().invoke(
        cli.app,
        [
            "convert-deployment",
            "--source",
            source.name,
            "--output",
            target.name,
            "--overwrite",
        ],
    )
    assert result.exit_code == 2
    assert all(name in result.stderr for name in config.PYTHON_EXTENSIONS)
    assert "fixture" not in result.output
    assert target.read_bytes() == b"{}\n"
    assert not (tmp_path / "deployment.yaml.bak").exists()
    assert not (tmp_path / "deployment.yaml.lock").exists()


def test_module_entrypoint_loads_legacy_deployment(tmp_path):
    source = tmp_path / "legacy.py"
    source.write_text(LEGACY, encoding="utf-8")
    code_dir = Path(__file__).resolve().parents[2] / "src"
    result = subprocess.run(
        [sys.executable, "-m", "fwd.cli.main", "status"],
        env={**os.environ, "PYTHONPATH": str(code_dir), "FWD_DEPLOYMENT": source.name},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Legacy Python deployment loaded" in result.stderr
    assert "synthetic-signing-value" not in result.stdout + result.stderr



def test_convert_does_not_display_diagnostics_from_legacy_module(tmp_path):
    source = tmp_path / "legacy_error.py"
    source.write_text(
        "import logging\n"
        "import sys\n"
        "from fwd.application.config_service import ConfigError\n"
        "sys.stdout.write('stdout-credential-canary')\n"
        "sys.stderr.write('stderr-credential-canary')\n"
        "logging.getLogger('legacy').warning('logging-credential-canary')\n"
        "raise ConfigError('error-credential-canary')\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli.app,
        ["convert-deployment", "--source", source.name, "--output", "deployment.yaml"],
    )
    assert result.exit_code == 2
    assert "Cannot load trusted Python deployment for conversion" in result.stderr
    assert "credential-canary" not in result.output
    assert not (tmp_path / "deployment.yaml").exists()
