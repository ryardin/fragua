"""Qué líneas cambiadas de una propuesta corren los tests del repo.

Se mide en un sandbox limpio, en una corrida de los tests aparte de la verificación: si medir
falla, la verificación no cambia y el control queda en "no aplica", con el motivo.

Cómo se mide depende del lenguaje: lo responde cada perfil de `fragua.stacks`.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from fragua import stacks
from fragua.gitio import git
from fragua.sandbox import Sandbox

_HUNK: Final = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_REPORT_TIMEOUT: Final = 300


@dataclass(frozen=True)
class FileLines:
    statements: frozenset[int]
    """Las líneas que son código."""
    missing: frozenset[int]
    """Las que no corrieron con los tests."""


@dataclass(frozen=True)
class Measured:
    files: Mapping[str, FileLines]
    """Por archivo de los pedidos; falta el que no se pudo analizar."""


@dataclass(frozen=True)
class Unmeasured:
    reason: str
    supported: bool = True
    """False si el perfil del repo todavía no sabe medir: no es una falla de esta corrida."""


type Coverage = Measured | Unmeasured


def changed_lines(source: Path, base: str, tree: str) -> dict[str, frozenset[int]]:
    """Las líneas nuevas o cambiadas de cada archivo de código que no es un test."""
    listing = git(source, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree)
    paths = [
        path
        for path in listing.split("\0")
        if path and stacks.is_code(path) and not stacks.is_test(path)
    ]
    found: dict[str, frozenset[int]] = {}
    for path in paths:
        diff = git(source, "diff", "-U0", "--no-renames", "--no-color", base, tree, "--", path)
        lines: set[int] = set()
        for hunk in _HUNK.finditer(diff):
            start, count = int(hunk[1]), int(hunk[2] if hunk[2] is not None else "1")
            lines.update(range(start, start + count))
        if lines:
            found[path] = frozenset(lines)
    return found


def unsupported(stack: str) -> Unmeasured | None:
    """Si el perfil todavía no sabe medir: así no hace falta abrir un sandbox para saberlo."""
    if stacks.profile(stack).coverage is not None:
        return None
    name = stacks.profile(stack).name
    return Unmeasured(f"Todavía no se mide la cobertura en {name}", supported=False)


def measure(
    sandbox: Sandbox, stack: str, test_command: str, timeout: float, paths: tuple[str, ...]
) -> Coverage:
    """Corre los tests midiendo y dice qué líneas de `paths` son código y cuáles no corrieron."""
    tool = stacks.profile(stack).coverage
    if tool is None:
        return unsupported(stack) or Unmeasured("no se pudo medir")
    prepared = sandbox.run(tool.prepare, _REPORT_TIMEOUT)
    if prepared.exit_code != 0:
        return Unmeasured("no se pudo preparar la medición")
    tests = sandbox.run(test_command, timeout, tool.environment)
    if tests.timed_out:
        return Unmeasured("los tests no terminaron a tiempo")
    report = sandbox.run(tool.report(paths), _REPORT_TIMEOUT)
    lines = report.output.strip().splitlines()
    if report.exit_code != 0 or not lines:
        return Unmeasured("no se pudo leer el resultado de la medición")
    return parse(lines[-1])


def parse(text: str) -> Coverage:
    """La línea JSON que imprime el informe de cobertura del perfil."""
    unreadable = Unmeasured("no se pudo leer el resultado de la medición")
    try:
        data: object = json.loads(text)
    except ValueError:
        return unreadable
    if data is None:
        return Unmeasured("los tests no corrieron código del repo")
    if not isinstance(data, dict):
        return unreadable
    files: dict[str, FileLines] = {}
    for path, value in cast(dict[str, object], data).items():
        if not isinstance(value, dict):
            continue
        lines = cast(dict[str, object], value)
        statements = _numbers(lines.get("statements"))
        files[path] = FileLines(statements, _numbers(lines.get("missing")) & statements)
    return Measured(files)


def _numbers(value: object) -> frozenset[int]:
    if not isinstance(value, list):
        return frozenset()
    return frozenset(item for item in cast(list[object], value) if isinstance(item, int))
