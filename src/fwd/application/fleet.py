"""Coordinate local projects without touching the forwarding engine."""

import hashlib
import hmac
import json
import secrets
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Lock

from fwd.ports.console_config import ConfigReply, ConsoleConfigError
from fwd.ports.fleet import Engine, Instance, Inventory, Registration, Registry

DEFAULT = "/api/fleet/default-image"
CREATE = "/api/fleet/clients"
ACTION = "/api/fleet/action"
ROUTES = frozenset((DEFAULT, CREATE, ACTION))
ACTIONS = {
    "start": "启动",
    "stop": "停止",
    "restart": "重启",
    "update": "更新",
    "delete": "删除",
}


def _conflict() -> ConsoleConfigError:
    return ConsoleConfigError(
        HTTPStatus.CONFLICT,
        "conflict",
        "配置或实例状态已变化，或正在操作。请刷新后重试。",
    )


def _bad() -> ConsoleConfigError:
    return ConsoleConfigError(
        HTTPStatus.BAD_REQUEST, "request", "请检查填写内容和客户显示名称。"
    )


def _revision(*values: object) -> str:
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _card_revision(item: Registration, live: Instance) -> str:
    return _revision(item["revision"], live.container, live.state, live.image_id)


def _field(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > 384:
        raise _bad()
    return value


class Fleet:
    def __init__(self, registry: Registry, engine: Engine) -> None:
        self.registry = registry
        self.engine = engine
        self.token = secrets.token_urlsafe(32)
        self.origin = "http://127.0.0.1:8700"
        self._lock = Lock()
        self._busy: set[str] = set()
        self._cleanup_images: dict[str, str] = {}
        self._jobs: dict[str, dict[str, str]] = {}
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fleet")

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    def _snapshot(self) -> tuple[list[Registration], int, str, str]:
        items, invalid = self.registry.scan()
        try:
            default = self.registry.default()
        except (ValueError, ConsoleConfigError, OSError, RecursionError):
            default = ""
        return (
            items,
            invalid,
            default,
            _revision(default, invalid, [x["revision"] for x in items]),
        )

    def get_config(self) -> dict[str, object]:
        items, invalid, default, revision = self._snapshot()
        online = True
        try:
            inventory = self.engine.inventory(items)
        except Exception:
            inventory = Inventory()
            online = False
        counts = Counter(c["FWD_HOST_PORT"] for c in items)
        cards = []
        with self._lock:
            jobs = [j.copy() for j in self._jobs.values()]
            busy = self._busy.copy()
        for item in items:
            name = item["CLIENT_NAME"]
            live = inventory.instances.get(name, Instance(state="unknown"))
            conflict = counts[item["FWD_HOST_PORT"]] > 1 or live.state == "conflict"
            cards.append(
                dict(
                    client_name=name,
                    display_name=item.get("FLEET_DISPLAY_NAME", name),
                    port=int(item["FWD_HOST_PORT"]),
                    runtime=str(self.registry.runtime(name)),
                    image=item["FWD_IMAGE"],
                    actual_image=live.image,
                    memory=live.memory,
                    state="conflict" if conflict else live.state,
                    ready=live.ready and not conflict,
                    revision=_card_revision(item, live),
                    busy=name in busy,
                )
            )
        return dict(
            token=self.token,
            revision=revision,
            default_image=default,
            docker_status="online" if online else "unknown",
            clients=cards,
            invalid=invalid,
            operations=jobs,
        )

    def post(self, path: str, body: dict[str, object]) -> ConfigReply:
        try:
            return self._submit(path, body)
        except (OSError, ValueError):
            raise _conflict() from None

    def _submit(self, path: str, body: dict[str, object]) -> ConfigReply:
        revision = _field(body, "revision")
        image = ""
        purge = False
        if path in (CREATE, DEFAULT):
            key = "image" if path == DEFAULT else "display_name"
            if set(body) != {"revision", key}:
                raise _bad()
            value = _field(body, key)
            with self.registry.lock():
                items, invalid, default, current = self._snapshot()
                if not hmac.compare_digest(current.encode(), revision.encode()):
                    raise _conflict()
                if path == DEFAULT:
                    self.registry.save_default(value)
                    return ConfigReply(
                        HTTPStatus.OK,
                        dict(default_image=value, revision=self._snapshot()[3]),
                    )
                if invalid or not default:
                    raise _conflict()
                inventory = self.engine.inventory([], metrics=False)
                item = self.registry.create(value, inventory.ports, inventory.projects)
                name = item["CLIENT_NAME"]
                action = "start"
                revision = _card_revision(item, Instance())
        elif path == ACTION:
            action = _field(body, "action")
            name = _field(body, "client_name")
            keys = {"revision", "client_name", "action"}
            if action == "update":
                image = _field(body, "image")
                keys.add("image")
            if action == "delete":
                value_purge = body.get("purge_data", False)
                if not isinstance(value_purge, bool):
                    raise _bad()
                purge = value_purge
                if "purge_data" in body:
                    keys.add("purge_data")
                keys.add("confirm_name")
            if action not in ACTIONS or set(body) != keys:
                raise _bad()
            verified, _ = self._verify(name, revision)
            if action == "delete" and _field(body, "confirm_name") != verified.get("FLEET_DISPLAY_NAME", name):
                raise ConsoleConfigError(HTTPStatus.BAD_REQUEST, "request", "输入的客户名称与登记名称不一致。")
        else:
            raise _bad()
        with self._lock:
            if name in self._busy or len(self._busy) >= 4:
                if path == CREATE:
                    raise ConsoleConfigError(
                        HTTPStatus.CONFLICT,
                        "busy",
                        "已登记客户，当前任务较多，请稍后点击启动实例。",
                    )
                raise _conflict()
            operation = secrets.token_hex(12)
            self._busy.add(name)
            self._jobs[operation] = dict(
                id=operation,
                client_name=name,
                status="busy",
                message=f"正在{ACTIONS[action]}实例",
            )
            self._pool.submit(
                self._work, operation, name, revision, action, image, purge
            )
        return ConfigReply(HTTPStatus.ACCEPTED, dict(id=operation, client_name=name))

    def _verify(self, name: str, revision: str) -> tuple[Registration, Instance]:
        item = self.registry.read(name)
        items, invalid = self.registry.scan()
        if sum(i["FWD_HOST_PORT"] == item["FWD_HOST_PORT"] for i in items) != 1:
            raise _conflict()
        live = self.engine.inventory([item], metrics=False).instances[name]
        if (
            live.state in ("unknown", "conflict")
            or _card_revision(item, live) != revision
        ):
            raise _conflict()
        return item, live

    def _work(
        self,
        operation: str,
        name: str,
        revision: str,
        action: str,
        image: str,
        purge: bool,
    ) -> None:
        status = "failed"
        message = "操作未完成，请刷新状态并检查本机 Docker 和目录权限。"
        try:
            with self.registry.lock(name):
                item, live = self._verify(name, revision)
                if action == "update":
                    with self._lock:
                        self._jobs[operation]["previous_image"] = (
                            live.image or item["FWD_IMAGE"]
                        )
                        self._jobs[operation]["previous_id"] = live.image_id
                self._apply(item, live, action, image, purge)
            status = "done"
            message = {
                "start": "转发总台已就绪",
                "stop": "实例已停止",
                "restart": "重启完成，总台已就绪",
                "update": "更新完成，总台已就绪",
                "delete": "实例及数据已清除" if purge else "已下线，客户数据已保留",
            }[action]
        except ConsoleConfigError as exc:
            message = str(exc)
        except Exception:
            # Do not include subprocess output, client paths or tracebacks.
            pass
        finally:
            if status == "failed":
                message += {
                    "start": " 请检查端口和镜像，在原卡片重试，无需重复开户。",
                    "update": " 请核对实际版本及备份，确认数据兼容后再切回旧镜像。",
                    "delete": " 请在原卡片重试，不要重复开户。",
                }.get(action, "")
            with self._lock:
                self._jobs[operation].update(status=status, message=message)
                self._busy.discard(name)
                for previous in list(self._jobs)[:-48]:
                    if self._jobs[previous]["status"] != "busy":
                        del self._jobs[previous]

    def _delete(self, item: Registration, live: Instance, purge: bool) -> None:
        name = item["CLIENT_NAME"]
        if self.registry.scan()[1]:
            raise _conflict()
        if purge and live.image_id:
            self._cleanup_images[item["revision"]] = live.image_id
        try:
            before = self.engine.inventory([item], metrics=False)
            checked = before.instances[name]
            if name in before.projects or checked.state != "missing":
                if _card_revision(item, checked) != _card_revision(item, live):
                    raise _conflict()
                try:
                    self.engine.execute(item, "delete")
                except (ConsoleConfigError, OSError):
                    # A concurrent removal or missing network may make down fail.
                    # Only independent engine evidence can authorize local cleanup.
                    pass
            current = self.engine.inventory([item], metrics=False)
        except (ConsoleConfigError, OSError):
            raise ConsoleConfigError(HTTPStatus.CONFLICT, "docker", "无法复核 Docker 项目状态，未清理本地数据。") from None
        if name in current.projects or current.instances[name].state != "missing":
            raise ConsoleConfigError(HTTPStatus.CONFLICT, "docker", "Docker 下线未完成，仍有容器或挂载冲突。")
        with self.registry.lock():
            if self.registry.read(name) != item or self.registry.scan()[1]:
                raise _conflict()
            if purge and self.registry.runtime(name).exists():
                try:
                    self.engine.empty(item, self._cleanup_images.get(item["revision"], ""))
                except ConsoleConfigError as exc:
                    if exc.code != "docker":
                        raise
                    raise ConsoleConfigError(
                        HTTPStatus.CONFLICT, "docker", "容器已下线，Docker 清理数据失败，请检查挂载、镜像和权限。",
                    ) from None
            self.registry.retire(item, purge)
            self._cleanup_images.pop(item["revision"], None)

    def _apply(
        self, item: Registration, live: Instance, action: str, image: str, purge: bool
    ) -> None:
        name = item["CLIENT_NAME"]
        target = ""
        if action == "update":
            target = self.engine.prepare(image)
            self._verify(name, _card_revision(item, live))
            with self.registry.lock():
                item = self.registry.update(item, image)
        if action == "delete":
            self._delete(item, live, purge)
            return
        if action in {"restart", "stop"} and live.state != "running":
            raise _conflict()
        self.engine.execute(item, action)
        current = self.engine.inventory([item], metrics=False)
        after = current.instances[name]
        if action == "stop":
            if after.state != "exited":
                raise _conflict()
            return
        deadline = time.monotonic() + 45
        while (
            after.state in ("running", "created", "restarting")
            and not after.ready
            and time.monotonic() < deadline
        ):
            time.sleep(1)
            after = self.engine.inventory([item], metrics=False).instances[name]
        if (
            not after.ready
            or after.state != "running"
            or (target and target != after.image_id)
        ):
            raise ConsoleConfigError(
                HTTPStatus.CONFLICT, "not_ready", "总台尚未就绪或镜像不匹配。"
            )
