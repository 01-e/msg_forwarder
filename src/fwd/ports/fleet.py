"""Host management boundaries; no access to forwarding databases."""

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

Registration = dict[str, str]


@dataclass(frozen=True)
class Instance:
    container: str = ""
    state: str = "missing"
    image: str = ""
    image_id: str = ""
    memory: str = ""
    ready: bool = False


@dataclass
class Inventory:
    projects: set[str] = field(default_factory=set)
    ports: set[int] = field(default_factory=set)
    instances: dict[str, Instance] = field(default_factory=dict)


class Registry(Protocol):
    def lock(self, project: str = "") -> AbstractContextManager[None]: ...
    def scan(self) -> tuple[list[Registration], int]: ...
    def read(self, name: str) -> Registration: ...
    def runtime(self, name: str) -> Path: ...
    def default(self) -> str: ...
    def save_default(self, image: str) -> None: ...
    def create(
        self, label: str, reserved: set[int], projects: set[str]
    ) -> Registration: ...
    def update(self, item: Registration, image: str) -> Registration: ...
    def retire(self, item: Registration, purge: bool) -> None: ...


class Engine(Protocol):
    def inventory(
        self, clients: list[Registration], *, metrics: bool = True
    ) -> Inventory: ...
    def prepare(self, image: str) -> str: ...
    def execute(self, item: Registration, action: str) -> None: ...
    def empty(self, item: Registration, image_id: str) -> None: ...
