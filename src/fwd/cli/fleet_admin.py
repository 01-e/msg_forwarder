"""Repository-local Fleet Admin entry point. Never load the forwarding .env."""

import argparse
import os
import signal
import webbrowser
from pathlib import Path
from threading import Event

import structlog

from fwd.adapters.fleet_docker import Docker
from fwd.adapters.fleet_files import FleetFiles
from fwd.adapters.local_console import HOST, FleetRoutes, start_console
from fwd.application.fleet import ROUTES, Fleet

PORT = 8700
_LOG = structlog.get_logger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="客户开户与实例管理总控台")
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[3] / "deploy" / "docker"
    if not (root / "docker-compose.yml").is_file():
        _LOG.error("请从源码仓库运行 Fleet Admin，未找到 Compose 模板。")
        return 1
    service = Fleet(FleetFiles(root), Docker(root))
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        with start_console(HOST, PORT, FleetRoutes(service, ROUTES)) as worker:
            _LOG.info("fleet_ready", url=service.origin, pid=os.getpid())
            if args.open_browser:
                webbrowser.open_new_tab(service.origin + "/")
            while worker.is_alive():
                if stop.wait(0.5):
                    return 0
            return 1
    except OSError:
        _LOG.error("无法启动总控台，请检查端口 8700 是否已占用以及页面资源是否完整。")
        return 1
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
