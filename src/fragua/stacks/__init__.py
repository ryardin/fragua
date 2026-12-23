"""Perfiles de lenguaje. Fuera de este paquete, Fragua no nombra ningún lenguaje.

Para sumar uno: un módulo con su `PROFILE`, agregado a `_ALL`, y su imagen en `images/<nombre>/`.
"""

from collections.abc import Iterable, Mapping
from typing import Annotated, Final

from pydantic import AfterValidator

from fragua.errors import FraguaError
from fragua.stacks import node, python
from fragua.stacks.base import CoverageTool, Detection, InstallPlan, Profile, RepoFiles

__all__ = [
    "PLACEHOLDER",
    "PROFILES",
    "RUNTIME",
    "SANDBOX_INTERPRETER",
    "TOOLS_INTERPRETER",
    "VERIFY",
    "CoverageTool",
    "Detection",
    "InstallPlan",
    "Profile",
    "RepoFiles",
    "StackName",
    "changes_data",
    "detect",
    "failures",
    "has_tests",
    "is_assertion",
    "is_code",
    "is_test",
    "missing_tool",
    "profile",
]

_ALL: Final = (python.PROFILE, node.PROFILE)
PROFILES: Final[Mapping[str, Profile]] = {item.name: item for item in _ALL}
RUNTIME: Final = python.NAME
"""El perfil cuya imagen corre las herramientas propias de Fragua, como el proxy."""
TOOLS_INTERPRETER: Final = "/usr/local/bin/python"
"""Con qué corren esas herramientas dentro de la imagen de `RUNTIME`."""
PLACEHOLDER: Final = "{python}"
"""En los comandos de un dataset: el intérprete con que corren sus scripts."""
SANDBOX_INTERPRETER: Final = "python"
"""Lo que reemplaza a `PLACEHOLDER` dentro del sandbox."""
VERIFY: Final = "scripts/verify.sh"
"""Un comando único de verificación del repo: si existe, manda sobre lo que deduce el perfil."""


def profile(name: str) -> Profile:
    try:
        return PROFILES[name]
    except KeyError:
        raise FraguaError(
            f"no hay perfil para el stack `{name}`. Disponibles: {', '.join(PROFILES)}"
        ) from None


def _known(name: str) -> str:
    if name not in PROFILES:
        raise ValueError(f"stack desconocido `{name}`; disponibles: {', '.join(PROFILES)}")
    return name


StackName = Annotated[str, AfterValidator(_known)]


def detect(files: RepoFiles) -> tuple[Detection, ...]:
    """Una detección por stack reconocido en la raíz del repo; puede haber más de una."""
    paths = files.paths()
    found = tuple(item.detect(files, paths) for item in _ALL if item.recognizes(paths))
    if VERIFY in paths:
        return tuple(Detection(d.stack, f"bash {VERIFY}", VERIFY) for d in found)
    return found


def failures(output: str) -> frozenset[str]:
    """Los tests que fallaron, según las herramientas de cualquier perfil."""
    return frozenset(
        item.strip()
        for each in _ALL
        for pattern in each.failures
        for item in pattern.findall(output)
    )


def is_test(path: str) -> bool:
    """Si el archivo es un test o lo acompaña, para algún perfil."""
    return any(each.tests.search(path) for each in _ALL)


def changes_data(paths: Iterable[str]) -> tuple[str, ...]:
    """Los archivos que cambian el esquema o los datos de una base, para algún perfil."""
    return tuple(
        path for path in paths if any(each.data and each.data.search(path) for each in _ALL)
    )


def has_tests(paths: Iterable[str]) -> bool:
    """Si hay al menos un test escrito en el lenguaje de algún perfil."""
    return any(
        each.tests.search(path) and each.code.search(path) for path in paths for each in _ALL
    )


def is_code(path: str) -> bool:
    """Si es un archivo de código de algún lenguaje con perfil."""
    return any(each.code.search(path) for each in _ALL)


def is_assertion(path: str, line: str) -> bool:
    """Si la línea de un test comprueba algo, según el perfil del lenguaje del archivo."""
    return any(
        each.assertion and each.code.search(path) and each.assertion.search(line) for each in _ALL
    )


def missing_tool(line: str) -> bool:
    """Si la línea dice que falta la herramienta de tests, en el idioma de algún perfil."""
    return any(each.missing_tool and each.missing_tool.fullmatch(line) for each in _ALL)
