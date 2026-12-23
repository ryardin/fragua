"""Recorrido completo de una propuesta: prepara los sandboxes, corre el Coder y verifica."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from pathlib import Path

from fragua import stacks
from fragua.codegen import Codegen, Failed, Regenerated, Stale, generate
from fragua.coder.agent import CANCELLED, Attempt, Coder, NewTests, Outcome, Status, Task
from fragua.coder.draft import Draft, DraftError
from fragua.coder.tools import Toolbox, Workbench
from fragua.coder.verify import Verification, judge
from fragua.config.models import ToolName
from fragua.connect import BareRepoFiles
from fragua.coverage import Coverage, Measured, changed_lines, measure, unsupported
from fragua.errors import Cancelled, FraguaError
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult, Limits, Sandbox, cannot_launch
from fragua.workspace import open_workspace


@dataclass(frozen=True)
class Project:
    stack: str
    source: Path
    """Copia del repo que guarda Fragua."""
    commit: str
    folder: str
    test_timeout: float = 900


def propose(
    run: RunContext,
    coder: Coder,
    project: Project,
    task: Task,
    tools: tuple[ToolName, ...],
    notify: Callable[[str], None],
    start: str | None = None,
) -> Outcome:
    """`start`: propuesta anterior (un árbol de la copia) que el Coder corrige."""
    if not tools:
        raise FraguaError("el rol `coder` no tiene herramientas (`tools`) en routing_rules.yaml")

    workspace = _workspaces(run, project, task.test_command, notify)
    notify("Preparando el entorno y corriendo los tests actuales…")
    with workspace(project.commit, 4) as sandbox:
        baseline = _baseline(run, project, task.test_command, sandbox)
        draft = Draft(project.source, project.commit, start)
        if not stacks.has_tests(draft.paths()):
            run.emit("repo_without_tests", {"command": task.test_command})
        toolbox = Toolbox(Workbench(draft, sandbox), tools)

        def verify(tree: str) -> Verification:
            # En un sandbox nuevo: nada que el agente haya dejado en el suyo puede influir.
            notify("Verificando la propuesta en un entorno limpio…")
            with workspace(tree, 1) as clean:
                return judge(baseline, clean.run(task.test_command, project.test_timeout))

        notify("El Coder está trabajando…")
        outcome = coder.solve(run, task, toolbox, baseline, verify)

    if outcome.status is not Status.SOLVED:
        return outcome
    try:
        outcome = _regenerate(run, project, task.test_command, outcome, baseline, workspace, notify)
    except KeyboardInterrupt:
        return replace(outcome, status=Status.INTERRUPTED, error=Cancelled(CANCELLED))
    written, _ = draft.changes(draft.base)
    changed = tuple(path for path in written if stacks.is_test(path))
    if not changed:
        result = NewTests.NONE
    else:
        notify("Comprobando que los tests nuevos fallen sin el resto del cambio…")
        try:
            with workspace(draft.overlay(changed), 1) as original:
                output = original.run(task.test_command, project.test_timeout)
        except KeyboardInterrupt:
            # La propuesta ya pasó la verificación: no se pierde por cortar esta comprobación.
            return replace(outcome, status=Status.INTERRUPTED, error=Cancelled(CANCELLED))
        result = _without_fix(baseline, output)
    run.emit("new_tests_checked", {"result": result.value, "files": len(changed)})
    outcome = replace(outcome, new_tests=result)
    tree = outcome.attempts[-1].tree if outcome.attempts else outcome.tree
    try:
        measured = _coverage(run, project, task.test_command, tree, workspace, notify)
    except KeyboardInterrupt:
        return replace(outcome, status=Status.INTERRUPTED, error=Cancelled(CANCELLED))
    return replace(outcome, coverage=measured)


def check(
    run: RunContext,
    project: Project,
    test_command: str,
    tree: str,
    notify: Callable[[str], None],
) -> Verification:
    """Verifica una propuesta ya hecha sobre la versión `project.commit`, sin el modelo."""
    workspace = _workspaces(run, project, test_command, notify)
    notify("Corriendo los tests de la versión actual…")
    with workspace(project.commit, 1) as sandbox:
        baseline = _baseline(run, project, test_command, sandbox)
    notify("Verificando la propuesta en un entorno limpio…")
    with workspace(tree, 1) as clean:
        verification = judge(baseline, clean.run(test_command, project.test_timeout))
    if not verification.accepted:
        return verification
    generated = _compare(run, project, tree, workspace, notify)
    measured = _coverage(run, project, test_command, tree, workspace, notify)
    return replace(verification, coverage=measured, codegen=generated)


def _regenerate(
    run: RunContext,
    project: Project,
    test_command: str,
    outcome: Outcome,
    baseline: CommandResult,
    workspace: Callable[[str, int], AbstractContextManager[Sandbox]],
    notify: Callable[[str], None],
) -> Outcome:
    """Corre el generador del repo y suma a la propuesta el código generado que cambió."""
    draft = Draft(project.source, project.commit, outcome.attempts[-1].tree)
    spec = draft.codegen
    if spec is None:
        return outcome
    notify("Regenerando el código generado…")
    with workspace(draft.tree, 1) as clean:
        produced = generate(clean, spec, project.test_timeout)
    result: Codegen
    if isinstance(produced, Failed):
        result = produced
    else:
        try:
            updated = draft.regenerate(produced)
        except DraftError as exc:
            updated, result = (), Failed(str(exc))
        else:
            result = Regenerated(updated)
        if updated:
            notify("Verificando la propuesta con el código regenerado…")
            with workspace(draft.tree, 1) as clean:
                verification = judge(baseline, clean.run(test_command, project.test_timeout))
            if verification.accepted:
                written, deleted = draft.changes(draft.base)
                summary = f"Fragua regeneró el código generado con `{spec.command}`"
                outcome = replace(
                    outcome,
                    diff=draft.diff(),
                    files=tuple(sorted((*written, *deleted))),
                    attempts=(*outcome.attempts, Attempt(summary, draft.tree, verification)),
                    tree=draft.tree,
                )
            else:
                result = Failed("con el código regenerado, los tests no pasan")
    run.emit("codegen_checked", {"result": _result(result)})
    return replace(outcome, codegen=result)


def _compare(
    run: RunContext,
    project: Project,
    tree: str,
    workspace: Callable[[str, int], AbstractContextManager[Sandbox]],
    notify: Callable[[str], None],
) -> Codegen | None:
    """Si el código generado de la propuesta coincide con lo que produce su fuente."""
    draft = Draft(project.source, project.commit, tree)
    spec = draft.codegen
    if spec is None:
        return None
    notify("Comprobando el código generado…")
    with workspace(tree, 1) as clean:
        produced = generate(clean, spec, project.test_timeout)
    result: Codegen
    if isinstance(produced, Failed):
        result = produced
    else:
        try:
            different = draft.regenerate(produced)
        except DraftError as exc:
            result = Failed(str(exc))
        else:
            result = Stale(different) if different else Regenerated()
    run.emit("codegen_checked", {"result": _result(result)})
    return result


def _result(result: Codegen) -> str:
    match result:
        case Regenerated(updated=()):
            return "matches"
        case Regenerated():
            return "regenerated"
        case Stale():
            return "stale"
        case Failed():
            return "failed"


def _coverage(
    run: RunContext,
    project: Project,
    test_command: str,
    tree: str,
    workspace: Callable[[str, int], AbstractContextManager[Sandbox]],
    notify: Callable[[str], None],
) -> Coverage | None:
    """Qué líneas cambiadas corren los tests. `None` si no hay nada que medir."""
    lines = changed_lines(project.source, project.commit, tree)
    if not lines or not stacks.has_tests(BareRepoFiles(project.source, tree).paths()):
        return None
    if pending := unsupported(project.stack):
        return pending
    notify("Midiendo qué líneas cambiadas corren los tests…")
    with workspace(tree, 1) as clean:
        measured = measure(clean, project.stack, test_command, project.test_timeout, tuple(lines))
    run.emit("coverage_measured", {"measured": isinstance(measured, Measured)})
    return measured


def _workspaces(
    run: RunContext, project: Project, test_command: str, notify: Callable[[str], None]
) -> Callable[[str, int], AbstractContextManager[Sandbox]]:
    def on_blocked(destination: str) -> None:
        run.emit("egress_blocked", {"destination": destination})
        notify(f"Conexión bloqueada durante la instalación: {destination}")

    def workspace(version: str, hours: int) -> AbstractContextManager[Sandbox]:
        limits = Limits(lifetime_seconds=hours * 3600)
        return open_workspace(
            project.stack,
            project.source,
            version,
            test_command,
            on_blocked,
            limits,
            project.folder,
        )

    return workspace


def _baseline(
    run: RunContext, project: Project, test_command: str, sandbox: Sandbox
) -> CommandResult:
    baseline = sandbox.run(test_command, project.test_timeout)
    if reason := baseline.launch_error:
        # Ninguna propuesta podría pasar la verificación: no tiene sentido gastar en el modelo.
        raise FraguaError(cannot_launch(test_command, reason, run.repo or "owner/repo"))
    return baseline


def _without_fix(baseline: CommandResult, without: CommandResult) -> NewTests:
    """Un test que pasa igual sin el arreglo no lo prueba."""
    if without.timed_out or without.launch_error:
        return NewTests.UNKNOWN
    return NewTests.MISS if judge(baseline, without).accepted else NewTests.CATCH
