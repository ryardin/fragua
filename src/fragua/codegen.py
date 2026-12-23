"""Código generado: lo que el repo declara en `.fragua/codegen.yaml`.

El Coder no edita esos archivos: cambia su fuente. Al terminar, Fragua corre el generador del
repo en un sandbox limpio y toma de ahí solo los archivos declarados como generados, con un tope
de tamaño. Al retomar un PR, en cambio, solo compara: si no coinciden, el control falla.
"""

from dataclasses import dataclass
from typing import Final

from fragua.coder.draft import CodegenFile
from fragua.coder.tools import tail
from fragua.errors import FraguaError
from fragua.sandbox import Sandbox

_MAX_BYTES: Final = 20_000_000
_LIST_TIMEOUT: Final = 300
# Las dependencias de Node pueden estar dentro de la copia: no son código generado del repo.
_LIST: Final = "find . -name node_modules -prune -o -type f -print0"


@dataclass(frozen=True)
class Regenerated:
    updated: tuple[str, ...] = ()
    """Lo que Fragua tuvo que regenerar. Vacío si ya coincidía."""


@dataclass(frozen=True)
class Stale:
    paths: tuple[str, ...]
    """Los archivos generados que no coinciden con lo que produce su fuente."""


@dataclass(frozen=True)
class Failed:
    reason: str


type Codegen = Regenerated | Stale | Failed

type Files = dict[str, tuple[bytes, bool]]


def generate(sandbox: Sandbox, spec: CodegenFile, timeout: float) -> Files | Failed:
    """Corre el generador y lee lo que dejó en los archivos declarados como generados."""
    ran = sandbox.run(spec.command, timeout)
    if ran.timed_out:
        return Failed(f"`{spec.command}` no terminó a tiempo")
    if ran.exit_code != 0:
        return Failed(f"`{spec.command}` falló (código {ran.exit_code}):\n{tail(ran.output)}")
    listing = sandbox.run(_LIST, _LIST_TIMEOUT)
    if listing.exit_code != 0 or listing.truncated:
        return Failed("no se pudieron listar los archivos generados")
    paths = [
        path.removeprefix("./")
        for path in listing.output.split("\0")
        if path.startswith("./") and spec.generates(path.removeprefix("./"))
    ]
    try:
        return sandbox.export(paths, _MAX_BYTES)
    except FraguaError as exc:
        return Failed(f"no se pudieron leer los archivos generados: {exc}")
