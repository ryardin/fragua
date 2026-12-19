"""Archivos JSON Lines append-only, seguros entre hilos del mismo proceso."""

import json
import os
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

from fragua.errors import FraguaError

_LOCK = threading.Lock()


class CorruptLine(FraguaError):
    def __init__(self, location: str) -> None:
        super().__init__(f"{location}: línea JSON inválida")
        self.location = location


def append_line(path: Path, line: str) -> None:
    """Agrega una línea con una sola escritura, para que un corte no mezcle registros."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = line.encode() + b"\n"
    with _LOCK, path.open("ab", buffering=0) as handle:
        handle.write(data)
        os.fsync(handle.fileno())


def read_lines(path: Path) -> Iterator[tuple[str, Mapping[str, object] | CorruptLine]]:
    """Recorre `(ubicación, objeto)`; una línea ilegible se entrega como `CorruptLine`."""
    if not path.exists():
        return
    for number, raw in enumerate(path.read_bytes().split(b"\n"), start=1):
        if not raw.strip():
            continue
        location = f"{path}:{number}"
        try:
            parsed: object = json.loads(raw)
        except ValueError:
            yield location, CorruptLine(location)
            continue
        if isinstance(parsed, dict):
            yield location, cast(dict[str, object], parsed)
        else:
            yield location, CorruptLine(location)
