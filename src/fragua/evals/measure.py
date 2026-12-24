"""Mide al Coder con un modelo real: cuántos issues del golden set resuelve, y a qué costo.

Todo corre en el sandbox, también los tests de aceptación: el código lo escribió una IA.
"""

import hashlib
import math
import shlex
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from fragua import stacks
from fragua.budget.entries import BudgetEntry
from fragua.budget.guard import BudgetGuard
from fragua.coder.agent import Coder, NewTests, Outcome, Status, StepLimit, Task
from fragua.coder.propose import Project, propose
from fragua.config.loader import FraguaConfig
from fragua.config.models import RepoEntry
from fragua.errors import FraguaError
from fragua.evals.datasets import GoldenCase
from fragua.gitio import git
from fragua.jsonl import CorruptLine, append_line, read_lines
from fragua.llm.messages import UnusableReply
from fragua.obs.redact import redact_text
from fragua.obs.trace import RunContext
from fragua.proposals import printable
from fragua.workspace import open_workspace

_DETAIL: Final = 1000


class SpendLimit(FraguaError):
    """Se llegó al tope de toda la medición."""


class CaseLimit(FraguaError):
    """Se llegó al tope de un issue, el mismo que tendría en un uso normal."""


# Fallas del agente: cuentan como no resuelto. Cualquier otra (sin conexión, cuota agotada, Docker
# detenido) no dice nada sobre él: corta la medición y ese issue se vuelve a intentar.
_AGENT_FAILURES: Final = (CaseLimit, StepLimit, UnusableReply)


class CaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    at: AwareDatetime
    case_id: str
    title: str
    repetition: Annotated[int, Field(ge=1)]
    status: Status
    resolved: bool
    """Fragua dio la propuesta por buena y además pasa los tests de aceptación."""
    detail: str
    verifications: int
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    seconds: float
    new_tests: NewTests | None = None
    """Si los tests que agregó fallan sin el resto del cambio; `None` si no se aceptó."""

    @property
    def misleading(self) -> bool:
        """Se habría presentado como lista para revisar, pero no resuelve el issue."""
        return self.status is Status.SOLVED and not self.resolved


@dataclass
class MeasureBudget:
    """Suma a los límites de la configuración un tope propio de la medición y otro por issue."""

    guard: BudgetGuard
    limit: Decimal
    case_limit: Decimal
    spent: Decimal = Decimal(0)
    case: list[BudgetEntry] = field(default_factory=list[BudgetEntry])

    @property
    def case_spent(self) -> Decimal:
        return sum((entry.cost_usd for entry in self.case), Decimal(0))

    def authorize_model_call(
        self, run: RunContext, model: str, input_tokens: int, max_output_tokens: int
    ) -> None:
        cost = self.guard.worst_cost(model, input_tokens, max_output_tokens)
        if self.spent + cost > self.limit:
            raise SpendLimit(
                f"la próxima llamada podría superar el tope de {self.limit} USD de la medición "
                f"(van {self.spent:.4f})"
            )
        if self.case_spent + cost > self.case_limit:
            raise CaseLimit(f"llegó al límite de {self.case_limit} USD por issue")
        self.guard.authorize_model_call(run, model, input_tokens, max_output_tokens)

    def record_model_call(
        self,
        run: RunContext,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        entry = self.guard.record_model_call(
            run,
            model,
            input_tokens,
            output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )
        self.case.append(entry)
        self.spent += entry.cost_usd


def with_measured_repos(config: FraguaConfig, repos: Iterable[tuple[str, str]]) -> FraguaConfig:
    """El gasto se imputa a un repo: agrega en memoria los que no están conectados.

    `repos` son pares de repo y perfil.
    """
    known = {repo.name.lower() for repo in config.repos.repos}
    missing = {
        name.lower(): RepoEntry(name=name, stack=stack)
        for name, stack in repos
        if name.lower() not in known
    }
    repos = config.repos.model_copy(update={"repos": (*config.repos.repos, *missing.values())})
    return replace(config, repos=repos)


def _code(folder: Traversable) -> bytes:
    files = sorted(folder.iterdir(), key=lambda item: item.name)
    return b"".join(
        item.name.encode() + b"\0" + item.read_bytes().replace(b"\r\n", b"\n")
        for item in files
        if item.name.endswith(".py")
    )


Role = Literal["coder", "reviewer"]


def fingerprint(config: FraguaConfig, dataset_version: str, role: Role = "coder") -> str:
    """Identifica lo que se mide. Si algo de esto cambia, es otra medición y no se mezclan."""
    route = config.routing.roles[role]
    provider = config.routing.models[route.model].provider
    endpoint = config.routing.providers.get(provider)
    policy = config.policies.coder if role == "coder" else config.policies.reviewer
    digest = hashlib.sha256()
    for part in (
        dataset_version,
        provider,
        endpoint.model_dump_json() if endpoint else "",
        route.model_dump_json(),
        policy.model_dump_json(),
        str(config.policies.budget.issue.limit_usd),
    ):
        digest.update(part.encode() + b"\0")
    for name in ("coder", "llm"):
        digest.update(_code(resources.files("fragua").joinpath(name)))
    if role == "reviewer":
        # Lo que cambia al Reviewer: su rol, su prompt y su forma de dictaminar.
        digest.update(role.encode() + b"\0")
        digest.update(resources.files("fragua").joinpath("review.py").read_bytes())
    return digest.hexdigest()[:12]


@dataclass(frozen=True)
class Store:
    """Guarda cada resultado apenas termina, para poder retomar una medición cortada."""

    folder: Path

    def results(self) -> tuple[CaseResult, ...]:
        found: list[CaseResult] = []
        for location, item in read_lines(self.folder / "resultados.jsonl"):
            if isinstance(item, CorruptLine):
                raise item
            try:
                found.append(CaseResult.model_validate(item))
            except ValidationError as exc:
                raise FraguaError(f"{location}: resultado inválido") from exc
        return tuple(found)

    def add(self, result: CaseResult, diff: str) -> None:
        if diff:
            name = f"{result.case_id.replace('/', '__')}-{result.repetition}.diff"
            path = self.folder / "cambios" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(diff, encoding="utf-8", newline="")
        append_line(self.folder / "resultados.jsonl", result.model_dump_json())


def _shell(command: Sequence[str]) -> str:
    return shlex.join(
        stacks.SANDBOX_INTERPRETER if part == stacks.PLACEHOLDER else part for part in command
    )


def with_files(source: Path, tree: str, folder: Path) -> str:
    """Árbol de git que agrega (o pisa) los archivos de una carpeta."""
    with tempfile.TemporaryDirectory(prefix="fragua-") as temporary:
        env = {"GIT_INDEX_FILE": str(Path(temporary) / "index")}
        location = ("--git-dir", str(source), "--work-tree", str(folder))
        git(folder, *location, "read-tree", tree, env=env)
        options = ("-c", "core.autocrlf=false", "add", "--force", "--ignore-removal", "--", ".")
        git(folder, *location, *options, env=env)
        return git(folder, *location, "write-tree", env=env).strip()


class CaseRunner(Protocol):
    def __call__(self, case: GoldenCase, repetition: int) -> tuple[CaseResult, str]:
        """Devuelve el resultado y el cambio propuesto."""
        ...


@dataclass(frozen=True)
class CoderRunner:
    coder: Coder
    budget: MeasureBudget
    config: FraguaConfig
    new_run: Callable[[str], RunContext]
    """Crea la corrida de un issue del repo indicado."""
    scratch: Path
    notify: Callable[[str], None]
    test_timeout: float = 900

    def __call__(self, case: GoldenCase, repetition: int) -> tuple[CaseResult, str]:
        spec = case.spec
        run = self.new_run(spec.repo)
        project = Project(
            spec.stack,
            self._source(case),
            spec.base_commit,
            spec.repo.split("/")[1],
            self.test_timeout,
        )
        self.budget.case.clear()
        started = time.monotonic()
        outcome = propose(
            run,
            self.coder,
            project,
            Task(spec.title, spec.body, f"issue #{spec.issue}", _shell(spec.verify)),
            self.config.routing.roles["coder"].tools,
            self.notify,
        )
        seconds = time.monotonic() - started
        if outcome.error and not isinstance(outcome.error, _AGENT_FAILURES):
            raise outcome.error
        resolved, detail = False, outcome.detail
        if outcome.status is Status.SOLVED:
            self.notify("Comprobando si resuelve el issue…")
            resolved, output = self._accept(run, case, project, outcome)
            if not resolved:
                detail = f"no pasa los tests de aceptación: {output.strip()[-_DETAIL:]}"
        detail, _ = redact_text(printable(detail))
        entries = self.budget.case
        result = CaseResult(
            at=run.clock(),
            case_id=case.id,
            title=spec.title,
            repetition=repetition,
            status=outcome.status,
            resolved=resolved,
            detail=detail[:_DETAIL],
            verifications=len(outcome.attempts),
            calls=len(entries),
            input_tokens=sum(
                e.input_tokens + e.cache_read_tokens + e.cache_write_tokens for e in entries
            ),
            output_tokens=sum(e.output_tokens for e in entries),
            cost_usd=self.budget.case_spent,
            seconds=seconds,
            new_tests=outcome.new_tests,
        )
        return result, outcome.diff

    def _source(self, case: GoldenCase) -> Path:
        """Copia descartable: las propuestas escriben objetos de git y el dataset no se toca."""
        target = self.scratch / hashlib.sha256(str(case.source).encode()).hexdigest()[:12]
        if not target.exists():
            git(self.scratch, "clone", "--quiet", "--bare", str(case.source), str(target))
        return target

    def _accept(
        self, run: RunContext, case: GoldenCase, project: Project, outcome: Outcome
    ) -> tuple[bool, str]:
        tree = with_files(project.source, outcome.attempts[-1].tree, case.acceptance_dir)
        command = _shell(case.spec.acceptance)

        def on_blocked(destination: str) -> None:
            run.emit("egress_blocked", {"destination": destination})

        with open_workspace(
            project.stack, project.source, tree, command, on_blocked, folder=project.folder
        ) as sandbox:
            result = sandbox.run(command, project.test_timeout)
        return result.exit_code == 0, result.output


def pending(
    cases: Sequence[GoldenCase], repeat: int, done: Collection[CaseResult]
) -> list[tuple[GoldenCase, int]]:
    """Primero una vuelta completa, después las repeticiones: si se corta, sirve lo hecho."""
    finished = {(result.case_id, result.repetition) for result in done}
    return [
        (case, number)
        for number in range(1, repeat + 1)
        for case in cases
        if (case.id, number) not in finished
    ]


def measure(
    cases: Sequence[GoldenCase],
    repeat: int,
    store: Store,
    run_case: CaseRunner,
    on_result: Callable[[CaseResult], None],
) -> None:
    for case, number in pending(cases, repeat, store.results()):
        result, diff = run_case(case, number)
        store.add(result, diff)
        on_result(result)


def wilson(successes: float, total: int) -> tuple[float, float]:
    """Intervalo de confianza del 95 % para una proporción. Con pocos casos es muy ancho."""
    z = 1.96
    rate = successes / total
    center = rate + z * z / (2 * total)
    margin = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return max(0.0, (center - margin) / scale), min(1.0, (center + margin) / scale)


@dataclass(frozen=True)
class Subject:
    """Qué se midió y con qué."""

    model: str
    effort: str | None
    dataset_version: str
    key: str
    cases: int
    repeat: int
    spent_usd: Decimal
    """Incluye lo gastado en intentos que se cortaron."""


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").split())[:120]


def to_markdown(subject: Subject, results: Sequence[CaseResult]) -> str:
    planned = subject.cases * subject.repeat
    lines = [
        f"# Medición del Coder con {subject.model}",
        "",
        f"- Razonamiento (`effort`): {subject.effort or 'el del proveedor'}",
        f"- Dataset: `{subject.dataset_version}`",
        f"- Medición: `{subject.key}`",
        f"- Intentos hechos: {len(results)} de {planned}",
        f"- Gasto total: {subject.spent_usd:.4f} USD",
    ]
    if not results:
        return "\n".join(lines) + "\n"
    resolved = sum(result.resolved for result in results)
    rate = resolved / len(results)
    issues = len({result.case_id for result in results})
    # Repetir un issue no suma issues distintos: el intervalo se calcula con los distintos.
    low, high = wilson(rate * issues, issues)
    presented = sum(result.status is Status.SOLVED for result in results)
    misleading = sum(result.misleading for result in results)
    cost = sum((result.cost_usd for result in results), Decimal(0))
    lines += [
        "",
        "## Resultado",
        "",
        f"- **Resueltos: {resolved} de {len(results)} ({rate:.0%}).** Con {issues} issues, el "
        f"valor real puede estar entre {low:.0%} y {high:.0%} (confianza del 95 %).",
        f"- Propuestas presentadas como listas: {presented}. De ellas, {misleading} no resolvían "
        "el issue.",
        f"- Costo promedio por intento: {cost / len(results):.4f} USD",
    ]
    if resolved:
        lines.append(f"- Costo por issue resuelto: {cost / resolved:.4f} USD")
    checked = [result.new_tests for result in results if result.new_tests]
    if checked:
        catch, miss, none = (
            checked.count(kind) for kind in (NewTests.CATCH, NewTests.MISS, NewTests.NONE)
        )
        lines.append(
            f"- Tests nuevos de las propuestas presentadas: en {catch} fallan sin el resto del "
            f"cambio, en {miss} pasan igual y en {none} no hay tests nuevos."
        )
    lines += [
        "",
        "## Detalle",
        "",
        "| Issue | Vuelta | Resuelto | Resultado | Llamadas | Costo USD | Segundos | Título |",
        "| :--- | ---: | :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    ordered = sorted(results, key=lambda result: (result.case_id, result.repetition))
    lines += [
        f"| {r.case_id} | {r.repetition} | {'sí' if r.resolved else 'no'} | {r.status} "
        f"| {r.calls} | {r.cost_usd:.4f} | {r.seconds:.0f} | {_cell(r.title)} |"
        for r in ordered
    ]
    if failed := [result for result in ordered if not result.resolved]:
        lines += ["", "## Por qué no se resolvieron", ""]
        lines += [f"- {r.case_id}, vuelta {r.repetition}: {_cell(r.detail)}" for r in failed]
    return "\n".join(lines) + "\n"
