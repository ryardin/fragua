"""Decide si una propuesta pasa los tests, teniendo en cuenta lo que ya fallaba."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from fragua.sandbox import CommandResult

# Una falla por línea, sin duraciones ni detalles que cambian entre corridas.
_FAILURES: Final = (
    re.compile(r"^(?:FAILED|ERROR) (?!\()(.+?)(?: - .*)?$", re.MULTILINE),  # pytest
    re.compile(r"^(?:FAIL|ERROR): (.+)$", re.MULTILINE),  # unittest
    re.compile(r"^\s*✖ (.+?) \([\d.]+ms\)$", re.MULTILINE),  # node --test
    re.compile(r"^\s*not ok \d+ -? ?(.+)$", re.MULTILINE),  # TAP
    re.compile(r"^\s+● (.+)$", re.MULTILINE),  # jest
    re.compile(r"^\s*FAIL\s+(.+)$", re.MULTILINE),  # vitest
    re.compile(r"^\s+\d+\) (.+)$", re.MULTILINE),  # mocha
    re.compile(r"^\*\*\* Error compiling '(.+?)'", re.MULTILINE),  # python -m compileall
)
_COLOR: Final = re.compile(r"\x1b\[[0-9;]*m")


def failures(output: str) -> frozenset[str]:
    text = _COLOR.sub("", output)
    return frozenset(item.strip() for pattern in _FAILURES for item in pattern.findall(text))


@dataclass(frozen=True)
class Verification:
    result: Literal["passed", "no_new_failures", "failed"]
    output: str

    @property
    def accepted(self) -> bool:
        return self.result != "failed"


type Verify = Callable[[str], Verification]
"""Recibe la versión de la propuesta (un árbol de git) y la prueba en un entorno limpio."""


def judge(before: CommandResult, after: CommandResult) -> Verification:
    """Si los tests ya fallaban, alcanza con no sumar fallas; pero solo si se pueden identificar."""
    if after.exit_code == 0:
        return Verification("passed", after.output)
    # Con otro código de salida falló algo distinto, aunque la lista de tests coincida.
    if before.exit_code in (0, None) or after.exit_code != before.exit_code:
        return Verification("failed", after.output)
    known, current = failures(before.output), failures(after.output)
    if current and current <= known and not (before.truncated or after.truncated):
        return Verification("no_new_failures", after.output)
    return Verification("failed", after.output)
