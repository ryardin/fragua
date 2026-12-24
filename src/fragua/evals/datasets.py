"""Formatos de los datasets de `fragua-evals` y sus loaders.

golden_set/<owner__repo>/<id>/{case.yaml, reference.diff, acceptance/}
intake_set/<id>/case.yaml
seeded_bugs/<stack>/<id>/{case.yaml, change.diff}
"""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, Field, model_validator

from fragua.config.models import RepoName, StrictModel
from fragua.config.yamlio import parse_yaml
from fragua.errors import FraguaError
from fragua.stacks import RUNTIME, StackName

GOLDEN_MIN: Final = 20
GOLDEN_MAX: Final = 30

NonEmpty = Annotated[str, Field(min_length=1)]
# Un repo público de GitHub; cualquier otra dirección se toma como una carpeta.
_GITHUB: Final = re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
Command = Annotated[tuple[NonEmpty, ...], Field(min_length=1)]


class DatasetError(FraguaError):
    pass


class GoldenSpec(StrictModel):
    schema_version: int
    repo: RepoName
    issue: int
    title: NonEmpty
    body: str
    source: NonEmpty
    """`https://github.com/dueño/repo`, o un clon local: ruta absoluta o relativa al dataset."""
    base_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    stack: StackName = RUNTIME
    verify: Command = ("bash", "scripts/verify.sh")
    acceptance: Command


class ScriptEntry(StrictModel):
    """Dato que el solicitante simulado conoce y las frases que lo hacen contestarlo."""

    matches: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    answer: NonEmpty


class ScopeItem(StrictModel):
    id: NonEmpty
    text: NonEmpty
    matches: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    """Un ítem del brief equivale a este si contiene alguna de estas frases."""


class IntakeSpec(StrictModel):
    schema_version: int
    request: NonEmpty
    script: Annotated[tuple[ScriptEntry, ...], Field(min_length=1)]
    reference_scope: Annotated[tuple[ScopeItem, ...], Field(min_length=1)]
    reference_backlog: tuple[NonEmpty, ...] = ()


class SeededBugSpec(StrictModel):
    """`clean` es un diff correcto: sirve para medir falsos positivos.

    Para medir al Reviewer con un modelo real, el caso dice también qué pedido resuelve el diff
    (`title`, `body`) y sobre qué versión de qué repo se aplica (`repo`, `source`, `base_commit`).
    """

    schema_version: int
    kind: Literal["seeded", "clean"]
    bug_type: str | None = None
    file: str | None = None
    title: NonEmpty | None = None
    body: str = ""
    repo: RepoName | None = None
    source: NonEmpty | None = None
    """`https://github.com/dueño/repo`, o un clon local: ruta absoluta o relativa al dataset."""
    base_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")] | None = None

    @model_validator(mode="after")
    def _location_matches_kind(self) -> Self:
        given = (self.bug_type is not None, self.file is not None)
        if given != (self.kind == "seeded",) * 2:
            raise ValueError("`bug_type` y `file` van en los casos `seeded`, y solo en esos")
        origin = (self.title, self.repo, self.source, self.base_commit)
        if any(part is not None for part in origin) and None in origin:
            raise ValueError("`title`, `repo`, `source` y `base_commit` van juntos")
        return self


@dataclass(frozen=True)
class GoldenCase:
    id: str
    spec: GoldenSpec
    source: Path | str
    """Carpeta del clon, o dirección del repo en GitHub."""
    reference_diff: str
    acceptance_dir: Path


@dataclass(frozen=True)
class IntakeCase:
    id: str
    spec: IntakeSpec


@dataclass(frozen=True)
class SeededBugCase:
    id: str
    stack: str
    spec: SeededBugSpec
    diff: str
    source: Path | str | None = None
    """Carpeta del clon, o dirección del repo en GitHub; `None` si el caso no dice cuál."""


@dataclass(frozen=True)
class Dataset:
    golden: tuple[GoldenCase, ...]
    intake: tuple[IntakeCase, ...]
    bugs: tuple[SeededBugCase, ...]

    def gaps(self) -> tuple[str, ...]:
        """Qué le falta al dataset para que su resultado sirva de evidencia."""
        gaps: list[str] = []
        if not self.golden:
            gaps.append("golden_set: no hay issues")
        for repo in sorted({case.spec.repo for case in self.golden}):
            count = sum(case.spec.repo == repo for case in self.golden)
            if not GOLDEN_MIN <= count <= GOLDEN_MAX:
                gaps.append(f"golden_set/{repo}: {count} issues (van {GOLDEN_MIN} a {GOLDEN_MAX})")
        if not self.intake:
            gaps.append("intake_set: no hay pedidos")
        for kind in ("seeded", "clean"):
            if not any(case.spec.kind == kind for case in self.bugs):
                gaps.append(f"seeded_bugs: no hay casos `{kind}`")
        return tuple(gaps)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode()
    except (OSError, UnicodeDecodeError) as exc:
        raise DatasetError(f"{path}: no se puede leer: {exc}") from exc


def _cases(root: Path, pattern: str) -> Iterator[Path]:
    for folder in sorted(path for path in root.glob(pattern) if path.is_dir()):
        if not (folder / "case.yaml").is_file():
            raise DatasetError(f"{folder}: falta case.yaml")
        yield folder


def _spec[M: BaseModel](folder: Path, model: type[M], kind: str) -> M:
    path = folder / "case.yaml"
    return parse_yaml(_read(path), model, kind=kind, file=str(path))


def _location(root: Path, source: str) -> Path | str:
    return source if _GITHUB.fullmatch(source) else (root / source).resolve()


def _golden(root: Path, folder: Path) -> GoldenCase:
    spec = _spec(folder, GoldenSpec, "golden_case")
    if folder.parent.name != spec.repo.replace("/", "__"):
        raise DatasetError(f"{folder}: la carpeta no corresponde al repo `{spec.repo}`")
    acceptance = folder / "acceptance"
    if not any(path.is_file() for path in acceptance.rglob("*")):
        raise DatasetError(f"{folder}: faltan los tests de aceptación")
    return GoldenCase(
        id=f"{spec.repo}/{folder.name}",
        spec=spec,
        source=_location(root, spec.source),
        reference_diff=_read(folder / "reference.diff"),
        acceptance_dir=acceptance,
    )


def _intake(folder: Path) -> IntakeCase:
    return IntakeCase(folder.name, _spec(folder, IntakeSpec, "intake_case"))


def _bug(root: Path, folder: Path) -> SeededBugCase:
    spec = _spec(folder, SeededBugSpec, "seeded_bug")
    return SeededBugCase(
        id=f"{folder.parent.name}/{folder.name}",
        stack=folder.parent.name,
        spec=spec,
        diff=_read(folder / "change.diff"),
        source=None if spec.source is None else _location(root, spec.source),
    )


def load_dataset(root: Path) -> Dataset:
    if not root.is_dir():
        raise DatasetError(f"{root}: no existe")

    def collect[C](pattern: str, build: Callable[[Path], C]) -> tuple[C, ...]:
        return tuple(build(folder) for folder in _cases(root, pattern))

    return Dataset(
        golden=collect("golden_set/*/*", lambda folder: _golden(root, folder)),
        intake=collect("intake_set/*", _intake),
        bugs=collect("seeded_bugs/*/*", lambda folder: _bug(root, folder)),
    )
