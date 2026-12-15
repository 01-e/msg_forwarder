import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from fwd.cli import main, runtime_reset

ROOT = Path(__file__).resolve().parents[2]


def test_systemd_uses_installed_entry_and_private_config():
    service = (ROOT / "deploy/fwd.service.example").read_text(encoding="utf-8")
    for line in (
        "User=fwd", "Group=fwd", "WorkingDirectory=/srv/fwd_runtime/config",
        "EnvironmentFile=/srv/fwd_runtime/config/.env",
        'Environment="PLAYWRIGHT_BROWSERS_PATH=/srv/fwd_runtime/browsers"',
        "ExecStart=/srv/msg_forwarder/.venv/bin/fwd run", "RestartForceExitStatus=75", "UMask=0077",
    ):
        assert line in service.splitlines()
    assert "PYTHONPATH" not in service


def test_seed_is_repeatable_and_preserves_private_files(tmp_path):
    if os.name == "nt":
        git = shutil.which("git")
        bash = Path(git).resolve().parents[1] / "bin/bash.exe" if git else None
    else:
        bash = shutil.which("bash")
    if not bash or not Path(bash).is_file():
        pytest.skip("Bash is required for the Linux initializer")
    project = tmp_path / "project"
    config = tmp_path / "config"
    project.mkdir()
    config.mkdir()
    # Windows checkouts can use CRLF. Exercise the Bash source as installed on Linux.
    script = project / "deploy.sh"
    script.write_bytes((ROOT / "scripts/deploy.sh").read_bytes().replace(b"\r\n", b"\n"))
    for name in (".env.example", "rules.yaml.example"):
        shutil.copyfile(ROOT / name, project / name)
    command = [str(bash), "project/deploy.sh", "--init-config", "../project", "config"]
    subprocess.run(command, check=True, cwd=tmp_path)
    assert yaml.safe_load((config / "rules.yaml").read_bytes()) == {"customers": [], "sources": [], "rules": []}
    assert yaml.safe_load((config / "deployment.yaml").read_bytes()) == {}
    if os.name == "posix":
        for path in config.iterdir():
            assert path.stat().st_mode & 0o777 == 0o600
    for path in config.iterdir():
        path.write_bytes(b"operator configuration\n")
    subprocess.run(command, check=True, cwd=tmp_path)
    assert all(path.read_bytes() == b"operator configuration\n" for path in config.iterdir())


@pytest.mark.parametrize("fail_seed", [False, True])
def test_runtime_reset_preserves_scope_and_recreates_empty_templates(tmp_path, monkeypatch, fail_seed):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    for name in ("config", "data", "logs", "profiles"):
        directory = runtime / name
        directory.mkdir(mode=0o700)
        (directory / "old").write_text(name)
    lock = runtime / "data/fwd.db.engine.lock"
    lock.touch()
    neighbor = tmp_path / "other-instance"
    project = tmp_path / "image"
    neighbor.write_text("retain")
    try:
        (runtime / "profiles/escape").symlink_to(neighbor)
    except OSError:
        pass

    def seed(command, **kwargs):
        assert command[-3:] == ["--init-config", str(project), str(runtime / "config")]
        (runtime / "config/.env").write_text("FEISHU_RECEIPT_HMAC_KEY=\n")
        if fail_seed:
            raise subprocess.CalledProcessError(1, command)
        (runtime / "config/rules.yaml").write_text("customers: []\nsources: []\nrules: []\n")
        (runtime / "config/deployment.yaml").write_text("{}\n")

    monkeypatch.setattr(runtime_reset.subprocess, "run", seed)
    if fail_seed:
        with pytest.raises(subprocess.CalledProcessError):
            runtime_reset.reset_files(runtime, lock, project)
        assert not (runtime / "config/.env").exists()
        assert all((runtime / name / "old").read_text() == name for name in ("config", "data", "logs", "profiles"))
    else:
        runtime_reset.reset_files(runtime, lock, project)
        assert yaml.safe_load((runtime / "config/rules.yaml").read_text()) == {"customers": [], "sources": [], "rules": []}
        assert (runtime / "config/deployment.yaml").read_text() == "{}\n"
        assert not list((runtime / "profiles").iterdir()) and not list((runtime / "logs").iterdir())
        assert set((runtime / "data").iterdir()) == {lock}
    assert lock.is_file() and neighbor.read_text() == "retain"


def test_runtime_reset_cli_requires_yes(monkeypatch):
    called = []

    async def request(notify):
        called.append(True)
        notify("reset complete")

    monkeypatch.setattr(runtime_reset, "request_reset", request)
    runner = CliRunner()
    assert runner.invoke(main.app, ["reset-runtime"]).exit_code == 2
    assert not called
    result = runner.invoke(main.app, ["reset-runtime", "--yes"])
    assert result.exit_code == 0 and "reset complete" in result.output and called == [True]
