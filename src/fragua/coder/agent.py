"""El Coder: lee el pedido, modifica el código y corrige hasta pasar la verificación."""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from fragua.codegen import Codegen
from fragua.coder.tools import Toolbox, tail
from fragua.coder.verify import Verification, Verify
from fragua.config.models import CoderPolicy
from fragua.coverage import Coverage
from fragua.errors import Cancelled, FraguaError
from fragua.llm.messages import Message, ToolResults, UserMessage
from fragua.llm.router import ModelRouter
from fragua.llm.untrusted import Untrusted
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult
from fragua.stacks import has_tests

SYSTEM: Final = """\
Sos un programador que resuelve un pedido en un repositorio existente. Trabajás solo: nadie puede \
contestar preguntas durante la tarea.

Cómo trabajar:
- Leé el código relacionado antes de cambiarlo y encontrá la causa, no solo el síntoma.
- Hacé el cambio más chico que resuelva el pedido completo, con el estilo del proyecto.
- Agregá o ajustá tests que fallarían sin tu cambio, si el proyecto tiene tests.
- No borres, saltees ni debilites tests para que pasen. Si uno contradice el pedido, cambialo y \
explicalo al final.
- Corré los tests relacionados antes de terminar.
- Si el proyecto no tiene tests, no agregues tests ni herramientas para tests, salvo que el pedido \
lo pida: comprobá tu cambio con comandos propios.
- Evitá dependencias nuevas. Si una es imprescindible, agregala donde el proyecto las declara: se \
instala recién en la verificación final, no en la copia donde corrés comandos.

Cuando termines, respondé sin usar herramientas, con un resumen breve para quien va a revisar: qué \
causaba el problema, qué cambiaste y qué no pudiste comprobar. Escribilo en el idioma del pedido. \
Contá solo lo que comprobaste con una herramienta; Fragua corre la verificación y comprueba por su \
cuenta si tus tests fallan sin tu cambio. Si el pedido no se puede resolver o le falta información \
imprescindible, no cambies nada y explicá por qué."""


_LISTED_FILES: Final = 300
CANCELLED: Final = "lo detuviste con Ctrl+C"


class StepLimit(FraguaError):
    pass


class Status(StrEnum):
    SOLVED = "resuelto"
    NO_CHANGES = "sin-cambios"
    EXHAUSTED = "intentos-agotados"
    INTERRUPTED = "interrumpido"


class Previous(StrEnum):
    """Qué pasó con el trabajo anterior del Coder en el mismo pedido."""

    CI = "ci"
    """La CI del repo falló con la propuesta: la evidencia es el log."""
    PAUSED = "paused"
    """Fragua se detuvo a mitad del trabajo: el cambio a medias está aplicado."""
    CONFLICT = "conflict"
    """La base cambió y la propuesta ya no aplica: la evidencia es el cambio anterior."""
    STALE = "stale"
    """La base cambió y con ella fallan los tests: la evidencia es la verificación."""
    CONTROLS = "controls"
    """Los controles de Fragua marcaron la propuesta: la evidencia es lo que marcaron."""
    REVIEW = "review"
    """El Reviewer bloqueó la propuesta: la evidencia son sus bloqueos."""


class NewTests(StrEnum):
    """Qué pasa con los tests que agregó o cambió el Coder si se corren sin el resto del cambio."""

    CATCH = "fallan-sin-el-cambio"
    MISS = "pasan-sin-el-cambio"
    NONE = "sin-tests-nuevos"
    UNKNOWN = "sin-comprobar"


@dataclass(frozen=True)
class Task:
    title: str
    body: str
    origin: str
    """De dónde salió el pedido, como `issue #12`."""
    test_command: str
    previous: Previous | None = None
    """Si el Coder ya trabajó en el pedido: qué pasó con ese trabajo."""
    evidence: str = ""
    """Lo que acompaña a `previous`: un log, el cambio anterior o la verificación."""


@dataclass(frozen=True)
class Attempt:
    summary: str
    tree: str
    verification: Verification


@dataclass(frozen=True)
class Outcome:
    status: Status
    detail: str
    """Resumen del Coder, o el motivo por el que no terminó."""
    diff: str
    files: tuple[str, ...]
    """Archivos que cambia, incluidos los borrados."""
    attempts: tuple[Attempt, ...]
    error: FraguaError | None = None
    """Qué la interrumpió, si no terminó."""
    new_tests: NewTests | None = None
    """`None` si la propuesta no se aceptó."""
    tree: str = ""
    """Cómo quedó la copia al terminar, aunque no se haya aceptado."""
    coverage: Coverage | None = None
    """Qué líneas cambiadas corren los tests. `None` si no se midió."""
    codegen: Codegen | None = None
    """El código generado, regenerado por Fragua. `None` si el repo no declara."""


def _overview(paths: Sequence[str]) -> tuple[str, Untrusted]:
    """Los archivos del repo; si son demasiados, cuántos hay en cada carpeta principal."""
    origin = "archivos del repo"
    if len(paths) <= _LISTED_FILES:
        return "Archivos del repo:", Untrusted("\n".join(paths), origin)
    folders = Counter(f"{path.split('/')[0]}/" if "/" in path else path for path in paths)
    lines = [
        f"{name} ({count} archivos)" if name.endswith("/") else name
        for name, count in sorted(folders.items())
    ]
    return (
        f"El repo tiene {len(paths)} archivos. En la raíz hay:",
        Untrusted("\n".join(lines[:_LISTED_FILES]), origin),
    )


def _request(task: Task, baseline: CommandResult, paths: Sequence[str]) -> UserMessage:
    parts: list[str | Untrusted] = [
        "Resolvé este pedido:",
        Untrusted(f"{task.title}\n\n{task.body}".strip(), task.origin),
        (
            f"Los tests se corren con `{task.test_command}`."
            if has_tests(paths)
            else f"El repo no tiene tests. La verificación corre `{task.test_command}`."
        ),
        *_overview(paths),
    ]
    parts += _previous(task)
    if baseline.exit_code != 0:
        parts += [
            "Antes de tu cambio ya fallan. Puede ser por este problema o por otra causa, como que "
            "no hay red. No hace falta que arregles lo ajeno al pedido, pero no sumes fallas:",
            Untrusted(tail(baseline.output), "tests antes del cambio"),
        ]
    return UserMessage(tuple(parts))


def _previous(task: Task) -> list[str | Untrusted]:
    match task.previous:
        case None:
            return []
        case Previous.CI:
            return [
                "Ya hiciste un cambio para este pedido y está aplicado en la copia. Pasó los "
                "tests acá, pero la CI del repo falló con él. Corregí la causa sin deshacer lo "
                "que sirve:",
                Untrusted(task.evidence, "log de la CI"),
            ]
        case Previous.PAUSED:
            return [
                "Ya empezaste a trabajar en este pedido y Fragua se detuvo antes de que "
                "terminaras. Lo que habías cambiado está aplicado en la copia, sobre la versión "
                "actual del repo: revisalo y seguí desde ahí."
            ]
        case Previous.CONFLICT:
            return [
                "Ya hiciste un cambio para este pedido, pero el repo cambió después y ya no aplica "
                "sin conflictos. La copia tiene la versión actual, sin tu cambio. Este era; "
                "rehacelo sobre la versión actual:",
                Untrusted(task.evidence, "cambio anterior"),
            ]
        case Previous.STALE:
            return [
                "Ya hiciste un cambio para este pedido y está aplicado en la copia, sobre la "
                "versión actual del repo. Con los cambios nuevos del repo, la verificación falla. "
                "Corregí la causa sin deshacer lo que sirve:",
                Untrusted(task.evidence, "verificación"),
            ]
        case Previous.CONTROLS:
            return [
                "Ya hiciste un cambio para este pedido y está aplicado en la copia. Pasó los "
                "tests, pero los controles de Fragua lo marcaron. Corregí lo que indican sin "
                "deshacer lo que sirve:",
                Untrusted(task.evidence, "controles de Fragua"),
            ]
        case Previous.REVIEW:
            return [
                "Ya hiciste un cambio para este pedido y está aplicado en la copia. Pasó los "
                "tests y la CI del repo, pero otro modelo lo revisó y encontró problemas que "
                "bloquean el PR. Corregí los que correspondan sin deshacer lo que sirve; si "
                "alguno no corresponde, explicá por qué en el resumen:",
                Untrusted(task.evidence, "revisión del Reviewer"),
            ]


@dataclass(frozen=True)
class Coder:
    router: ModelRouter
    policy: CoderPolicy
    check_allowed: Callable[[], None]
    """Se llama antes de cada paso; si Fragua fue detenida, lanza un error."""

    def solve(
        self, run: RunContext, task: Task, toolbox: Toolbox, baseline: CommandResult, verify: Verify
    ) -> Outcome:
        attempts: list[Attempt] = []
        error: FraguaError | None = None
        try:
            status, detail = self._work(run, task, toolbox, baseline, verify, attempts)
        except KeyboardInterrupt:
            # Ctrl+C mientras corría un comando: se conserva lo hecho, como en los otros casos.
            status, detail, error = Status.INTERRUPTED, CANCELLED, Cancelled(CANCELLED)
        except FraguaError as exc:
            # Presupuesto, modelo, sandbox o freno: se conserva lo hecho hasta acá.
            status, detail, error = Status.INTERRUPTED, str(exc), exc
            if isinstance(exc.__cause__, KeyboardInterrupt):
                # Ctrl+C durante la llamada al modelo.
                error = Cancelled(detail)
        run.emit("coder_finished", {"status": status.value, "attempts": len(attempts)})
        if status is Status.EXHAUSTED:
            run.emit("needs_human_decision", {"attempts": [a.summary[:500] for a in attempts]})
        draft = toolbox.bench.draft
        written, deleted = draft.changes(draft.base)
        files = tuple(sorted((*written, *deleted)))
        return Outcome(status, detail, draft.diff(), files, tuple(attempts), error, tree=draft.tree)

    def _work(
        self,
        run: RunContext,
        task: Task,
        toolbox: Toolbox,
        baseline: CommandResult,
        verify: Verify,
        attempts: list[Attempt],
    ) -> tuple[Status, str]:
        draft = toolbox.bench.draft
        messages: list[Message] = [_request(task, baseline, draft.paths())]
        for _ in range(self.policy.max_steps):
            self.check_allowed()
            reply = self.router.call(run, SYSTEM, tuple(messages), toolbox.tools())
            messages.append(reply)
            if reply.tool_calls:
                results = tuple(toolbox.call(run, call) for call in reply.tool_calls)
                messages.append(ToolResults(results))
                continue
            if draft.tree == draft.base:
                return Status.NO_CHANGES, reply.text
            self.check_allowed()
            verification = verify(draft.tree)
            attempts.append(Attempt(reply.text, draft.tree, verification))
            run.emit("verification", {"attempt": len(attempts), "result": verification.result})
            if verification.accepted:
                return Status.SOLVED, reply.text
            if len(attempts) > self.policy.max_retries:
                return Status.EXHAUSTED, f"la verificación falló {len(attempts)} veces"
            messages.append(
                UserMessage(
                    (
                        "La verificación en un entorno limpio falló. Corregí la causa:",
                        Untrusted(tail(verification.output), "verificación"),
                    )
                )
            )
        raise StepLimit(
            f"el Coder llegó al límite de {self.policy.max_steps} pasos "
            "(`coder.max_steps` en global_policies.yaml)"
        )
