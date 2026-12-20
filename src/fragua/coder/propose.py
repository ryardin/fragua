"""Recorrido completo de una propuesta: prepara los sandboxes, corre el Coder y verifica."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fragua.coder.agent import Coder, Outcome, Task
from fragua.coder.draft import Draft
from fragua.coder.tools import Toolbox, Workbench
from fragua.coder.verify import Verification, judge
from fragua.config.models import Stack, ToolName
from fragua.errors import FraguaError
from fragua.obs.trace import RunContext
from fragua.sandbox import Limits, cannot_launch
from fragua.workspace import open_workspace


@dataclass(frozen=True)
class Project:
    stack: Stack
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
) -> Outcome:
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
        toolbox = Toolbox(Workbench(Draft(project.source, project.commit), sandbox), tools)

        def verify(tree: str) -> Verification:
            # En un sandbox nuevo: nada que el agente haya dejado en el suyo puede influir.
            notify("Verificando la propuesta en un entorno limpio…")
            with workspace(tree, 1) as clean:
                return judge(baseline, clean.run(task.test_command, project.test_timeout))

        notify("El Coder está trabajando…")
        return coder.solve(run, task, toolbox, baseline, verify)
