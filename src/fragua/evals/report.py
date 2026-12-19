"""Corrida repetida, KPIs y reporte."""

import statistics
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from fragua.errors import FraguaError
from fragua.evals.agents import EvalAgents
from fragua.evals.bugs import BugResult, run_bug_case
from fragua.evals.datasets import Dataset
from fragua.evals.golden import CommandRunner, GoldenResult, run_golden_case
from fragua.evals.intake import IntakeResult, run_intake_case


class Kpi(StrEnum):
    GOLDEN_RESOLUTION = "golden_resolution_rate"
    INTAKE_ROUNDS = "intake_rounds"
    INTAKE_SCOPE = "intake_scope_equivalence"
    INTAKE_UNSUPPORTED = "intake_unsupported_claims"
    REVIEWER_DETECTION = "reviewer_detection_rate"
    REVIEWER_FALSE_POSITIVE = "reviewer_false_positive_rate"


HIGHER_IS_BETTER: Final = frozenset(
    {Kpi.GOLDEN_RESOLUTION, Kpi.INTAKE_SCOPE, Kpi.REVIEWER_DETECTION}
)


class KpiStats(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    median: float
    minimum: float
    maximum: float
    stdev: float


class EvalRun(BaseModel):
    """Resultado de cada caso en una repetición."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    golden: tuple[GoldenResult, ...]
    intake: tuple[IntakeResult, ...]
    bugs: tuple[BugResult, ...]


class EvalReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    at: AwareDatetime
    config_ref: str
    config_sha: str
    dataset_version: str
    agents: str
    repeat: int
    dataset_gaps: tuple[str, ...]
    """Vacío si el dataset cumple los mínimos. Con huecos, el reporte no habilita el gate."""
    kpis: dict[Kpi, KpiStats]
    runs: tuple[EvalRun, ...]


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def compute_kpis(
    golden: Sequence[GoldenResult], intake: Sequence[IntakeResult], bugs: Sequence[BugResult]
) -> dict[Kpi, float]:
    """KPIs de una repetición. Lo que no se midió se omite: un cero parecería un resultado."""
    kpis: dict[Kpi, float] = {}
    if golden:
        kpis[Kpi.GOLDEN_RESOLUTION] = _mean([result.resolved for result in golden])
    if intake:
        kpis[Kpi.INTAKE_ROUNDS] = _mean([result.rounds for result in intake])
        kpis[Kpi.INTAKE_SCOPE] = _mean([result.scope_equivalence for result in intake])
        kpis[Kpi.INTAKE_UNSUPPORTED] = _mean([len(r.unsupported_claims) for r in intake])
    if seeded := [result.detected for result in bugs if result.seeded]:
        kpis[Kpi.REVIEWER_DETECTION] = _mean(seeded)
    if clean := [result.blocked for result in bugs if not result.seeded]:
        kpis[Kpi.REVIEWER_FALSE_POSITIVE] = _mean(clean)
    return kpis


def aggregate(runs: Sequence[Mapping[Kpi, float]]) -> dict[Kpi, KpiStats]:
    result: dict[Kpi, KpiStats] = {}
    for kpi in Kpi:
        if values := [run[kpi] for run in runs if kpi in run]:
            result[kpi] = KpiStats(
                median=statistics.median(values),
                minimum=min(values),
                maximum=max(values),
                stdev=statistics.pstdev(values),
            )
    return result


def run_evals(
    dataset: Dataset,
    agents: EvalAgents,
    runner: CommandRunner,
    *,
    agents_name: str,
    dataset_version: str,
    config_ref: str,
    config_sha: str,
    repeat: int,
    clock: Callable[[], datetime],
) -> EvalReport:
    if repeat < 1:
        raise FraguaError("`repeat` tiene que ser al menos 1")
    kpis: list[dict[Kpi, float]] = []
    runs: list[EvalRun] = []
    for _ in range(repeat):
        golden = tuple(run_golden_case(c, agents.solver, runner) for c in dataset.golden)
        intake = tuple(run_intake_case(c, agents.interviewer) for c in dataset.intake)
        bugs = tuple(run_bug_case(c, agents.reviewer) for c in dataset.bugs)
        kpis.append(compute_kpis(golden, intake, bugs))
        runs.append(EvalRun(golden=golden, intake=intake, bugs=bugs))
    return EvalReport(
        at=clock(),
        config_ref=config_ref,
        config_sha=config_sha,
        dataset_version=dataset_version,
        agents=agents_name,
        repeat=repeat,
        dataset_gaps=dataset.gaps(),
        kpis=aggregate(kpis),
        runs=tuple(runs),
    )


def to_markdown(report: EvalReport) -> str:
    lines = [
        f"# Eval de `{report.config_ref}`",
        "",
        f"- Config: `{report.config_sha}`",
        f"- Dataset: `{report.dataset_version}`",
        f"- Agentes: `{report.agents}`",
        f"- Repeticiones: {report.repeat}",
        f"- Fecha: {report.at.isoformat()}",
        "",
        "| KPI | Mediana | Mínimo | Máximo | Desvío |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    lines += [
        f"| {kpi} | {s.median:.3f} | {s.minimum:.3f} | {s.maximum:.3f} | {s.stdev:.3f} |"
        for kpi, s in report.kpis.items()
    ]
    if report.dataset_gaps:
        lines += ["", "## Dataset incompleto: este reporte no habilita el gate", ""]
        lines += [f"- {gap}" for gap in report.dataset_gaps]
    return "\n".join(lines) + "\n"


def save_report(report: EvalReport, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{report.config_sha}.json"
    path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(report), encoding="utf-8")
    return path


def load_report(folder: Path, sha: str) -> EvalReport:
    path = folder / f"{sha}.json"
    try:
        report = EvalReport.model_validate_json(path.read_bytes())
    except FileNotFoundError as exc:
        raise FraguaError(f"no hay reporte de eval para {sha} en {folder}") from exc
    except ValidationError as exc:
        raise FraguaError(f"{path}: reporte inválido") from exc
    if report.config_sha != sha:
        raise FraguaError(f"{path}: el reporte no corresponde a {sha}")
    return report
