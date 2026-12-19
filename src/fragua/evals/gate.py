"""Gate de publicación: un candidato no puede empeorar más que el margen de cada KPI."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from fragua.config.models import EvalMargins
from fragua.errors import FraguaError
from fragua.evals.report import HIGHER_IS_BETTER, EvalReport, Kpi

_EPSILON = 1e-9


class GateRecord(BaseModel):
    """Constancia de que el gate pasó para un SHA exacto."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    at: AwareDatetime
    candidate_sha: str
    baseline_sha: str | None


@dataclass(frozen=True)
class Problem:
    subject: str
    message: str

    def __str__(self) -> str:
        return f"{self.subject}: {self.message}"


def compare(
    baseline: EvalReport | None, candidate: EvalReport, margins: EvalMargins
) -> tuple[Problem, ...]:
    """Sin línea base (primer tag) solo se exige un candidato completo."""
    problems = [Problem("dataset", gap) for gap in candidate.dataset_gaps]
    problems += [
        Problem(kpi, "el candidato no lo midió") for kpi in Kpi if kpi not in candidate.kpis
    ]
    if baseline is None:
        return tuple(problems)
    for name, old, new in (
        ("dataset", baseline.dataset_version, candidate.dataset_version),
        ("agentes", baseline.agents, candidate.agents),
    ):
        if old != new:
            problems.append(Problem(name, f"no comparables: `{old}` y `{new}`"))
    allowed: dict[str, float] = margins.model_dump()
    for kpi, before in baseline.kpis.items():
        after = candidate.kpis.get(kpi)
        if after is None:
            continue
        drop = before.median - after.median
        worsening = drop if kpi in HIGHER_IS_BETTER else -drop
        if worsening > allowed[kpi] + _EPSILON:
            message = f"pasó de {before.median:.3f} a {after.median:.3f} (margen {allowed[kpi]})"
            problems.append(Problem(kpi, message))
    return tuple(problems)


def _record_path(folder: Path, sha: str) -> Path:
    return folder / f"{sha}.gate.json"


def save_gate(
    folder: Path, candidate: str, baseline: str | None, clock: Callable[[], datetime]
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = _record_path(folder, candidate)
    record = GateRecord(at=clock(), candidate_sha=candidate, baseline_sha=baseline)
    path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return path


def revoke_gate(folder: Path, sha: str) -> None:
    """Un gate que ahora falla anula la constancia de uno anterior."""
    _record_path(folder, sha).unlink(missing_ok=True)


def require_gate(folder: Path, sha: str) -> GateRecord:
    """Falla si ese SHA exacto no tiene un gate exitoso."""
    path = _record_path(folder, sha)
    try:
        record = GateRecord.model_validate_json(path.read_bytes())
    except FileNotFoundError as exc:
        raise FraguaError(f"{sha} no tiene un gate de evals exitoso: no se publica el tag") from exc
    except ValidationError as exc:
        raise FraguaError(f"{path}: constancia inválida") from exc
    if record.candidate_sha != sha:
        raise FraguaError(f"{path}: la constancia no corresponde a {sha}")
    return record
