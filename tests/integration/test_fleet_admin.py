import json
from http.client import HTTPConnection
from threading import Thread

import pytest

from fwd.adapters import local_console as http
from fwd.adapters.fleet_files import FleetFiles
from fwd.application.fleet import ACTION, DEFAULT, ROUTES, Fleet
from fwd.ports.fleet import Inventory


class Empty:
    def inventory(self, clients, **options):
        return Inventory()


@pytest.fixture
def service(tmp_path):
    fleet = Fleet(FleetFiles(tmp_path), Empty())
    routes = http.FleetRoutes(fleet, ROUTES)
    with (
        pytest.raises(ValueError),
        http.start_console("0.0.0.0", 8700, routes, allow_wildcard=True),
    ):
        pytest.fail("public bind")
    with http._Server("127.0.0.1", 0, routes, {"/": ("text/html", b"test")}) as server:
        port = server.server_port
        fleet.origin = f"http://127.0.0.1:{port}"
        thread = Thread(target=server.serve)
        thread.start()

        def call(path="/api/fleet", body=None, headers=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=4)
            try:
                conn.request(
                    "GET" if body is None else "POST", path, body, headers or {}
                )
                result = conn.getresponse()
                assert result.getheader("Cache-Control") == "no-store"
                assert "frame-ancestors 'none'" in result.getheader(
                    "Content-Security-Policy"
                )
                return result.status, result.read()
            finally:
                conn.close()

        try:
            yield call, fleet
        finally:
            server.stop()
            thread.join(3)
            fleet.close()


def test_loopback(service):
    request, fleet = service
    for headers in [
        {"Host": "127.0.0.1:1"},
        {"Host": "other.invalid"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://example.invalid"},
        {"Referer": "http://localhost:82/x"},
    ]:
        assert request(headers=headers)[0] == 403
        assert request("/", headers=headers)[0] == 403
    assert request("/api/snapshot")[0] == 404
    assert request("/api/config")[0] == 404
    assert request("/api/config/env", b"{}")[0] == 405
    assert request("/")[1] == b"test"
    assert (
        request(
            headers={"Host": fleet.origin.replace("http://127.0.0.1", "localhost")}
        )[0]
        == 200
    )


def test_writes(service):
    request, fleet = service
    result = json.loads(request()[1])
    assert not fleet.registry.root.exists()
    headers = {"Origin": fleet.origin, "Content-Type": "application/json"}
    payload = json.dumps(dict(image="repo:v2", revision=result["revision"]))
    for token in ["", "other"]:
        assert (
            request(DEFAULT, payload, dict(headers, **{"X-Console-Token": token}))[0]
            == 403
        )
    headers["X-Console-Token"] = result["token"]
    assert (
        request(DEFAULT, payload, dict(headers, Origin="http://bad.invalid"))[0] == 403
    )
    assert (
        request(DEFAULT, payload, dict(headers, **{"Content-Type": "text/plain"}))[0]
        == 415
    )
    assert request(DEFAULT, '{"image":"a","image":"b"}', headers)[0] == 400
    assert request(ACTION, "{}", headers)[0] == 400
    assert request(DEFAULT, payload, headers)[0] == 200
    assert request(DEFAULT, payload, headers)[0] == 409
    assert json.loads(request()[1])["default_image"] == "repo:v2"
