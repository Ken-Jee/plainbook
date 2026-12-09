from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Protocol


class SecretError(Exception):
    pass


class SecretStore(Protocol):
    def get(self, name: str) -> str | None: ...


class EnvSecretStore:

    def __init__(self, environ=None):
        self._env = os.environ if environ is None else environ

    def get(self, name: str) -> str | None:
        direct = self._env.get(name)
        if direct:
            return direct
        path = self._env.get(name + "_FILE")
        if not path:
            return None
        p = Path(path)
        try:
            info = p.stat()
        except FileNotFoundError:
            raise SecretError(f"{name}_FILE points at a file that does not exist") from None
        if info.st_size == 0:  # an empty file holds nothing to protect: the setting is unset
            return None
        mode = info.st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SecretError(f"{name}_FILE must not be readable by group or others (chmod 600)")
        value = p.read_text().strip()
        return value or None


def default_store() -> SecretStore:
    return EnvSecretStore()
