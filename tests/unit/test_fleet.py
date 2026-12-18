import time
from threading import Event

import pytest

from fwd.adapters.fleet_files import FleetFiles
from fwd.application.fleet import ACTION, CREATE, DEFAULT, Fleet
from fwd.ports.console_config import ConsoleConfigError
from fwd.ports.fleet import Instance, Inventory


class Fake:
    def __init__(self):
        self.live = {}
        self.calls = []
        self.fail = ""
        self.allow = Event()
        self.allow.set()

    def inventory(self, clients, *, metrics=True):
        if self.fail == "offline":
            raise OSError("secret")
        return Inventory(
            set(self.live),
            set(),
            {
                c["CLIENT_NAME"]: self.live.get(c["CLIENT_NAME"], Instance())
                for c in clients
            },
        )

    def prepare(self, image):
        if self.fail == "pull":
            raise OSError("secret")
        return "sha"

    def execute(self, item, action):
        assert self.allow.wait(4)
        name = item["CLIENT_NAME"]
        self.calls.append((name, action))
        if self.fail == action:
            raise OSError("secret")
        if action == "delete":
            self.live.pop(name, None)
        else:
            active = action != "stop"
            self.live[name] = Instance(
                "id",
                "running" if active else "exited",
                item["FWD_IMAGE"],
                "sha",
                "",
                active,
            )

    def empty(self, item, image_id):
        assert image_id == "sha"
        self.calls.append((item["CLIENT_NAME"], "empty"))


@pytest.fixture
def fleet(tmp_path):
    service = Fleet(FleetFiles(tmp_path), Fake())
    yield service
    service.engine.allow.set()
    service.close()


def submit(fleet, path=CREATE, /, **kwargs):
    view = fleet.get_config()
    origin = view["clients"][0] if path == ACTION else view
    if path == ACTION:
        kwargs["client_name"] = origin["client_name"]
    response = fleet.post(path, dict(revision=origin["revision"], **kwargs))
    if response.status == 202:
        for _ in range(300):
            result = fleet.get_config()["operations"][-1]
            if result["status"] != "busy":
                return result["status"]
            time.sleep(0.01)
        pytest.fail("job timeout")
    return response.data


def test_lifecycle(fleet):
    assert submit(fleet, display_name="A") == "done"
    submit(fleet, DEFAULT, image="new:v2")
    assert submit(fleet, display_name="B") == "done"
    a, b = fleet.get_config()["clients"]
    assert a["image"] != b["image"] and a["port"] != b["port"]
    for action in ["restart", "stop", "start"]:
        assert submit(fleet, ACTION, action=action) == "done"
    assert submit(fleet, ACTION, action="update", image="third:v3") == "done"
    after, other = fleet.get_config()["clients"]
    assert other == b and after["port"] == a["port"] and after["image"] == "third:v3"
    assert submit(fleet, ACTION, action="delete", confirm_name=a["display_name"]) == "done"
    assert fleet.registry.runtime(a["client_name"]).exists()
    assert (
        submit(
            fleet,
            ACTION,
            action="delete",
            purge_data=True,
            confirm_name=b["display_name"],
        )
        == "done"
    )
    assert not fleet.registry.runtime(b["client_name"]).exists()
    assert not fleet.get_config()["clients"]


def test_recovery_and_confirmation(fleet):
    fleet.engine.fail = "start"
    assert submit(fleet, display_name="张三") == "failed"
    assert "secret" not in str(fleet.get_config())
    fleet.engine.fail = ""
    assert submit(fleet, ACTION, action="start") == "done"
    card = fleet.get_config()["clients"][0]
    for fields in [
        {"purge_data": "true", "confirm_name": card["display_name"]},
        {"purge_data": True, "confirm_name": "wrong"},
        {"path": "other", "confirm_name": card["display_name"]},
    ]:
        with pytest.raises(ConsoleConfigError):
            submit(fleet, ACTION, action="delete", **fields)
    fleet.engine.fail = "pull"
    assert submit(fleet, ACTION, action="update", image="x:3") == "failed"
    assert fleet.get_config()["clients"][0] == card
    fleet.engine.fail = "delete"
    assert (
        submit(
            fleet,
            ACTION,
            action="delete",
            purge_data=True,
            confirm_name=card["display_name"],
        )
        == "failed"
    )
    assert fleet.registry.runtime(card["client_name"]).is_dir()
    assert all(action != "empty" for _, action in fleet.engine.calls)
    fleet.engine.fail = "offline"
    assert fleet.get_config()["clients"][0]["state"] == "unknown"


def test_concurrent_and_stale(fleet):
    fleet.engine.allow.clear()
    data = dict(display_name="A", revision=fleet.get_config()["revision"])
    assert fleet.post(CREATE, data).status == 202
    with pytest.raises(ConsoleConfigError):
        fleet.post(CREATE, data)
    with pytest.raises(ConsoleConfigError):
        submit(fleet, ACTION, action="start")
    assert len(fleet.get_config()["clients"]) == 1


@pytest.mark.parametrize("purge", [False, True])
def test_delete_requires_exact_registered_display_name(fleet, purge):
    assert submit(fleet, display_name="张三商贸") == "done"
    card = fleet.get_config()["clients"][0]
    folder = fleet.registry.runtime(card["client_name"])
    for fields in [
        {},
        {"confirm_name": card["client_name"]},
        {"confirm_name": "张三商贸 "},
        {"confirm_name": "别名", "display_name": "别名"},
    ]:
        with pytest.raises(ConsoleConfigError):
            submit(fleet, ACTION, action="delete", purge_data=purge, **fields)
    assert fleet.get_config()["clients"] == [card]
    assert not any(action == "delete" for _, action in fleet.engine.calls)
    assert submit(fleet, ACTION, action="delete", purge_data=purge, confirm_name="张三商贸") == "done"
    assert folder.exists() is not purge


@pytest.mark.parametrize("missing", [True, False])
def test_delete_rechecks_absence_even_when_down_reports_an_error(fleet, monkeypatch, missing):
    assert submit(fleet, display_name="客户") == "done"
    item = fleet.get_config()["clients"][0]
    name = item["client_name"]
    if missing:
        fleet.engine.live.clear()

    def down(registration, action):
        assert not missing and action == "delete"
        fleet.engine.live.pop(name)
        raise OSError("network not found")

    monkeypatch.setattr(fleet.engine, "execute", down)
    assert submit(fleet, ACTION, action="delete", confirm_name="客户") == "done"
    assert fleet.registry.runtime(name).exists() and not fleet.registry.path(name).exists()
    assert not fleet.get_config()["clients"]


def test_purge_retry_after_removing_directory_before_registration(fleet):
    assert submit(fleet, display_name="客户") == "done"
    name = fleet.get_config()["clients"][0]["client_name"]
    fleet.engine.live.clear()
    fleet.registry.runtime(name).rmdir()
    assert submit(fleet, ACTION, action="delete", purge_data=True, confirm_name="客户") == "done"
    assert not fleet.get_config()["clients"]
