import json
import subprocess
from types import SimpleNamespace

import pytest

from fwd.adapters import fleet_docker as driver
from fwd.ports.console_config import ConsoleConfigError


@pytest.fixture
def registered(tmp_path):
    docker = driver.Docker(tmp_path)
    with docker.files.lock():
        item = docker.files.create("test", set(), set())
    return docker, item


def config(docker, item):
    service = dict(
        image=item["FWD_IMAGE"],
        volumes=[
            dict(
                type="bind",
                source=str(docker.files.runtime(item["CLIENT_NAME"])),
                target="/srv/fwd_runtime",
            )
        ],
    )
    port = dict(host_ip="127.0.0.1", published=item["FWD_HOST_PORT"], target=8765)
    return dict(
        name=item["CLIENT_NAME"],
        services={
            "init-runtime": service,
            "fwd": dict(**service, mem_limit="2684354560", ports=[port]),
        },
    )


@pytest.mark.parametrize(
    "action,tail",
    [
        ("start", ["up", "-d"]),
        ("stop", ["stop", "fwd"]),
        ("restart", ["restart", "fwd"]),
        ("update", ["up", "-d"]),
        ("delete", ["down"]),
    ],
)
def test_commands(registered, action, tail, monkeypatch):
    docker, item = registered
    commands = []

    def run(*args, **kwargs):
        commands.append(list(args))
        return json.dumps(config(docker, item))

    monkeypatch.setattr(docker, "_run", run)
    docker.execute(item, action)
    name = item["CLIENT_NAME"]
    prefix = [
        "compose",
        "--env-file",
        str(docker.files.path(name)),
        "-f",
        str(docker.template),
        "-p",
        name,
    ]
    assert commands[-1] == prefix + tail
    if action in ("start", "update"):
        assert commands[0] == prefix + ["config", "--format", "json"]


def test_wrong_mount_prevents_start(registered, monkeypatch):
    docker, item = registered
    data = config(docker, item)
    data["services"]["fwd"]["volumes"][0]["source"] = "../runtime"

    def run(*args, **kwargs):
        assert "up" not in args
        return json.dumps(data)

    monkeypatch.setattr(docker, "_run", run)
    with pytest.raises(ConsoleConfigError):
        docker.execute(item, "start")


def test_local_process_env(registered, monkeypatch):
    docker, _ = registered
    for key in ("FWD_IMAGE", "FWD_RUNTIME_DIR", "CLIENT_NAME", "COMPOSE_FILE"):
        monkeypatch.setenv(key, "")
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def run(args, **kwargs):
        assert not kwargs["shell"] and kwargs["timeout"] > 0
        assert {
            "FWD_IMAGE",
            "FWD_RUNTIME_DIR",
            "CLIENT_NAME",
            "COMPOSE_FILE",
        }.isdisjoint(kwargs["env"])
        if args[1] == "context":
            return SimpleNamespace(stdout=b"unix:///var/run/docker.sock\n")
        assert kwargs["env"]["DOCKER_HOST"] == "unix:///var/run/docker.sock"
        raise subprocess.TimeoutExpired("secret-canary", 1)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ConsoleConfigError) as exc:
        docker._run("ps")
    assert "secret-canary" not in str(exc.value)
    monkeypatch.setenv("DOCKER_HOST", "ssh://other")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("remote call"))
    with pytest.raises(ConsoleConfigError):
        docker._run("ps")


def test_inventory_and_ownership(registered, monkeypatch):
    docker, item = registered
    name = item["CLIENT_NAME"]
    mount = dict(
        Source=str(docker.files.runtime(name)),
        Destination="/srv/fwd_runtime",
        Type="bind",
    )
    ports = {"8765/tcp": [dict(HostIp="127.0.0.1", HostPort=item["FWD_HOST_PORT"])]}
    row = [
        "a" * 64,
        "running",
        "demo:1",
        "id",
        name,
        "fwd",
        str(docker.template),
        "False",
        [mount],
        ports,
        ports,
    ]
    init = [
        "b" * 64,
        "exited",
        "demo:1",
        "id",
        name,
        "init-runtime",
        *row[6:9],
        None,
        None,
    ]

    def run(*args, **kwargs):
        if args[0] == "ps":
            return row[0] + "\n" + init[0]
        if args[0] == "stats":
            return row[0] + "|180MiB / 2.5GiB"
        return "\n".join("\t".join(map(json.dumps, r)) for r in [init, row])

    monkeypatch.setattr(driver, "_ready", lambda p: True)
    monkeypatch.setattr(docker, "_run", run)
    state = docker.inventory([item])
    assert state.ports == {int(item["FWD_HOST_PORT"])}
    assert state.instances[name].ready and state.instances[name].memory == "180MiB"
    row[6] = "foreign.yml"
    assert docker.inventory([item]).instances[name].state == "conflict"
    row[4] = "unrelated"
    assert docker.inventory([item]).instances[name].state == "conflict"


def test_cleanup_only_pinned_image_and_single_mount(registered, monkeypatch):
    docker, item = registered
    path = docker.files.runtime(item["CLIENT_NAME"])
    monkeypatch.setattr(driver, "sys", SimpleNamespace(platform="linux"))
    (path / "test").touch()
    monkeypatch.setattr(docker, "_rows", lambda: [])
    calls = []
    monkeypatch.setattr(docker, "_run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ConsoleConfigError):
        docker.empty(item, "mutable:tag")
    docker.empty(item, "sha256:" + "a" * 64)
    (call,) = calls
    assert "--network=none" in call and "--user=fwd:fwd" in call
    assert (
        call.count("--mount") == 1 and f"src={path}," in call[call.index("--mount") + 1]
    )


@pytest.mark.parametrize("image", ["", "sha256:" + "a" * 64])
def test_local_cleanup_missing_container_and_windows_read_only(registered, monkeypatch, image):
    docker, item = registered
    monkeypatch.setattr(driver, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(docker, "_rows", lambda: [])
    root = docker.files.runtime(item["CLIENT_NAME"])
    folder = root / "profile"
    folder.mkdir()
    file = folder / "read-only"
    file.write_bytes(b"fixture")
    file.chmod(0o400)
    docker.empty(item, image)
    docker.files.retire(item, True)
    assert not root.exists() and not docker.files.path(item["CLIENT_NAME"]).exists()


def test_local_cleanup_rejects_overlapping_mount(registered, monkeypatch):
    docker, item = registered
    path = docker.files.runtime(item["CLIENT_NAME"])
    sentinel = path / "keep"
    sentinel.touch()
    row = ["b" * 64, "running", "demo", "id", "other", "fwd", "", False,
           [{"Source": str(path.parent)}], {}, {}]
    monkeypatch.setattr(docker, "_rows", lambda: [row])
    with pytest.raises(ConsoleConfigError):
        docker.empty(item, "")
    assert sentinel.exists() and docker.files.read(item["CLIENT_NAME"]) == item
