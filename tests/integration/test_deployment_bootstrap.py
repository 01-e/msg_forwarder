import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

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
