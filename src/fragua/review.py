"""El Reviewer: otro modelo revisa el PR sin ver nada de lo que hizo el Coder.

Recibe el pedido, el diff y el resultado de los controles y de la CI. Puede leer, listar y buscar
en la versión base del repo; no ejecuta nada ni cambia nada. Termina con un dictamen: una lista de
hallazgos con archivo, línea, severidad y categoría. Un bloqueo frena el PR hasta que el Coder lo
corrija; un riesgo no frena, pero queda para quien decide. Nunca aprueba el PR en GitHub: la
aprobación de un modelo no cuenta.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from fragua.app.pulls import LineComment
from fragua.coder.draft import Draft
from fragua.coder.tools import Toolbox, Workbench
from fragua.config.models import READ_ONLY, ReviewerPolicy, ToolName
from fragua.errors import FraguaError
from fragua.llm.messages import Message, Tool, ToolCall, ToolResult, ToolResults, UserMessage
from fragua.llm.router import ModelRouter
from fragua.llm.untrusted import Untrusted
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult

VERDICT: Final = "dictamen"
_LISTED: Final = 20

SYSTEM: Final = f"""\
Sos el Reviewer de un cambio a un repositorio existente. Otro modelo hizo el cambio y ya pasó los \
tests y la CI del repo. Tu trabajo es encontrar lo que se les escapó: bugs, casos que no cubre, \
riesgos de seguridad, regresiones en otras partes del código y diferencias con lo que pide el \
pedido.

Cómo trabajar:
- Revisá el diff contra el pedido. Con las herramientas leés la versión del repo anterior al \
cambio: buscá quién usa lo que cambia, las interfaces y los tests relacionados.
- No ejecutás nada. No opines de estilo ni de gustos: solo lo que puede fallar o hacer daño.
- Un bloqueo es un problema que hay que corregir antes de integrar. Un riesgo es algo que una \
persona debería mirar, pero que no impide integrar. Si no estás seguro de que sea un problema, es \
un riesgo, no un bloqueo.
- Señalá la línea del archivo nuevo, como aparece en el diff, si el hallazgo está en una.

Para terminar, llamá a `{VERDICT}` con un resumen breve y los hallazgos. Sin hallazgos, la lista \
va vacía. Escribí en el idioma del pedido."""


class ReviewLimit(FraguaError):
    pass


class Severity(StrEnum):
    HIGH = "alta"
    MEDIUM = "media"
    LOW = "baja"


class Kind(StrEnum):
    BLOCK = "bloqueo"
    RISK = "riesgo"


@dataclass(frozen=True)
class Remark:
    """Un hallazgo del Reviewer."""

    path: str
    line: int | None
    severity: Severity
    category: str
    kind: Kind
    text: str


@dataclass(frozen=True)
class Review:
    summary: str
    remarks: tuple[Remark, ...] = ()

    @property
    def blocks(self) -> tuple[Remark, ...]:
        return tuple(remark for remark in self.remarks if remark.kind is Kind.BLOCK)

    @property
    def risks(self) -> tuple[Remark, ...]:
        return tuple(remark for remark in self.remarks if remark.kind is Kind.RISK)


@dataclass(frozen=True)
class Change:
    """Lo único que ve el Reviewer del cambio: nada del Coder."""

    title: str
    body: str
    origin: str
    """De dónde salió el pedido, como `issue #12`."""
    diff: str
    checks: str
    """Qué dijeron los controles de Fragua y la CI del repo."""


class _Remark(BaseModel):
    model_config = ConfigDict(extra="forbid")

    archivo: str = Field(min_length=1)
    linea: int | None = Field(default=None, ge=1, description="Línea del archivo nuevo")
    severidad: Literal["alta", "media", "baja"]
    categoria: str = Field(
        min_length=1, max_length=60, description="Por ejemplo: lógica, inyección, regresión"
    )
    tipo: Literal["bloqueo", "riesgo"]
    explicacion: str = Field(min_length=1, description="Qué falla, cuándo y cómo corregirlo")


class _Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resumen: str
    hallazgos: list[_Remark] = []


def _verdict_tool() -> Tool:
    schema = _Verdict.model_json_schema()
    schema.pop("title")
    return Tool(VERDICT, "Entrega la revisión terminada.", schema)


class _NoRunner:
    """El Reviewer no ejecuta nada: sin la herramienta `ejecutar`, esto nunca se llama."""

    def run(self, command: str, timeout: float) -> CommandResult:
        raise FraguaError("el Reviewer no ejecuta comandos")

    def load(self, source: Path, commit: str, paths: tuple[str, ...]) -> None:
        raise FraguaError("el Reviewer no ejecuta comandos")


def read_only(source: Path, commit: str, tools: Sequence[ToolName]) -> Toolbox:
    """Herramientas de lectura sobre la versión base: solo las de `tools` que no escriben."""
    allowed = tuple(name for name in tools if name in READ_ONLY)
    return Toolbox(Workbench(Draft(source, commit), _NoRunner()), allowed)


@dataclass(frozen=True)
class Reviewer:
    router: ModelRouter
    policy: ReviewerPolicy
    check_allowed: Callable[[], None]
    """Se llama antes de cada paso; si Fragua fue detenida, lanza un error."""

    def review(self, run: RunContext, change: Change, toolbox: Toolbox) -> Review:
        messages: list[Message] = [_request(change)]
        tools = (*toolbox.tools(), _verdict_tool())
        for _ in range(self.policy.max_steps):
            self.check_allowed()
            reply = self.router.call(run, SYSTEM, tuple(messages), tools)
            messages.append(reply)
            if not reply.tool_calls:
                messages.append(UserMessage((f"Terminá llamando a `{VERDICT}`.",)))
                continue
            results: list[ToolResult] = []
            done: Review | None = None
            for call in reply.tool_calls:
                if call.name != VERDICT:
                    results.append(toolbox.call(run, call))
                    continue
                found, problem = _parse(call)
                done = done or found
                results.append(_answer(call, problem or "recibido", failed=found is None))
            if done is not None:
                run.emit(
                    "review_finished",
                    {"blocks": len(done.blocks), "risks": len(done.risks)},
                )
                return done
            messages.append(ToolResults(tuple(results)))
        raise ReviewLimit(
            f"el Reviewer llegó al límite de {self.policy.max_steps} pasos "
            "(`reviewer.max_steps` en global_policies.yaml)"
        )


def _parse(call: ToolCall) -> tuple[Review | None, str]:
    try:
        verdict = _Verdict.model_validate(call.arguments)
    except ValidationError as exc:
        problems = "; ".join(f"{e['loc']}: {e['msg']}" for e in exc.errors())
        return None, f"dictamen inválido: {problems}"
    remarks = tuple(
        Remark(
            item.archivo.strip().removeprefix("b/"),
            item.linea,
            Severity(item.severidad),
            item.categoria.strip(),
            Kind(item.tipo),
            item.explicacion.strip(),
        )
        for item in verdict.hallazgos
    )
    return Review(verdict.resumen.strip(), remarks), ""


def _answer(call: ToolCall, text: str, *, failed: bool) -> ToolResult:
    return ToolResult(call.id, Untrusted(text, VERDICT), failed)


def _request(change: Change) -> UserMessage:
    return UserMessage(
        (
            "Revisá este cambio. El pedido:",
            Untrusted(f"{change.title}\n\n{change.body}".strip(), change.origin),
            "El cambio:",
            Untrusted(change.diff, "diff del cambio"),
            "Lo que dijeron los controles de Fragua y la CI del repo:",
            Untrusted(change.checks, "controles y CI"),
        )
    )


# Cómo se publica


_HUNK: Final = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def commentable(diff: str) -> Mapping[str, frozenset[int]]:
    """Las líneas del archivo nuevo que muestra el diff: solo en ellas GitHub admite comentarios."""
    found: dict[str, set[int]] = {}
    path: str | None = None
    line = 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            name = text[4:].strip()
            path = name.removeprefix("b/") if name != "/dev/null" else None
            continue
        if text.startswith("--- ") or text.startswith("diff --git"):
            continue
        if hunk := _HUNK.match(text):
            line = int(hunk[1])
            continue
        if path is None or not line:
            continue
        if text.startswith((" ", "+")):
            found.setdefault(path, set()).add(line)
            line += 1
    return {name: frozenset(lines) for name, lines in found.items()}


def _label(remark: Remark) -> str:
    return f"**{remark.kind.value.capitalize()}** · {remark.severity.value} · {remark.category}"


def _where(remark: Remark) -> str:
    return f"`{remark.path}:{remark.line}`" if remark.line else f"`{remark.path}`"


def publication(
    review: Review, diff: str, clean: Callable[[str], str]
) -> tuple[str, tuple[LineComment, ...]]:
    """El cuerpo de la review y sus comentarios por línea. `clean` limpia el texto del modelo."""
    lines = commentable(diff)
    comments: list[LineComment] = []
    loose: list[str] = []
    for remark in review.remarks:
        if remark.line is not None and remark.line in lines.get(remark.path, frozenset()):
            body = f"{_label(remark)}\n\n{clean(remark.text)}"
            comments.append(LineComment(remark.path, remark.line, body))
        else:
            loose.append(f"- {clean(_where(remark))} {_label(remark)}: {clean(remark.text)}")
    blocks, risks = len(review.blocks), len(review.risks)
    if blocks:
        verdict = f"encontró {_count(blocks, 'bloqueo', 'bloqueos')}"
        verdict += f" y {_count(risks, 'riesgo', 'riesgos')}" if risks else ""
    elif risks:
        verdict = f"no encontró bloqueos; marcó {_count(risks, 'riesgo', 'riesgos')}"
    else:
        verdict = "no encontró bloqueos ni riesgos"
    parts = [
        f"Revisión del Reviewer de Fragua (otro modelo, sin ver el trabajo del Coder): {verdict}.",
        clean(review.summary),
    ]
    if loose:
        parts.append("Fuera de las líneas del cambio:\n" + "\n".join(loose[:_LISTED]))
        if len(loose) > _LISTED:
            parts.append(f"Y {len(loose) - _LISTED} más.")
    return "\n\n".join(part for part in parts if part), tuple(comments)


def evidence(review: Review) -> str:
    """Los bloqueos, para que el Coder los corrija."""
    lines = [
        f"- {_where(remark)} [{remark.severity.value}, {remark.category}]: {remark.text}"
        for remark in review.blocks
    ]
    return "\n".join([review.summary, *lines]).strip()


def signals(review: Review) -> list[dict[str, str | int | None]]:
    """Los riesgos, con su justificación, para quien decide."""
    return [
        {
            "path": remark.path,
            "line": remark.line,
            "severity": remark.severity.value,
            "category": remark.category,
            "text": remark.text,
        }
        for remark in review.risks
    ]


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"
