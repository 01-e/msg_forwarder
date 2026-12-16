import pytest

from fwd.adapters import fleet_files as files
from fwd.adapters.config_files import LockUnavailable
from fwd.ports.console_config import ConsoleConfigError


@pytest.mark.parametrize(
    "bad", ["../a", "-_", "a\nKEY=x", "$bad", "abc/", "a" * 49, ""]
)
def test_invalid_label(bad):
    with pytest.raises(ConsoleConfigError):
        files.project_name(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "--help",
        "name;exit",
        "x:pwd@host/repo",
        "repo\nA=B",
        "host:99999/repo",
        "https://repo",
    ],
)
def test_invalid_image(bad):
    with pytest.raises(ConsoleConfigError):
        files.validate_image(bad)


def test_registration(tmp_path, monkeypatch):
    repo = files.FleetFiles(tmp_path)
    assert repo.default() == "msg-forwarder:local"
    assert repo.scan() == ([], 0) and not repo.root.exists()
    assert files.project_name(" ZhangSan ") == "fwd-client-zhangsan"
    assert files.project_name("张三商贸") == "fwd-client-e98977ab2fb1f338"

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def setsockopt(self, *args):
            pass

        def bind(self, address):
            if address[1] == 8765:
                raise OSError

    monkeypatch.setattr(files.socket, "socket", Socket)
    monkeypatch.setattr(files.import_module("psutil"), "net_connections", lambda _: [])
    with repo.lock():
        with pytest.raises(LockUnavailable), repo.lock():
            pass
        a = repo.create("张三商贸", {8766}, set())
        repo.save_default("registry.example.invalid:5000/team/fwd:2")
        b = repo.create("Bob", {8766}, set())
    assert a["FWD_HOST_PORT"] == "8767" and b["FWD_HOST_PORT"] == "8768"
    assert b["FWD_IMAGE"] == files.FleetFiles(tmp_path).default()
    assert a["FWD_IMAGE"] == "msg-forwarder:local"
    path = repo.path(b["CLIENT_NAME"])
    assert path.read_text(encoding="utf8").splitlines() == [
        "CLIENT_NAME=fwd-client-bob",
        "FLEET_DISPLAY_NAME=Bob",
        "FWD_IMAGE=registry.example.invalid:5000/team/fwd:2",
        "FWD_HOST_PORT=8768",
        "FWD_RUNTIME_DIR=./clients/runtime/fwd-client-bob",
        "FWD_MEM_LIMIT=2560m",
    ]
    original = path.read_bytes()
    updated = repo.update(b, "fwd:3")
    assert path.with_suffix(".env.bak").read_bytes() == original
    with pytest.raises(ConsoleConfigError):
        repo.update(b, "fwd:4")
    repo.retire(updated, False)
    assert repo.runtime(b["CLIENT_NAME"]).is_dir() and repo.scan() == ([a], 0)
    with pytest.raises(ConsoleConfigError):
        repo.create("bob", set(), set())


def test_invalid_and_retained(tmp_path):
    repo = files.FleetFiles(tmp_path)
    with repo.lock():
        a = repo.create("A", set(), set())
        path = repo.path(a["CLIENT_NAME"])
        original = path.read_bytes()
        for data in [
            original.replace(b"./clients/runtime/", b"../"),
            original + b"COMPOSE_FILE=evil\n",
            original + b"FWD_IMAGE=abc\n",
        ]:
            path.write_bytes(data)
            assert repo.scan() == ([], 1)
            with pytest.raises(ConsoleConfigError):
                repo.create("B", set(), set())
        with pytest.raises(ConsoleConfigError):
            repo.runtime("../other")
        with pytest.raises(ConsoleConfigError):
            files.first_port(set(range(8765, 65536)))


def test_publication_failure_removes_only_empty_created_folder(tmp_path, monkeypatch):
    repo = files.FleetFiles(tmp_path)

    def fail(*args, **kwargs):
        raise OSError()

    monkeypatch.setattr(files, "replace_config", fail)
    with repo.lock(), pytest.raises(OSError):
        repo.create("A", set(), set())
    assert not repo.runtime("fwd-client-a").exists()
