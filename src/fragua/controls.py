"""Controles de Fragua sobre una propuesta: reglas fijas, sin el modelo.

Cada uno mira la propuesta (un árbol de la copia del repo) contra su base y da un resultado:

- `fragua/test-diff`: si cambia o borra comprobaciones de tests que ya existían. Es un riesgo
  que una persona tiene que mirar (`test-assertions-changed`), no una falla.
- `fragua/dependencies`: si las dependencias que agrega o cambia piden una versión exacta y, si
  el repo usa lockfile, si también lo actualiza. Si no, falla.
- `fragua/codegen`: si el código generado (`.fragua/codegen.yaml`) coincide con lo que produce su
  fuente. Fragua lo regenera al terminar la propuesta; al retomar un PR, solo compara.
- `fragua/coverage`: qué parte de las líneas de código cambiadas corren los tests. Falla bajo el
  mínimo configurado. Si el repo no tiene tests o no se pudo medir, no aplica, y lo dice.

Lo que depende del lenguaje (qué es una comprobación, cómo se declaran las dependencias) lo
responde cada perfil de `fragua.stacks`. En `fragua run` cada control se publica en el PR como un
check, y si alguno falla el Coder lo corrige como con la CI.
"""

import difflib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from fragua import osv, stacks
from fragua.codegen import Codegen, Failed, Regenerated, Stale
from fragua.coder.draft import Draft
from fragua.connect import BareRepoFiles
from fragua.coverage import Coverage, Measured, Unmeasured, changed_lines
from fragua.errors import FraguaError
from fragua.gitio import git

TEST_DIFF: Final = "fragua/test-diff"
DEPENDENCIES: Final = "fragua/dependencies"
COVERAGE: Final = "fragua/coverage"
CODEGEN: Final = "fragua/codegen"
NEW_DEPENDENCIES: Final = "fragua/new-dependencies"
_LISTED_IDS: Final = 5
MIN_COVERAGE: Final = 80
"""Por ciento de las líneas cambiadas que tienen que correr los tests, si no se configura otro."""
_LISTED: Final = 20


class Verdict(StrEnum):
    PASSED = "pasó"
    RISK = "riesgo"
    """No falla, pero una persona tiene que mirarlo."""
    FAILED = "falló"
    NOT_APPLICABLE = "no aplica"


@dataclass(frozen=True)
class Finding:
    name: str
    verdict: Verdict
    title: str
    details: tuple[str, ...] = ()


def changed_paths(source: Path, base: str, tree: str) -> list[str]:
    """Los archivos que cambian entre dos árboles o commits."""
    listing = git(source, "diff-tree", "-r", "-z", "--no-renames", "--name-only", base, tree)
    return [path for path in listing.split("\0") if path]


def _text(files: BareRepoFiles, paths: frozenset[str], path: str) -> list[str]:
    return files.read(path).replace("\r\n", "\n").splitlines() if path in paths else []


def test_diff(source: Path, base: str, tree: str) -> Finding:
    """Las comprobaciones que la propuesta cambia o borra en tests que ya existían."""
    before, after = BareRepoFiles(source, base), BareRepoFiles(source, tree)
    old_paths, new_paths = before.paths(), after.paths()
    touched: list[str] = []
    for path in changed_paths(source, base, tree):
        if path not in old_paths or not stacks.is_test(path):
            continue
        old, new = _text(before, old_paths, path), _text(after, new_paths, path)
        added = {line.strip() for line in new}
        for tag, start, end, _, _ in difflib.SequenceMatcher(None, old, new).get_opcodes():
            if tag not in ("replace", "delete"):
                continue
            for line in old[start:end]:
                # Una línea que solo cambió de sangría o de lugar sigue comprobando lo mismo.
                if line.strip() not in added and stacks.is_assertion(path, line):
                    touched.append(f"`{path}`: `{line.strip()}`")
    if not touched:
        return Finding(TEST_DIFF, Verdict.PASSED, "No cambia comprobaciones de tests existentes")
    return Finding(
        TEST_DIFF,
        Verdict.RISK,
        f"Cambia o borra {_count(len(touched), 'comprobación', 'comprobaciones')} de tests que "
        "ya existían (test-assertions-changed): revisá que no se hayan relajado",
        _listed(touched),
    )


def _declared(source: Path, version: str) -> tuple[dict[str, str], frozenset[str]]:
    files = BareRepoFiles(source, version)
    paths = files.paths()
    found: dict[str, str] = {}
    for profile in stacks.PROFILES.values():
        if profile.dependencies is None or not profile.recognizes(paths):
            continue
        for name, wanted in profile.dependencies(files, paths).items():
            found[f"{profile.name}:{name}"] = wanted
    return found, paths


def dependencies(source: Path, base: str, tree: str) -> Finding:
    """Cada dependencia nueva o cambiada pide una versión exacta y queda en el lockfile."""
    try:
        old, _ = _declared(source, base)
    except FraguaError as exc:
        return Finding(DEPENDENCIES, Verdict.NOT_APPLICABLE, f"No se pudo leer la base: {exc}")
    try:
        new, paths = _declared(source, tree)
    except FraguaError as exc:
        return Finding(DEPENDENCIES, Verdict.FAILED, f"Un manifiesto no se puede leer: {exc}")
    changed = {key: wanted for key, wanted in new.items() if old.get(key) != wanted}
    if not changed:
        return Finding(DEPENDENCIES, Verdict.PASSED, "No agrega ni cambia dependencias")
    problems: list[str] = []
    for key, wanted in sorted(changed.items()):
        stack, name = key.split(":", 1)
        if not stacks.PROFILES[stack].pinned(wanted):
            shown = wanted or "sin versión"
            problems.append(f"`{name}` pide `{shown}`: tiene que ser una versión exacta")
    touched = set(changed_paths(source, base, tree))
    for stack in sorted({key.split(":", 1)[0] for key in changed}):
        locks = [lock for lock in stacks.PROFILES[stack].lockfiles if lock in paths]
        if locks and not touched.intersection(locks):
            problems.append(f"cambian dependencias y no se actualizó `{locks[0]}`")
    names = ", ".join(f"`{key.split(':', 1)[1]}`" for key in sorted(changed))
    if problems:
        return Finding(
            DEPENDENCIES,
            Verdict.FAILED,
            f"Las dependencias no quedan fijadas: {_count(len(problems), 'problema', 'problemas')}",
            _listed(problems),
        )
    return Finding(DEPENDENCIES, Verdict.PASSED, f"Dependencias fijadas: {names}")


def coverage(
    source: Path, base: str, tree: str, measured: Coverage | None, minimum: int
) -> Finding:
    """Qué parte de las líneas de código cambiadas corren los tests, contra el mínimo."""
    changed = changed_lines(source, base, tree)
    if not changed:
        return Finding(COVERAGE, Verdict.PASSED, "No cambia líneas de código")
    if not stacks.has_tests(BareRepoFiles(source, tree).paths()):
        return Finding(COVERAGE, Verdict.NOT_APPLICABLE, "El repo no tiene tests")
    if not isinstance(measured, Measured):
        reason = measured.reason if measured else "no se midió"
        if isinstance(measured, Unmeasured) and not measured.supported:
            return Finding(COVERAGE, Verdict.NOT_APPLICABLE, reason)
        return Finding(COVERAGE, Verdict.NOT_APPLICABLE, f"No se pudo medir: {reason}")
    total, covered, missing = 0, 0, list[str]()
    for path, lines in sorted(changed.items()):
        found = measured.files.get(path)
        if found is None:
            continue
        code = lines & found.statements
        uncovered = code & found.missing
        total += len(code)
        covered += len(code) - len(uncovered)
        if uncovered:
            missing.append(f"`{path}`: {_ranges(uncovered)}")
    if not total:
        return Finding(
            COVERAGE, Verdict.PASSED, "Las líneas cambiadas no son código que se ejecute"
        )
    share = covered * 100 // total
    counted = f"{covered} de {_count(total, 'línea cambiada', 'líneas cambiadas')} ({share} %)"
    if covered * 100 >= minimum * total:
        return Finding(COVERAGE, Verdict.PASSED, f"Los tests corren {counted}", _listed(missing))
    return Finding(
        COVERAGE,
        Verdict.FAILED,
        f"Los tests corren solo {counted}; el mínimo es {minimum} %. "
        "Faltan tests para las líneas sin cubrir",
        _listed(missing),
    )


def _ranges(lines: frozenset[int]) -> str:
    """`línea 3` o `líneas 3, 5 a 7`."""
    parts: list[str] = []
    numbers = sorted(lines)
    start = previous = numbers[0]
    for number in [*numbers[1:], None]:
        if number is not None and number == previous + 1:
            previous = number
            continue
        parts.append(str(start) if start == previous else f"{start} a {previous}")
        if number is not None:
            start = previous = number
    return f"{'línea' if len(numbers) == 1 else 'líneas'} {', '.join(parts)} sin cubrir"


def codegen(source: Path, tree: str, result: Codegen | None) -> Finding:
    """Si el código generado de la propuesta coincide con lo que produce su fuente."""
    try:
        spec = Draft(source, tree).codegen
    except FraguaError as exc:
        title = "No se puede leer qué código es generado"
        return Finding(CODEGEN, Verdict.FAILED, title, (str(exc),))
    if spec is None:
        return Finding(CODEGEN, Verdict.NOT_APPLICABLE, "El repo no declara código generado")
    command = f"`{spec.command}`"
    match result:
        case None:
            return Finding(CODEGEN, Verdict.NOT_APPLICABLE, "No se comprobó el código generado")
        case Regenerated(updated=()):
            return Finding(CODEGEN, Verdict.PASSED, "El código generado coincide con su fuente")
        case Regenerated(updated=updated):
            files = _count(len(updated), "archivo", "archivos")
            title = f"Fragua regeneró {files} con {command}"
            return Finding(CODEGEN, Verdict.PASSED, title, _listed([f"`{p}`" for p in updated]))
        case Stale(paths=paths):
            files = _count(len(paths), "archivo", "archivos")
            title = (
                f"El código generado no coincide con su fuente ({files}): se regenera con {command}"
            )
            return Finding(CODEGEN, Verdict.FAILED, title, _listed([f"`{p}`" for p in paths]))
        case Failed(reason=reason):
            title = "No se pudo regenerar el código generado"
            return Finding(CODEGEN, Verdict.FAILED, title, (reason,))


type Lookup = Callable[[Sequence[osv.Package]], list[tuple[str, ...]]]
"""Las vulnerabilidades conocidas de cada paquete (ver `fragua.osv`)."""

_PENDING_CHECKS: Final = (
    "Todavía no se revisan nombres parecidos a paquetes conocidos, antigüedad, mantenedores "
    "ni licencia"
)


def _exact(wanted: str) -> str | None:
    """`==2.31.0`, `===2.31.0` o `1.2.3` → la versión; un rango, una URL o varias, None."""
    found = re.fullmatch(r"[=v\s]*(\d[\w.+!-]*)", wanted.strip())
    return found[1] if found and " | " not in wanted else None


def new_dependencies(source: Path, base: str, tree: str, lookup: Lookup | None) -> Finding:
    """Cada dependencia nueva o actualizada, con sus vulnerabilidades conocidas (new-dependency)."""
    try:
        old, _ = _declared(source, base)
        new, _ = _declared(source, tree)
    except FraguaError:
        return Finding(
            NEW_DEPENDENCIES, Verdict.NOT_APPLICABLE, "No se pueden leer los manifiestos"
        )
    changed = sorted((key, wanted) for key, wanted in new.items() if old.get(key) != wanted)
    if not changed:
        return Finding(NEW_DEPENDENCIES, Verdict.PASSED, "No agrega ni actualiza dependencias")
    queries: list[osv.Package] = []
    queried: list[str] = []
    lines: dict[str, str] = {}
    for key, wanted in changed:
        stack, name = key.split(":", 1)
        version, ecosystem = _exact(wanted), stacks.PROFILES[stack].ecosystem
        label = f"`{name}` {version or wanted}"
        if version is None or ecosystem is None:
            lines[key] = f"{label}: no se consulta en OSV (no es una versión exacta de un registro)"
            continue
        queries.append(osv.Package(ecosystem, name, version))
        queried.append(key)
        lines[key] = label
    vulnerable = 0
    problem = ""
    if queries and lookup is None:
        problem = "No se consultó OSV"
    elif queries and lookup is not None:
        try:
            found = lookup(queries)
        except FraguaError as exc:
            problem = f"No se pudo consultar OSV: {exc}"
        else:
            for key, ids in zip(queried, found, strict=True):
                lines[key] += _advisories(ids)
                vulnerable += bool(ids)
    details = [lines[key] for key, _ in changed]
    details += [problem] if problem else []
    details.append(_PENDING_CHECKS)
    count = _count(len(changed), "dependencia", "dependencias")
    if vulnerable:
        title = (
            f"Agrega o actualiza {count} (new-dependency): "
            f"{_count(vulnerable, 'tiene', 'tienen')} vulnerabilidades conocidas. "
            "Elegí una versión sin ellas"
        )
        return Finding(NEW_DEPENDENCIES, Verdict.FAILED, title, _listed(details))
    title = f"Agrega o actualiza {count} (new-dependency): revisá que sean las correctas"
    return Finding(NEW_DEPENDENCIES, Verdict.RISK, title, _listed(details))


def _advisories(ids: tuple[str, ...]) -> str:
    if not ids:
        return ": sin vulnerabilidades conocidas en OSV"
    shown = ", ".join(ids[:_LISTED_IDS]) + (" y más" if len(ids) > _LISTED_IDS else "")
    known = _count(len(ids), "vulnerabilidad conocida", "vulnerabilidades conocidas")
    return f": {known} ({shown})"


def review(
    source: Path,
    base: str,
    tree: str,
    measured: Coverage | None = None,
    minimum: int = MIN_COVERAGE,
    generated: Codegen | None = None,
    lookup: Lookup | None = None,
) -> tuple[Finding, ...]:
    """Todos los controles sobre la propuesta `tree`, hecha sobre el árbol `base`."""
    return (
        test_diff(source, base, tree),
        dependencies(source, base, tree),
        new_dependencies(source, base, tree, lookup),
        coverage(source, base, tree, measured, minimum),
        codegen(source, tree, generated),
    )


def failed(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    return tuple(item for item in findings if item.verdict is Verdict.FAILED)


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _listed(items: list[str]) -> tuple[str, ...]:
    if len(items) <= _LISTED:
        return tuple(items)
    return (*items[:_LISTED], f"y {len(items) - _LISTED} más")


def describe(finding: Finding) -> str:
    """El control en markdown: su resultado y el detalle, para el informe o el check."""
    lines = [f"- `{finding.name}`: {finding.verdict}. {finding.title}."]
    lines += [f"  - {detail}" for detail in finding.details]
    return "\n".join(lines)


def evidence(findings: Iterable[Finding]) -> str:
    """Lo que fallaron los controles, para que el Coder lo corrija."""
    return "\n".join(describe(item) for item in findings)


CONCLUSIONS: Final[Mapping[Verdict, str]] = {
    Verdict.PASSED: "success",
    Verdict.RISK: "neutral",
    Verdict.FAILED: "failure",
    Verdict.NOT_APPLICABLE: "neutral",
}
"""Cómo queda cada resultado como check de GitHub."""
