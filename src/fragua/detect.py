"""Detecta el stack de un repo y cómo se prueba, leyendo archivos sin ejecutar nada."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol, cast

from fragua.config.models import Stack


class RepoFiles(Protocol):
    def paths(self) -> frozenset[str]: ...
    def read(self, path: str) -> str: ...


@dataclass(frozen=True)
class Detection:
    stack: Stack
    test_command: str | None
    """`None` si se reconoce el stack pero no cómo se prueba."""
    reason: str


_PYTHON_MANIFESTS: Final = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")
_PYTHON_RUNNERS: Final = (("uv.lock", "uv run "), ("poetry.lock", "poetry run "))
_NODE_RUNNERS: Final = (
    ("pnpm-lock.yaml", "pnpm test"),
    ("yarn.lock", "yarn test"),
    ("package-lock.json", "npm test"),
)
VERIFY: Final = "scripts/verify.sh"


def _node(files: RepoFiles, paths: frozenset[str]) -> Detection:
    try:
        manifest: object = json.loads(files.read("package.json"))
    except ValueError:
        return Detection(Stack.NODE, None, "package.json no se puede leer")
    scripts: object = (
        cast(Mapping[str, object], manifest).get("scripts") if isinstance(manifest, dict) else None
    )
    test: object = (
        cast(Mapping[str, object], scripts).get("test") if isinstance(scripts, dict) else None
    )
    # `npm init` deja un script `test` que siempre falla.
    if not isinstance(test, str) or not test.strip() or "no test specified" in test:
        return Detection(Stack.NODE, None, "package.json no define un script `test`")
    for lockfile, command in _NODE_RUNNERS:
        if lockfile in paths:
            return Detection(Stack.NODE, command, f"script `test` de package.json y {lockfile}")
    return Detection(Stack.NODE, "npm test", "script `test` de package.json")


def _python(files: RepoFiles, paths: frozenset[str]) -> Detection:
    prefix = next((command for lock, command in _PYTHON_RUNNERS if lock in paths), "")
    evidence = next((path for path in ("pytest.ini", "conftest.py") if path in paths), None)
    if evidence is None and "tests/conftest.py" in paths:
        evidence = "tests/conftest.py"
    if evidence is None:
        candidates = [path for path in (*_PYTHON_MANIFESTS, "tox.ini") if path in paths]
        candidates += sorted(
            path for path in paths if re.fullmatch(r"(requirements/)?[\w.-]*\.(txt|in)", path)
        )
        evidence = next((p for p in candidates if re.search(r"\bpytest\b", files.read(p))), None)
    if evidence:
        return Detection(Stack.PYTHON, f"{prefix}python -m pytest", f"pytest en {evidence}")
    if any(re.fullmatch(r"(tests?/)?(.*/)?test_\w+\.py", path) for path in paths):
        return Detection(Stack.PYTHON, f"{prefix}python -m unittest", "archivos test_*.py")
    return Detection(Stack.PYTHON, None, "no se encontraron tests")


def detect(files: RepoFiles) -> tuple[Detection, ...]:
    """Una detección por stack reconocido en la raíz del repo; puede haber más de una."""
    paths = files.paths()
    found: list[Detection] = []
    if any(manifest in paths for manifest in _PYTHON_MANIFESTS):
        found.append(_python(files, paths))
    if "package.json" in paths:
        found.append(_node(files, paths))
    if VERIFY in paths:
        # Un comando único de verificación, si existe, manda sobre lo deducido.
        return tuple(Detection(d.stack, f"bash {VERIFY}", VERIFY) for d in found)
    return tuple(found)
