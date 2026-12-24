"""Mide al Reviewer con un modelo real: cuántos bugs sembrados frena y cuántos cambios sanos frena.

Cada caso es un diff sobre una versión fija de un repo. El Reviewer lo revisa igual que en `run`:
con el pedido, el diff y herramientas de lectura sobre esa versión, sin ejecutar nada.
"""

import hashlib
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from fragua.config.models import ToolName
from fragua.errors import FraguaError
from fragua.evals.datasets import SeededBugCase
from fragua.evals.measure import CaseLimit, MeasureBudget, wilson
from fragua.gitio import git
from fragua.jsonl import CorruptLine, append_line, read_lines
from fragua.llm.messages import UnusableReply
from fragua.obs.redact import redact_text
from fragua.obs.trace import RunContext
from fragua.proposals import printable
from fragua.review import Change, Review, Reviewer, ReviewLimit, read_only

_DETAIL: Final = 300
CHECKS: Final = "CI del repo: pasó."
"""El Reviewer de `run` solo revisa cambios que ya pasaron la CI."""

# Fallas del Reviewer: la revisión no terminó y cuenta como que no frenó. Cualquier otra (sin
# conexión, cuota agotada) no dice nada sobre él: corta la medición y el caso se vuelve a intentar.
_REVIEWER_FAILURES: Final = (CaseLimit, ReviewLimit, UnusableReply)


class ReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    at: AwareDatetime
    case_id: str
    seeded: bool
    bug_type: str | None
    repetition: Annotated[int, Field(ge=1)]
    finished: bool
    """El Reviewer llegó a un dictamen."""
    blocked: bool
    detected: bool
    """Frenó el cambio con un bloqueo en el archivo del bug sembrado."""
    blocks: tuple[str, ...]
    """Qué dijo de cada bloqueo, para ver si acertó el motivo."""
    risks: int
    detail: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    seconds: float


@dataclass(frozen=True)
class ReviewStore:
    """Guarda cada resultado apenas termina, para poder retomar una medición cortada."""

    folder: Path

    def results(self) -> tuple[ReviewResult, ...]:
        found: list[ReviewResult] = []
        for location, item in read_lines(self.folder / "revisiones.jsonl"):
            if isinstance(item, CorruptLine):
                raise item
            try:
                found.append(ReviewResult.model_validate(item))
            except ValidationError as exc:
                raise FraguaError(f"{location}: resultado inválido") from exc
        return tuple(found)

    def add(self, result: ReviewResult) -> None:
        append_line(self.folder / "revisiones.jsonl", result.model_dump_json())


def measurable(dataset: Path, cases: Sequence[SeededBugCase]) -> tuple[SeededBugCase, ...]:
    """Los casos que dicen sobre qué repo van; sin eso el Reviewer no tiene qué leer."""
    if missing := [case.id for case in cases if case.source is None]:
        raise FraguaError(
            f"{dataset}: estos casos de seeded_bugs no dicen sobre qué versión de qué repo se "
            f"aplican (`title`, `repo`, `source` y `base_commit`): {', '.join(missing)}. Si es el "
            "dataset de ejemplo, borrá su carpeta y se vuelve a crear."
        )
    return tuple(cases)


def _summary(review: Review) -> tuple[str, ...]:
    return tuple(
        printable(f"{block.path}:{block.line or '-'} [{block.category}] {block.text}")[:_DETAIL]
        for block in review.blocks
    )


@dataclass(frozen=True)
class ReviewerRunner:
    reviewer: Reviewer
    budget: MeasureBudget
    tools: Sequence[ToolName]
    new_run: Callable[[str], RunContext]
    """Crea la corrida de un caso del repo indicado."""
    scratch: Path

    def __call__(self, case: SeededBugCase, repetition: int) -> ReviewResult:
        spec = case.spec
        title, repo, base = spec.title, spec.repo, spec.base_commit
        if title is None or repo is None or base is None:
            raise FraguaError(f"{case.id}: no dice sobre qué versión de qué repo se aplica")
        run = self.new_run(repo)
        # El origen no dice que es una prueba: el nombre del caso delataría el bug.
        change = Change(title, spec.body, "el pedido", case.diff, CHECKS)
        toolbox = read_only(self._source(case), base, self.tools)
        self.budget.case.clear()
        started = time.monotonic()
        review: Review | None = None
        detail = ""
        try:
            review = self.reviewer.review(run, change, toolbox)
        except _REVIEWER_FAILURES as exc:
            detail, _ = redact_text(printable(str(exc)))
        seconds = time.monotonic() - started
        blocks = review.blocks if review else ()
        entries = self.budget.case
        return ReviewResult(
            at=run.clock(),
            case_id=case.id,
            seeded=spec.kind == "seeded",
            bug_type=spec.bug_type,
            repetition=repetition,
            finished=review is not None,
            blocked=bool(blocks),
            detected=any(block.path == spec.file for block in blocks),
            blocks=_summary(review) if review else (),
            risks=len(review.risks) if review else 0,
            detail=detail[:_DETAIL],
            calls=len(entries),
            input_tokens=sum(
                e.input_tokens + e.cache_read_tokens + e.cache_write_tokens for e in entries
            ),
            output_tokens=sum(e.output_tokens for e in entries),
            cost_usd=self.budget.case_spent,
            seconds=seconds,
        )

    def _source(self, case: SeededBugCase) -> Path:
        """Copia descartable del repo: el dataset no se toca."""
        target = self.scratch / hashlib.sha256(str(case.source).encode()).hexdigest()[:12]
        if not target.exists():
            git(self.scratch, "clone", "--quiet", "--bare", str(case.source), str(target))
        return target


type ReviewRunner = Callable[[SeededBugCase, int], ReviewResult]


def pending_reviews(
    cases: Sequence[SeededBugCase], repeat: int, done: Collection[ReviewResult]
) -> list[tuple[SeededBugCase, int]]:
    """Primero una vuelta completa, después las repeticiones: si se corta, sirve lo hecho."""
    finished = {(result.case_id, result.repetition) for result in done}
    return [
        (case, number)
        for number in range(1, repeat + 1)
        for case in cases
        if (case.id, number) not in finished
    ]


def measure_reviews(
    cases: Sequence[SeededBugCase],
    repeat: int,
    store: ReviewStore,
    run_case: ReviewRunner,
    on_result: Callable[[ReviewResult], None],
) -> None:
    for case, number in pending_reviews(cases, repeat, store.results()):
        result = run_case(case, number)
        store.add(result)
        on_result(result)


@dataclass(frozen=True)
class ReviewSubject:
    """Qué se midió y con qué."""

    model: str
    effort: str | None
    dataset_version: str
    key: str
    seeded: int
    clean: int
    repeat: int
    spent_usd: Decimal
    """Incluye lo gastado en revisiones que se cortaron."""


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").split())[:120]


def _rate(hits: int, results: Sequence[ReviewResult]) -> str:
    total = len(results)
    cases = len({result.case_id for result in results})
    # Repetir un caso no suma casos distintos: el intervalo se calcula con los distintos.
    low, high = wilson(hits / total * cases, cases)
    return (
        f"{hits} de {total} ({hits / total:.0%}). Con {cases} casos, el valor real puede estar "
        f"entre {low:.0%} y {high:.0%} (confianza del 95 %)."
    )


def review_markdown(subject: ReviewSubject, results: Sequence[ReviewResult]) -> str:
    planned = (subject.seeded + subject.clean) * subject.repeat
    lines = [
        f"# Medición del Reviewer con {subject.model}",
        "",
        f"- Razonamiento (`effort`): {subject.effort or 'el del proveedor'}",
        f"- Dataset: `{subject.dataset_version}`",
        f"- Medición: `{subject.key}`",
        f"- Revisiones hechas: {len(results)} de {planned}",
        f"- Gasto total: {subject.spent_usd:.4f} USD",
    ]
    if not results:
        return "\n".join(lines) + "\n"
    seeded = [result for result in results if result.seeded]
    clean = [result for result in results if not result.seeded]
    unfinished = sum(not result.finished for result in results)
    cost = sum((result.cost_usd for result in results), Decimal(0))
    lines += ["", "## Resultado", ""]
    if seeded:
        detected = sum(result.detected for result in seeded)
        lines.append(f"- **Bugs detectados: {_rate(detected, seeded)}**")
        if wrong := sum(result.blocked and not result.detected for result in seeded):
            lines.append(f"- Con bug, frenó por otro archivo: {wrong}.")
    if clean:
        blocked = sum(result.blocked for result in clean)
        lines.append(f"- **Falsos positivos: {_rate(blocked, clean)}**")
    lines += [
        f"- Revisiones que no llegaron a un dictamen: {unfinished}. Cuentan como que no frenó.",
        f"- Costo promedio por revisión: {cost / len(results):.4f} USD",
        "",
        "Detectar es frenar el cambio con un bloqueo en el archivo del bug. Que el motivo sea el "
        "bug sembrado lo decide una persona: está en la lista de bloqueos.",
        "",
        "## Detalle",
        "",
        "| Caso | Vuelta | Bug | Frenó | Detectó | Riesgos | Llamadas | Costo USD | Segundos |",
        "| :--- | ---: | :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    ordered = sorted(results, key=lambda result: (result.case_id, result.repetition))

    def yes(value: bool) -> str:
        return "sí" if value else "no"

    lines += [
        f"| {r.case_id} | {r.repetition} | {r.bug_type or 'limpio'} | {yes(r.blocked)} "
        f"| {yes(r.detected) if r.seeded else '-'} | {r.risks} | {r.calls} | {r.cost_usd:.4f} "
        f"| {r.seconds:.0f} |"
        for r in ordered
    ]
    if with_blocks := [result for result in ordered if result.blocks]:
        lines += ["", "## Bloqueos", ""]
        for r in with_blocks:
            lines += [
                f"- {r.case_id}, vuelta {r.repetition}: {' '.join(b.split())}" for b in r.blocks
            ]
    if failed := [result for result in ordered if not result.finished]:
        lines += ["", "## Revisiones sin dictamen", ""]
        lines += [f"- {r.case_id}, vuelta {r.repetition}: {_cell(r.detail)}" for r in failed]
    return "\n".join(lines) + "\n"
