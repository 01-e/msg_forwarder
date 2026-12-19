"""Bounded, local-only Docker CLI for Fleet Admin."""

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from fwd.adapters.fleet_files import FleetFiles, validate_image
from fwd.ports.console_config import ConsoleConfigError
from fwd.ports.fleet import Instance, Inventory, Registration

_ACTIONS = {
    "start": ["up", "-d"],
    "update": ["up", "-d"],
    "stop": ["stop", "fwd"],
    "restart": ["restart", "fwd"],
    "delete": ["down"],
}
# Do not request Config.Env, raw inspect data, or unrelated labels.
_FIELDS = [
    ".Id",
    ".State.Status",
    ".Config.Image",
    ".Image",
    *[
        f'index .Config.Labels "com.docker.compose.{key}"'
        for key in ("project", "service", "project.config_files", "oneoff")
    ],
    ".Mounts",
    ".HostConfig.PortBindings",
    ".NetworkSettings.Ports",
]
_FORMAT = "\t".join("{{json (" + field + ")}}" for field in _FIELDS)


def unavailable() -> ConsoleConfigError:
    return ConsoleConfigError(
        HTTPStatus.SERVICE_UNAVAILABLE,
        "docker",
        "无法完成 Docker 操作。请检查本机 Docker、Compose、镜像权限和端口，再刷新状态。",
    )


def _local(endpoint: str) -> bool:
    return bool(re.fullmatch(r"unix:///[^:\r\n]+|npipe:////\./pipe/[\w.-]+", endpoint))


def _host_path(text: str) -> Path:
    if os.name == "nt":
        text = re.sub(
            r"^/(?:run/desktop/mnt/host/|host_mnt/|mnt/)?([A-Za-z])/", r"\1:/", text
        )
    return Path(text)


def _ready(port: int) -> bool:
    connection = HTTPConnection("127.0.0.1", port, timeout=0.6)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        return response.status == 200 and b"/console.js" in response.read(131072)
    except Exception:
        return False
    finally:
        connection.close()


class Docker:
    def __init__(self, docker_dir: Path) -> None:
        self.files = FleetFiles(docker_dir)
        self.template = docker_dir.resolve() / "docker-compose.yml"

    def _run(self, *args: str, timeout: int = 15) -> str:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("FWD_", "COMPOSE_", "FLEET_"))
            and k.upper() != "CLIENT_NAME"
        }
        if env.get("DOCKER_HOST") and not _local(env["DOCKER_HOST"]):
            raise unavailable()

        def run(command: list[str], limit: int) -> str:
            try:
                result = subprocess.run(
                    ["docker", *command],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=limit,
                    check=True,
                    shell=False,
                )
                return result.stdout.decode("utf-8").strip("\r\n")
            except (OSError, subprocess.SubprocessError, UnicodeError):
                raise unavailable() from None

        if not env.get("DOCKER_HOST") or env.get("DOCKER_CONTEXT"):
            host = run(
                ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 6
            )
            if not _local(host):
                raise unavailable()
            env.pop("DOCKER_CONTEXT", None)
            env["DOCKER_HOST"] = host
        return run(list(args), timeout)

    def _rows(self) -> list[list[Any]]:
        ids = self._run("ps", "-aq", "--no-trunc").split()
        if not ids:
            return []
        if not all(re.fullmatch("[0-9a-f]{64}", v) for v in ids):
            raise unavailable()
        rows = []
        for n in range(0, len(ids), 128):
            raw = self._run(
                "inspect", "--type", "container", "--format", _FORMAT, *ids[n : n + 128]
            )
            for line in raw.splitlines():
                row = [json.loads(field) for field in line.split("\t")]
                if len(row) != len(_FIELDS):
                    raise unavailable()
                rows.append(row)
        if len(rows) != len(ids):
            raise unavailable()
        return rows

    def inventory(
        self, clients: list[Registration], *, metrics: bool = True
    ) -> Inventory:
        result = Inventory()
        rows = self._rows()
        for row in rows:
            if row[4]:
                result.projects.add(row[4])
            for mappings in row[9:11]:
                for bindings in (mappings or {}).values():
                    for entry in bindings or []:
                        if entry.get("HostPort"):
                            result.ports.add(int(entry["HostPort"]))
        running = {}
        for item in clients:
            name = item["CLIENT_NAME"]
            runtime = self.files.runtime(name)
            instance = Instance()
            conflict = False
            for (
                cid,
                state,
                image,
                identity,
                project,
                service,
                source,
                oneoff,
                mounts,
                bindings,
                published,
            ) in rows:
                paths = [_host_path(m["Source"]) for m in mounts if m.get("Source")]
                if project != name:
                    if any(
                        p == runtime or runtime in p.parents or p in runtime.parents
                        for p in paths
                    ):
                        conflict = True
                    continue
                if (
                    service not in ("init-runtime", "fwd")
                    or str(oneoff).lower() == "true"
                    or not source
                    or _host_path(source) != self.template
                    or len(mounts) != 1
                    or paths != [runtime]
                    or mounts[0]["Destination"] != "/srv/fwd_runtime"
                    or mounts[0]["Type"] != "bind"
                ):
                    conflict = True
                    continue
                if service == "init-runtime":
                    if state == "running":
                        conflict = True
                    continue
                expected = [{"HostIp": "127.0.0.1", "HostPort": item["FWD_HOST_PORT"]}]
                if (
                    instance.container
                    or (bindings or {}).get("8765/tcp") != expected
                    or (
                        state == "running"
                        and (published or {}).get("8765/tcp") != expected
                    )
                ):
                    conflict = True
                    continue
                instance = Instance(cid, state, image, identity)
            if conflict:
                instance = Instance(state="conflict")
            elif instance.state == "running":
                running[instance.container] = name
                instance = replace(instance, ready=_ready(int(item["FWD_HOST_PORT"])))
            result.instances[name] = instance
        if metrics and running:
            try:
                lines = self._run(
                    "stats",
                    "--no-stream",
                    "--no-trunc",
                    "--format",
                    "{{.ID}}|{{.MemUsage}}",
                    *running,
                    timeout=10,
                )
                for line in lines.splitlines():
                    key, _, usage = line.partition("|")
                    if key in running:
                        name = running[key]
                        result.instances[name] = replace(
                            result.instances[name], memory=usage.split("/")[0].strip()
                        )
            except ConsoleConfigError:
                pass
        return result

    def prepare(self, image: str) -> str:
        validate_image(image)
        if "/" in image and ("." in image.split("/")[0] or ":" in image.split("/")[0]):
            self._run("pull", image, timeout=600)
        try:
            return self._run("image", "inspect", "--format", "{{.Id}}", image)
        except ConsoleConfigError:
            self._run("pull", image, timeout=600)
            return self._run("image", "inspect", "--format", "{{.Id}}", image)

    def execute(self, item: Registration, action: str) -> None:
        name = item["CLIENT_NAME"]
        if self.files.read(name) != item or action not in _ACTIONS:
            raise unavailable()
        base = [
            "compose",
            "--env-file",
            str(self.files.path(name)),
            "-f",
            str(self.template),
            "-p",
            name,
        ]
        if action in {"start", "update"}:
            config = json.loads(self._run(*base, "config", "--format", "json"))
            services = config["services"]
            runtime = self.files.runtime(name)
            limit = item["FWD_MEM_LIMIT"]
            memory = int(limit[:-1]) * 1024 ** (2 if limit[-1] == "m" else 3)
            if (
                not runtime.is_dir()
                or config["name"] != name
                or set(services) != {"init-runtime", "fwd"}
                or int(services["fwd"]["mem_limit"]) != memory
            ):
                raise unavailable()
            for service in services.values():
                (volume,) = service["volumes"]
                if (
                    service["image"] != item["FWD_IMAGE"]
                    or volume["type"] != "bind"
                    or _host_path(volume["source"]) != runtime
                    or volume["target"] != "/srv/fwd_runtime"
                ):
                    raise unavailable()
            (port,) = services["fwd"]["ports"]
            if (
                port["host_ip"] != "127.0.0.1"
                or port["target"] != 8765
                or str(port["published"]) != item["FWD_HOST_PORT"]
            ):
                raise unavailable()
        self._run(*base, *_ACTIONS[action], timeout=600)

    def empty(self, item: Registration, image_id: str) -> None:
        name = item["CLIENT_NAME"]
        path = self.files.runtime(name)
        if self.files.read(name) != item or not path.is_dir():
            raise unavailable()

        def verify() -> None:
            check = self.inventory([item], metrics=False)
            if name in check.projects or check.instances[name].state != "missing":
                raise unavailable()

        verify()
        if not image_id or sys.platform == "win32":
            if image_id and not re.fullmatch("sha256:[0-9a-f]{64}", image_id):
                raise unavailable()
            self.files.empty_local(item, verify)
            return
        try:
            if not any(path.iterdir()):
                return
        except PermissionError:
            pass
        if not re.fullmatch("sha256:[0-9a-f]{64}", image_id) or "," in str(path):
            raise unavailable()
        # Only the former container's immutable local image, without its entrypoint.
        self._run(
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--user=fwd:fwd",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--workdir=/",
            "--mount",
            f"type=bind,src={path},dst=/data,bind-recursive=disabled",
            "--entrypoint=/usr/bin/find",
            image_id,
            "/data",
            "-xdev",
            "-mindepth",
            "1",
            "-delete",
            timeout=180,
        )
