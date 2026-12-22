"""Recorrido completo de una propuesta: prepara los sandboxes, corre el Coder y verifica."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from fragua import stacks
from fragua.coder.agent import Coder, NewTests, Outcome, Status, Task
from fragua.coder.draft import Draft
from fragua.coder.tools import Toolbox, Workbench
from fragua.coder.verify import Verification, judge
from fragua.config.models import ToolName
from fragua.errors import FraguaError
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult, Limits, cannot_launch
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

    def on_blocked(destination: str) -> None:
        run.emit("egress_blocked", {"destination": destination})
        notify(f"Conexión bloqueada durante la instalación: {destination}")

    def workspace(version: str, hours: int):
        limits = Limits(lifetime_seconds=hours * 3600)
        return open_workspace(
            project.stack,
            project.source,
            version,
            task.test_command,
            on_blocked,
            limits,
            project.folder,
        )

    notify("Preparando el entorno y corriendo los tests actuales…")
    with workspace(project.commit, 4) as sandbox:
        baseline = sandbox.run(task.test_command, project.test_timeout)
        if reason := baseline.launch_error:
            # Ninguna propuesta podría pasar la verificación: no tiene sentido gastar en el modelo.
            raise FraguaError(cannot_launch(task.test_command, reason, run.repo or "owner/repo"))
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
    written, _ = draft.changes(draft.base)
    changed = tuple(path for path in written if stacks.is_test(path))
    if not changed:
        result = NewTests.NONE
    else:
        notify("Comprobando que los tests nuevos fallen sin el resto del cambio…")
        with workspace(draft.overlay(changed), 1) as original:
            result = _without_fix(baseline, original.run(task.test_command, project.test_timeout))
    run.emit("new_tests_checked", {"result": result.value, "files": len(changed)})
    return replace(outcome, new_tests=result)


def _without_fix(baseline: CommandResult, without: CommandResult) -> NewTests:
    """Un test que pasa igual sin el arreglo no lo prueba."""
    if without.timed_out or without.launch_error:
        return NewTests.UNKNOWN
    return NewTests.MISS if judge(baseline, without).accepted else NewTests.CATCH
