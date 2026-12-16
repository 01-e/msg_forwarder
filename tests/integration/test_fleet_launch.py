import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from fwd.cli import fleet_admin

ROOT = Path(__file__).resolve().parents[2]


def test_occupied_port(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["fleet", "--open-browser"])
    monkeypatch.setattr(
        fleet_admin.webbrowser,
        "open_new_tab",
        lambda *_: pytest.fail("opened wrong service"),
    )
    monkeypatch.setattr(fleet_admin.signal, "signal", lambda *_: None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        monkeypatch.setattr(fleet_admin, "PORT", sock.getsockname()[1])
        assert fleet_admin.main() == 1


def test_launch_from_elsewhere(tmp_path):
    repo = tmp_path / "with spaces"
    (repo / "scripts").mkdir(parents=True)
    env = os.environ.copy()
    env["PATH"] = str(repo) + os.pathsep + env["PATH"]
    if os.name == "nt":
        path = repo / "start_fleet_admin.bat"
        shutil.copyfile(ROOT / path.name, path)
        (repo / "uv.cmd").write_text(
            "@echo off\ncd > cwd.txt\necho %* > args.txt\nexit /b 0\n"
        )
        (repo / "docker.cmd").write_text("@exit /b 0\n")
        command = ["cmd.exe", "/d", "/c", "call", str(path)]
    else:
        path = repo / "scripts/start_fleet_admin.sh"
        shutil.copyfile(ROOT / "scripts" / path.name, path)
        for name, content in {
            "docker": "exit 0",
            "uv": 'echo "$PWD/python"',
            "python": 'pwd > cwd.txt\necho "$*" > args.txt\necho fleet_ready\nsleep 2',
        }.items():
            program = repo / name
            program.write_text("#!/bin/sh\n" + content + "\n")
            program.chmod(0o700)
        command = ["bash", str(path)]
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=15,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stdout
    assert Path((repo / "cwd.txt").read_text(encoding="utf8").strip()) == repo
    args = (repo / "args.txt").read_text().strip()
    assert "-m fwd.cli.fleet_admin" in args
    if os.name == "nt":
        assert "--open-browser" in args and "--locked" in args
    else:
        assert b"127.0.0.1:8700" in result.stdout
        (log,) = (repo / "deploy/docker/clients").glob("*.log")
        assert log.stat().st_mode & 0o077 == 0
        env["PATH"] = "/usr/bin:/bin"
        if not shutil.which("uv", path=env["PATH"]):
            assert (
                subprocess.run(
                    command, cwd=tmp_path, env=env, capture_output=True, timeout=5
                ).returncode
                != 0
            )
