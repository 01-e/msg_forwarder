"""Loopback HTTP transport for monitoring and private configuration."""

import hmac
import json
import os
import re
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from threading import Event, Lock, Thread
from time import time_ns
from typing import Protocol, cast
from urllib.parse import urlsplit

import structlog

from fwd.adapters.console_snapshot import ConsoleSnapshot
from fwd.ports.console_config import ConfigReply, ConsoleConfigError

HOST = "127.0.0.1"
WILDCARD_HOST = "0.0.0.0"
PORT = 8765
_ASSETS = {
    "/": ("local_console.html", "text/html; charset=utf-8"),
    "/console.js": ("local_console.js", "text/javascript; charset=utf-8"),
    "/console.css": ("local_console.css", "text/css; charset=utf-8"),
}
_LOOPBACK_AUTHORITY = re.compile(r"(?:127\.0\.0\.1|localhost)(?::([1-9][0-9]{0,4}))?")
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors "
)
_LOG = structlog.get_logger(__name__)


def validate_address(host: str, port: int, *, allow_wildcard: bool = False) -> None:
    if host != HOST and not (allow_wildcard and host == WILDCARD_HOST):
        raise ValueError(
            "Console host must be 127.0.0.1 or 0.0.0.0" if allow_wildcard
            else "Console host must be 127.0.0.1"
        )
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Console port must be between 1 and 65535")


_POST_ROUTES = {
    "/api/config/deployment",
    "/api/config/rules",
    "/api/config/env",
    "/api/config/apply",
    "/api/config/chats",
    "/api/config/profiles",
    "/api/config/profile-login",
    "/api/config/profile-claim",
    "/api/config/profile-login/status",
    "/api/config/profile-login/cancel",
    "/api/config/save-apply",
    "/api/control/restart",
}
_BODY_LIMIT = 1024 * 1024


class ConfigEditor(Protocol):
    token: str
    origin: str

    def get_config(self) -> dict[str, object]: ...
    def post(self, path: str, body: dict[str, object]) -> ConfigReply: ...


@dataclass(frozen=True)
class FleetRoutes:
    configuration: ConfigEditor
    post_routes: frozenset[str]


def _json_object(items: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(items)
    if len(items) != len(values):
        raise ValueError("Duplicate JSON fields")
    return values


def _reject_constant(value: str) -> None:
    raise ValueError("Expected finite JSON data")


class _Handler(BaseHTTPRequestHandler):
    server_version = "msg-forwarder"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        # Request lines can contain arbitrary credentials and are never logged.
        pass

    def _frame_policy(self) -> str:
        view = cast(_Server, self.server).snapshot
        if isinstance(view, FleetRoutes):
            return "'none'; frame-src http://127.0.0.1:* http://localhost:*"
        # Only the Fleet iframe navigation sends its parent origin. Keep all
        # other responses (including direct visits and APIs) non-embeddable.
        port = os.environ.get("FWD_FLEET_EMBED_PORT", "8700")
        if (
            self.headers.get_all("Sec-Fetch-Dest") == ["iframe"]
            and re.fullmatch(r"[1-9][0-9]{0,4}", port)
            and int(port) <= 65535
        ):
            suffix = "" if port == "80" else f":{port}"
            for host in (HOST, "localhost"):
                parent = f"http://{host}{suffix}"
                if self.headers.get_all("Referer") == [parent + "/"]:
                    return parent
        return "'none'"

    def _respond(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        policy = self._frame_policy() if status == HTTPStatus.OK and self.path == "/" else "'none'"
        if policy.startswith("'none'"):
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP + policy)
        self.send_header("Connection", "close")
        if status == HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "GET")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: HTTPStatus, value: object) -> None:
        body = json.dumps(value, separators=(",", ":")).encode("ascii")
        self._respond(status, "application/json; charset=utf-8", body)

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        status = HTTPStatus(code)
        self._json(status, {"error": status.phrase})

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        view = cast(_Server, self.server).snapshot
        editor = view.configuration
        fleet = isinstance(view, FleetRoutes)
        routes = view.post_routes if isinstance(view, FleetRoutes) else _POST_ROUTES
        if self.command != "GET" and (
            self.command != "POST" or self.path not in routes or editor is None
        ):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return False
        configuration_route = fleet or self.command == "POST" or self.path == "/api/config"
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        authority = _LOOPBACK_AUTHORITY.fullmatch(hosts[0]) if len(hosts) == 1 else None
        if (
            authority is None
            or (authority[1] is not None and int(authority[1]) > 65535)
            or (origins and origins != [f"http://{hosts[0]}"])
            or "cross-site" in self.headers.get_all("Sec-Fetch-Site", [])
        ):
            if configuration_route:
                self._json(
                    HTTPStatus.FORBIDDEN,
                    {"code": "forbidden", "error": "Invalid console origin"},
                )
            else:
                self.send_error(HTTPStatus.FORBIDDEN)
            return False
        if configuration_route:
            if editor is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return False
            try:
                listener = urlsplit(editor.origin)
                request_origin = f"http://{hosts[0]}"
                referers = self.headers.get_all("Referer", [])
                # The container sees its internal port, while the browser uses the published port.
                valid_origin = (
                    (not fleet and listener.hostname == WILDCARD_HOST)
                    or int(authority[1] or 80) == listener.port
                ) and (
                    not referers
                    or len(referers) == 1 and self._origin(referers[0]) == request_origin
                )
            except ValueError:
                valid_origin = False
            if not valid_origin:
                self._json(
                    HTTPStatus.FORBIDDEN,
                    {"code": "forbidden", "error": "Invalid console origin"},
                )
                return False
            if self.command == "POST":
                tokens = self.headers.get_all("X-Console-Token", [])
                if len(tokens) != 1 or not hmac.compare_digest(
                    tokens[0].encode("utf-8"),
                    editor.token.encode("ascii"),
                ):
                    self._json(
                        HTTPStatus.FORBIDDEN,
                        {"code": "forbidden", "error": "Invalid console token"},
                    )
                    return False
        return True

    @staticmethod
    def _origin(value: str) -> str | None:
        parts = urlsplit(value)
        if parts.username is not None or parts.password is not None:
            return None
        return f"{parts.scheme}://{parts.netloc}"

    def _config_response(self, error: ConsoleConfigError) -> None:
        self._json(error.status, {"code": error.code, "error": str(error)})

    def _read_json(self) -> dict[str, object]:
        if (
            len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get_content_type() != "application/json"
        ):
            raise ConsoleConfigError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "content_type",
                "Expected application/json",
            )
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get("Transfer-Encoding") is not None
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
        ):
            raise ConsoleConfigError(
                HTTPStatus.BAD_REQUEST, "bad_request", "Invalid Content-Length"
            )
        size = int(lengths[0])
        if size > _BODY_LIMIT:
            raise ConsoleConfigError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "body_too_large",
                "Request exceeds 1 MiB",
            )
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_json_object,
                parse_constant=_reject_constant,
            )
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, RecursionError):
            raise ConsoleConfigError(
                HTTPStatus.BAD_REQUEST, "bad_request", "Expected a UTF-8 JSON object"
            ) from None

    def do_POST(self) -> None:
        editor = cast(_Server, self.server).snapshot.configuration
        assert editor is not None
        try:
            reply = editor.post(self.path, self._read_json())
        except ConsoleConfigError as error:
            self._config_response(error)
            return
        except Exception:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"code": "unavailable", "error": "Configuration operation unavailable"},
            )
            return
        sent = False
        try:
            self._json(reply.status, reply.data)
            self.wfile.flush()
            sent = True
        finally:
            if reply.after_send is not None:
                reply.after_send(sent)

    def do_GET(self) -> None:
        try:
            request = urlsplit(self.path)
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        if request.scheme or request.netloc or request.fragment or request.query:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        server = cast(_Server, self.server)
        view = server.snapshot
        route = "/api/fleet" if isinstance(view, FleetRoutes) else "/api/config"
        if request.path == route and view.configuration is not None:
            try:
                self._json(HTTPStatus.OK, view.configuration.get_config())
            except ConsoleConfigError as error:
                self._config_response(error)
            except Exception:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"code": "unavailable", "error": "Configuration unavailable"},
                )
        elif request.path == "/api/snapshot" and not isinstance(view, FleetRoutes):
            try:
                payload = view.read(
                    now_ms=time_ns() // 1_000_000,
                    stopped=server.stopping.is_set,
                )
            except Exception:
                _LOG.warning("Local console snapshot unavailable")
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
                return
            self._json(HTTPStatus.OK, payload)
        elif request.path in server.assets:
            content_type, body = server.assets[request.path]
            self._respond(HTTPStatus.OK, content_type, body)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)


class _Server(ThreadingMixIn, HTTPServer):
    allow_reuse_address = os.name != "nt"
    timeout = 0.15
    request_queue_size = 8

    def __init__(
        self,
        host: str,
        port: int,
        snapshot: ConsoleSnapshot | FleetRoutes,
        assets: dict[str, tuple[str, bytes]],
    ) -> None:
        self.snapshot = snapshot
        self.assets = assets
        self.stopping = Event()
        self._active_lock = Lock()
        self._active: set[socket.socket] = set()
        super().__init__((host, port), _Handler)

    def process_request(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        client = cast(socket.socket, request)
        with self._active_lock:
            if self.stopping.is_set() or len(self._active) >= self.request_queue_size:
                self.shutdown_request(client)
                return
            self._active.add(client)
            client.settimeout(1.0)
        super().process_request(client, client_address)

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int],
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._active_lock:
                self._active.discard(cast(socket.socket, request))

    def handle_error(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        if not self.stopping.is_set():
            _LOG.warning("Local console request interrupted")

    def serve(self) -> None:
        try:
            while not self.stopping.is_set():
                self.handle_request()
        except Exception:
            _LOG.warning("Local console service stopped")

    def stop(self) -> None:
        with self._active_lock:
            self.stopping.set()
            for client in self._active:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


@contextmanager
def start_console(
    host: str, port: int, snapshot: ConsoleSnapshot | FleetRoutes, *, allow_wildcard: bool = False
) -> Iterator[Thread]:
    fleet = isinstance(snapshot, FleetRoutes)
    validate_address(host, port, allow_wildcard=allow_wildcard and not fleet)
    root = Path(__file__).parent
    assets = {
        url: (content_type, root.joinpath(
            filename.replace("local_console", "fleet_admin") if fleet else filename
        ).read_bytes())
        for url, (filename, content_type) in _ASSETS.items()
    }
    with _Server(host, port, snapshot, assets) as server:
        worker = Thread(target=server.serve, name="fwd-console")
        worker.start()
        try:
            yield worker
        finally:
            server.stop()
            worker.join()
