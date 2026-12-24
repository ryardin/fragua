"""Nivel de riesgo de un PR: una función fija sobre la evidencia, sin el modelo.

- Nivel 0: se podría integrar solo. Fragua todavía no lo asigna.
- Nivel 1: alcanza con los controles, la CI y el Reviewer.
- Nivel 2: necesita la aprobación de una persona.

Las reglas miran lo que se puede comprobar: controles, CI, archivos tocados. Fijan el mínimo y
pueden bloquear el PR. Las señales de los modelos (los riesgos que marca el Reviewer) solo pueden
subir el nivel, y cada una dice por qué. Un nivel declarado por un agente nunca baja el calculado.
Para la misma evidencia, siempre el mismo resultado.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import PurePosixPath
from typing import Annotated, Final

import yaml
from pydantic import Field, ValidationError

from fragua.app.checks import CiResult
from fragua.config.models import StrictModel
from fragua.controls import (
    CODEGEN,
    COVERAGE,
    DEPENDENCIES,
    NEW_DEPENDENCIES,
    TEST_DIFF,
    Finding,
    Verdict,
)
from fragua.review import Kind, Remark

RISK_LEVEL: Final = "fragua/risk-level"
SENSITIVE: Final = ".fragua/sensitive.yaml"
_LISTED: Final = 10


class Level(IntEnum):
    AUTOMATIC = 0
    REVIEWED = 1
    HUMAN = 2


# Archivos que cambian cómo se prueba, se construye o se despliega el repo, o cómo lo trata Fragua.
# Se reconocen por el nombre, igual en cualquier lenguaje.
_CONTRACT: Final = re.compile(
    r"(^|/)(\.github|\.gitlab|\.circleci|\.buildkite)/|^\.fragua/|(^|/)CODEOWNERS$"
    r"|(^|/)(\.gitlab-ci\.ya?ml|Jenkinsfile|azure-pipelines\.ya?ml|\.travis\.ya?ml)$"
)
_INFRASTRUCTURE: Final = re.compile(
    r"(^|/)(Dockerfile|Containerfile)(\.[^/]+)?$|(^|/)(docker-)?compose[^/]*\.ya?ml$|\.tf(vars)?$"
    r"|(^|/)(infra|infrastructure|terraform|k8s|kubernetes|helm|deploy|deployment)/"
)


class SensitiveFile(StrictModel):
    """`.fragua/sensitive.yaml`: las rutas que una persona tiene que mirar siempre."""

    schema_version: int
    paths: Annotated[tuple[Annotated[str, Field(min_length=1)], ...], Field(min_length=1)]
    """Patrones como `pagos/**` o `src/auth/*.py`."""


@dataclass(frozen=True)
class Sensitive:
    """Lo que declaró el repo. Si el archivo no se pudo leer, `error` dice por qué."""

    paths: tuple[str, ...] = ()
    error: str | None = None


def sensitive(text: str | None) -> Sensitive:
    """Lee `.fragua/sensitive.yaml`; `None` si el repo no lo tiene."""
    if text is None:
        return Sensitive()
    try:
        return Sensitive(SensitiveFile.model_validate(yaml.safe_load(text)).paths)
    except (yaml.YAMLError, ValidationError) as exc:
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return Sensitive(error=f"{SENSITIVE} no se pudo leer: {first}")


@dataclass(frozen=True)
class Evidence:
    """Todo lo que se sabe del PR. Inmutable: reevaluar da lo mismo."""

    files: tuple[str, ...]
    """Los archivos que toca el cambio."""
    controls: tuple[Finding, ...]
    ci: CiResult
    review: tuple[Remark, ...] | None
    """Los hallazgos del Reviewer; `None` si no hubo revisión."""
    sensitive: Sensitive = Sensitive()
    ready: bool = False
    """Si el repo cumplió los requisitos para operar con menos supervisión. Todavía ninguno."""
    declared: Level | None = None
    """El nivel que declaró un agente, si declaró uno. Solo cuenta si es mayor."""


@dataclass(frozen=True)
class Reason:
    rule: str
    text: str


@dataclass(frozen=True)
class Classification:
    level: Level
    blocked: bool
    """Algo obligatorio falló: no se integra, digan lo que digan las señales."""
    gates: tuple[Reason, ...]
    """Las reglas fijas que dispararon."""
    signals: tuple[Reason, ...]
    """Las señales de los modelos que subieron el nivel."""

    @property
    def title(self) -> str:
        if self.blocked:
            return f"Nivel {self.level.value}: bloqueado"
        if self.level is Level.HUMAN:
            return "Nivel 2: necesita la aprobación de una persona"
        return f"Nivel {self.level.value}"


def _listed(paths: Sequence[str]) -> str:
    shown = ", ".join(f"`{path}`" for path in paths[:_LISTED])
    return shown + (f" y {len(paths) - _LISTED} más" if len(paths) > _LISTED else "")


def _matches(path: str, pattern: str) -> bool:
    return PurePosixPath(path).full_match(pattern)


def _blocks(evidence: Evidence) -> list[Reason]:
    found: list[Reason] = []
    if failing := [item.name for item in evidence.controls if item.verdict is Verdict.FAILED]:
        found.append(Reason("control-failed", f"Falló {_listed(failing)}."))
    if evidence.ci is CiResult.FAILED:
        found.append(Reason("ci-failed", "Falló la CI del repo."))
    if evidence.ci is CiResult.TIMEOUT:
        found.append(Reason("ci-unfinished", "La CI del repo no terminó."))
    if evidence.review and (blocks := [r for r in evidence.review if r.kind is Kind.BLOCK]):
        count = len(blocks)
        found.append(Reason("review-blocked", f"El Reviewer bloquea el PR ({count} sin corregir)."))
    return found


def _control(evidence: Evidence, name: str) -> Verdict | None:
    return next((item.verdict for item in evidence.controls if item.name == name), None)


def _gates(evidence: Evidence) -> list[Reason]:
    found: list[Reason] = []
    if not evidence.ready:
        found.append(
            Reason(
                "not-ready",
                "El repo todavía no cumple los requisitos para operar con menos supervisión.",
            )
        )
    if contract := [path for path in evidence.files if _CONTRACT.search(path)]:
        found.append(
            Reason("contract", f"Cambia la CI o cómo se trabaja en el repo: {_listed(contract)}.")
        )
    if infra := [path for path in evidence.files if _INFRASTRUCTURE.search(path)]:
        found.append(Reason("infrastructure", f"Cambia la infraestructura: {_listed(infra)}."))
    if evidence.sensitive.error:
        found.append(Reason("sensitive-unreadable", evidence.sensitive.error))
    patterns = evidence.sensitive.paths
    if touched := [p for p in evidence.files if any(_matches(p, x) for x in patterns)]:
        found.append(
            Reason("sensitive", f"Toca zonas declaradas como sensibles: {_listed(touched)}.")
        )
    if _control(evidence, TEST_DIFF) is Verdict.RISK:
        found.append(Reason("assertions", "Cambia o borra comprobaciones de tests existentes."))
    if _control(evidence, NEW_DEPENDENCIES) in (Verdict.RISK, Verdict.FAILED):
        found.append(Reason("new-dependencies", "Agrega o actualiza dependencias."))
    if _control(evidence, DEPENDENCIES) is Verdict.RISK:
        found.append(Reason("dependencies", "Las dependencias necesitan una mirada."))
    if _control(evidence, CODEGEN) not in (None, Verdict.NOT_APPLICABLE):
        found.append(Reason("codegen", "Toca código generado o su fuente."))
    match _control(evidence, COVERAGE):
        case Verdict.PASSED:
            pass
        case Verdict.FAILED:
            found.append(Reason("coverage", "La cobertura del cambio está bajo el mínimo."))
        case _:
            found.append(Reason("coverage-unmeasured", "No se midió la cobertura del cambio."))
    if evidence.ci is CiResult.NONE:
        found.append(Reason("no-ci", "El repo no tiene CI para los PRs."))
    if evidence.review is None:
        found.append(Reason("not-reviewed", "No hubo revisión del Reviewer."))
    return found


def _signals(evidence: Evidence) -> list[Reason]:
    return [
        Reason("review-risk", f"El Reviewer marcó un riesgo en `{r.path}`: {r.text}")
        for r in evidence.review or ()
        if r.kind is Kind.RISK
    ]


def classify(evidence: Evidence) -> Classification:
    blocks, gates, signals = _blocks(evidence), _gates(evidence), _signals(evidence)
    level = Level.HUMAN if blocks or gates else Level.REVIEWED
    if signals:
        level = Level.HUMAN
    if evidence.declared is not None:
        level = max(level, evidence.declared)
    return Classification(level, bool(blocks), (*blocks, *gates), tuple(signals))


def as_finding(result: Classification) -> Finding:
    """Para publicarlo como un check más del PR."""
    details = [f"Regla: {reason.text}" for reason in result.gates]
    details += [f"Señal: {reason.text}" for reason in result.signals]
    verdict = Verdict.FAILED if result.blocked else Verdict.RISK
    if result.level < Level.HUMAN and not result.blocked:
        verdict = Verdict.PASSED
    return Finding(RISK_LEVEL, verdict, result.title, tuple(details))
