"""Private host-side Compose registrations. Never source a customer file."""

import hashlib
import json
import os
import re
import socket
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from importlib import import_module
from pathlib import Path
from tempfile import mkdtemp

from fwd.adapters.config_files import file_lock, private_bytes, replace_config
from fwd.ports.console_config import ConsoleConfigError

DEFAULT_IMAGE = "msg-forwarder:local"
_LABEL = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9 _-]{1,48}")
_PROJECT = re.compile(r"fwd-client-[a-z0-9][a-z0-9_-]{0,47}")
_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_IMAGE = re.compile(
    rf"(?:(?:[a-z0-9]+(?:[.-][a-z0-9]+)*)(?::([0-9]{{1,5}}))?/)?"
    rf"{_PART}(?:/{_PART})*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
    r"(?:@sha256:[a-f0-9]{64})?"
)
_KEYS = {
    "CLIENT_NAME",
    "FWD_IMAGE",
    "FWD_HOST_PORT",
    "FWD_RUNTIME_DIR",
    "FWD_MEM_LIMIT",
}


def invalid(message: str) -> ConsoleConfigError:
    return ConsoleConfigError(HTTPStatus.BAD_REQUEST, "invalid", message)


def project_name(label: str) -> str:
    label = label.strip(" ")
    slug = re.sub(r"[- _]+", "-", label.lower()).strip("-")
    if not _LABEL.fullmatch(label) or not slug:
        raise invalid(
            "请填写 1 至 48 个汉字、字母或数字，可用空格、短横线和下划线分隔。"
        )
    if not slug.isascii():
        slug = hashlib.sha256(slug.encode()).hexdigest()[:16]
    return "fwd-client-" + slug


def validate_image(image: str) -> str:
    match = _IMAGE.fullmatch(image) if len(image) <= 384 else None
    if not match or (match[1] and not 1 <= int(match[1]) <= 65535):
        raise invalid("请填写有效的镜像名称和版本，地址中不能包含密码。")
    return image


def first_port(reserved: set[int]) -> int:
    psutil = import_module("psutil")
    try:
        reserved = reserved.union(
            c.laddr.port
            for c in psutil.net_connections("tcp")
            if c.status == psutil.CONN_LISTEN
        )
    except (OSError, psutil.Error):
        # A restricted host can still probe the exact published interface.
        pass
    for port in range(8765, 65536):
        if port in reserved:
            continue
        try:
            with socket.socket() as probe:
                if os.name == "nt":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    raise invalid("没有空闲端口，请释放端口后重试。")


def _safe(path: Path) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise invalid("客户目录或文件存在链接，已拒绝操作。")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise invalid("客户文件不能共享。")
    return path


def _read(path: Path) -> bytes | None:
    return private_bytes(_safe(path), limit=16384)


def _encode(data: dict[str, str]) -> bytes:
    return "".join(f"{k}={v}\n" for k, v in data.items() if k.isupper()).encode()


class FleetFiles:
    def __init__(self, docker_dir: Path) -> None:
        self.root = docker_dir.resolve() / "clients"

    @contextmanager
    def lock(self, project: str = "") -> Iterator[None]:
        if project and not _PROJECT.fullmatch(project):
            raise invalid("无效项目名。")
        _safe(self.root).mkdir(mode=0o700, exist_ok=True)
        with file_lock(_safe(self.root / f".{project or 'fleet'}.lock")):
            yield

    def default(self) -> str:
        raw = _read(_safe(self.root) / "fleet.json")
        if raw is None:
            return DEFAULT_IMAGE
        pairs = json.loads(raw.decode(), object_pairs_hook=list)
        if (
            not isinstance(pairs, list)
            or len(pairs) != 1
            or not isinstance(pairs[0], tuple)
        ):
            raise ValueError
        key, value = pairs[0]
        if key != "default_image" or not isinstance(value, str):
            raise ValueError
        return validate_image(value)

    def save_default(self, image: str) -> None:
        path = _safe(self.root) / "fleet.json"
        content = json.dumps({"default_image": validate_image(image)}).encode()
        replace_config(path, content, expected=(_read(path),))

    def path(self, name: str) -> Path:
        if not _PROJECT.fullmatch(name):
            raise invalid("项目名无效。")
        return _safe(_safe(self.root) / f"{name}.env")

    def runtime(self, name: str) -> Path:
        self.path(name)
        path = _safe(_safe(self.root / "runtime") / name)
        if path.exists() and (not path.is_dir() or os.path.ismount(path)):
            raise invalid("客户目录不是独立的普通目录。")
        return path

    def read(self, name: str) -> dict[str, str]:
        path = self.path(name)
        raw = _read(path)
        if raw is None:
            raise FileNotFoundError
        data: dict[str, str] = {}
        for line in raw.decode("utf-8-sig").split("\n"):
            line = line.removesuffix("\r")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep or key in data or key not in _KEYS | {"FLEET_DISPLAY_NAME"}:
                raise ValueError
            data[key] = value
        if not _KEYS <= data.keys() or data["CLIENT_NAME"] != name:
            raise ValueError
        if "FLEET_DISPLAY_NAME" in data:
            project_name(data["FLEET_DISPLAY_NAME"])
        if data["FWD_RUNTIME_DIR"] != f"./clients/runtime/{name}":
            raise ValueError
        if (
            not re.fullmatch(r"[1-9][0-9]{0,4}", data["FWD_HOST_PORT"])
            or int(data["FWD_HOST_PORT"]) > 65535
        ):
            raise ValueError
        if not re.fullmatch(r"[1-9][0-9]{0,8}[mg]", data["FWD_MEM_LIMIT"]):
            raise ValueError
        validate_image(data["FWD_IMAGE"])
        runtime = self.runtime(name)
        info = path.stat()
        identity = f"{info.st_ino}:{info.st_ctime_ns}:{runtime.stat().st_ino if runtime.exists() else 0}"
        data["revision"] = hashlib.sha256(raw + identity.encode()).hexdigest()
        return data

    def scan(self) -> tuple[list[dict[str, str]], int]:
        items: list[dict[str, str]] = []
        errors = 0
        if _safe(self.root).exists():
            for path in sorted(self.root.iterdir()):
                if not path.name.endswith(".env"):
                    continue
                try:
                    items.append(self.read(path.name[:-4]))
                except (OSError, ValueError, ConsoleConfigError):
                    errors += 1
        return items, errors

    def create(
        self, label: str, reserved: set[int], projects: set[str]
    ) -> dict[str, str]:
        # The caller holds the registry lock through allocation and publication.
        name = project_name(label)
        path = self.path(name)
        runtime = self.runtime(name)
        existing, errors = self.scan()
        if errors:
            raise invalid("存在无法核实的客户配置，请先检查 clients 目录。")
        if path.exists() or runtime.exists() or name in projects:
            raise invalid("客户项目或留存目录已存在，请换一个标识。")
        port = first_port(reserved | {int(c["FWD_HOST_PORT"]) for c in existing})
        data = dict(
            CLIENT_NAME=name,
            FLEET_DISPLAY_NAME=label.strip(" "),
            FWD_IMAGE=self.default(),
            FWD_HOST_PORT=str(port),
            FWD_RUNTIME_DIR=f"./clients/runtime/{name}",
            FWD_MEM_LIMIT="2560m",
        )
        runtime.parent.mkdir(mode=0o700, exist_ok=True)
        runtime.mkdir(mode=0o700)
        try:
            replace_config(path, _encode(data), overwrite=False)
        except Exception:
            runtime.rmdir()
            raise
        return self.read(name)

    def update(self, item: dict[str, str], image: str) -> dict[str, str]:
        name = item["CLIENT_NAME"]
        path = self.path(name)
        before = _read(path)
        if self.read(name) != item:
            raise invalid("配置已变化，请刷新。")
        replace_config(
            path,
            _encode({**item, "FWD_IMAGE": validate_image(image)}),
            expected=(before,),
        )
        return self.read(name)

    def retire(self, item: dict[str, str], purge: bool) -> None:
        name = item["CLIENT_NAME"]
        path = self.path(name)
        backup = _safe(path.with_suffix(".env.bak"))
        if self.read(name) != item:
            raise invalid("配置已变化，请刷新。")
        if purge:
            self.runtime(
                name
            ).rmdir()  # Only an empty directory, after verified cleanup.
            backup.unlink(missing_ok=True)
            path.unlink()
        else:
            archive = _safe(self.root / "archive")
            archive.mkdir(mode=0o700, exist_ok=True)
            dest = Path(mkdtemp(prefix=name + "-", dir=archive))
            if backup.exists():
                backup.rename(dest / backup.name)
            path.rename(dest / path.name)
