"""Herramientas del Coder. Las que no están habilitadas para su rol no existen para él."""

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from fragua.coder.draft import Draft, DraftError
from fragua.config.models import ToolName
from fragua.llm.messages import Tool, ToolCall, ToolResult
from fragua.llm.untrusted import Untrusted
from fragua.obs.redact import redact_text
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult

_MAX_LINES: Final = 600
_MAX_ENTRIES: Final = 300
MAX_OUTPUT: Final = 20_000
_COMMAND_TIMEOUT: Final = 600


class Runner(Protocol):
    def run(self, command: str, timeout: float) -> CommandResult: ...

    def load(self, source: Path, commit: str, paths: tuple[str, ...]) -> None: ...


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Read(_Arguments):
    ruta: str
    desde: int = Field(description="Primera línea, contando desde 1")


class List(_Arguments):
    patron: str = Field(description="Por ejemplo `**/*.py`, o `**` para todos")


class Search(_Arguments):
    expresion: str = Field(description="Expresión regular extendida (ERE)")
    archivos: str = Field(description="Patrón de archivos, como `src/**`; `**` para todos")


class Edit(_Arguments):
    ruta: str
    buscar: str = Field(description="Texto exacto, que aparezca una sola vez en el archivo")
    reemplazar: str


class Create(_Arguments):
    ruta: str
    contenido: str


class Delete(_Arguments):
    ruta: str


class Execute(_Arguments):
    comando: str = Field(description="Comando de bash, desde la raíz del repo")


def tail(text: str) -> str:
    """Final de una salida, sin secretos: ahí suele estar el error."""
    clean, _ = redact_text(text)
    return clean if len(clean) <= MAX_OUTPUT else f"[…]\n{clean[-MAX_OUTPUT:]}"


@dataclass
class Workbench:
    """La propuesta en curso y el sandbox donde se prueba."""

    draft: Draft
    sandbox: Runner
    _synced: str = field(init=False)

    def __post_init__(self) -> None:
        # El sandbox arranca con la versión original; si la propuesta sigue a una anterior, sus
        # archivos se copian antes del primer comando.
        self._synced = self.draft.base

    def execute(self, command: str) -> CommandResult:
        self._sync()
        return self.sandbox.run(command, _COMMAND_TIMEOUT)

    def _sync(self) -> None:
        written, deleted = self.draft.changes(self._synced)
        if deleted:
            self.sandbox.run(f"rm -f -- {shlex.join(deleted)}", 60)
        if written:
            self.sandbox.load(self.draft.source, self.draft.tree, written)
        self._synced = self.draft.tree


def _read(bench: Workbench, args: Read) -> str:
    lines = bench.draft.read(args.ruta).split("\n")
    start = max(args.desde, 1)
    shown = lines[start - 1 : start - 1 + _MAX_LINES]
    text = "\n".join(f"{number}\t{line}" for number, line in enumerate(shown, start))
    rest = len(lines) - (start - 1 + len(shown))
    return f"{text}\n[faltan {rest} líneas]" if rest > 0 else text


def _limited(items: tuple[str, ...]) -> str:
    if not items:
        return "sin resultados"
    text = "\n".join(item[:400] for item in items[:_MAX_ENTRIES])
    rest = len(items) - _MAX_ENTRIES
    return f"{text}\n[y {rest} más: acotá la búsqueda]" if rest > 0 else text


def _list(bench: Workbench, args: List) -> str:
    return _limited(bench.draft.paths(args.patron))


def _search(bench: Workbench, args: Search) -> str:
    return _limited(bench.draft.search(args.expresion, args.archivos))


def _edit(bench: Workbench, args: Edit) -> str:
    bench.draft.replace(args.ruta, args.buscar, args.reemplazar)
    return "editado"


def _create(bench: Workbench, args: Create) -> str:
    bench.draft.create(args.ruta, args.contenido)
    return "creado"


def _delete(bench: Workbench, args: Delete) -> str:
    bench.draft.delete(args.ruta)
    return "borrado"


def _execute(bench: Workbench, args: Execute) -> str:
    result = bench.execute(args.comando)
    ending = "se cortó por tiempo" if result.timed_out else f"código de salida {result.exit_code}"
    return f"{tail(result.output)}\n[{ending}]"


@dataclass(frozen=True)
class _Definition[A: _Arguments]:
    description: str
    arguments: type[A]
    action: Callable[[Workbench, A], str]

    def call(self, bench: Workbench, arguments: Mapping[str, object]) -> str:
        return self.action(bench, self.arguments.model_validate(arguments))

    def tool(self, name: str) -> Tool:
        schema = self.arguments.model_json_schema()
        schema.pop("title")
        return Tool(name, self.description, schema)


_TOOLS: Final[
    Mapping[
        ToolName,
        _Definition[Read]
        | _Definition[List]
        | _Definition[Search]
        | _Definition[Edit]
        | _Definition[Create]
        | _Definition[Delete]
        | _Definition[Execute],
    ]
] = {
    ToolName.READ: _Definition(
        f"Muestra un archivo con sus números de línea, hasta {_MAX_LINES} líneas por vez.",
        Read,
        _read,
    ),
    ToolName.LIST: _Definition("Lista los archivos del repo.", List, _list),
    ToolName.SEARCH: _Definition("Busca texto en los archivos del repo.", Search, _search),
    ToolName.EDIT: _Definition(
        "Reemplaza un fragmento de un archivo. No incluyas los números de línea.", Edit, _edit
    ),
    ToolName.CREATE: _Definition("Crea un archivo nuevo.", Create, _create),
    ToolName.DELETE: _Definition("Borra un archivo.", Delete, _delete),
    ToolName.EXECUTE: _Definition(
        "Corre un comando en una copia aislada del repo, sin red, con tus ediciones aplicadas. "
        "Sirve para correr tests o explorar. Los archivos que el comando modifique no forman parte "
        "de tu propuesta: para cambiar el repo usá las herramientas de edición.",
        Execute,
        _execute,
    ),
}


def _target(call: ToolCall) -> str:
    names = ("ruta", "comando", "expresion", "patron")
    return next((str(call.arguments[name]) for name in names if name in call.arguments), "")


@dataclass(frozen=True)
class Toolbox:
    bench: Workbench
    allowed: tuple[ToolName, ...]
    """Fijas durante toda la corrida: salen de la configuración, no de la conversación."""

    def tools(self) -> tuple[Tool, ...]:
        return tuple(_TOOLS[name].tool(name) for name in self.allowed)

    def call(self, run: RunContext, call: ToolCall) -> ToolResult:
        definition = next((_TOOLS[name] for name in self.allowed if name == call.name), None)
        if definition is None:
            run.emit("permission_denied", {"tool": call.name[:100]})
            return self._result(call, f"la herramienta `{call.name}` no está permitida", True)
        try:
            output = definition.call(self.bench, call.arguments)
        except ValidationError as exc:
            problems = "; ".join(f"{e['loc']}: {e['msg']}" for e in exc.errors())
            output, failed = f"argumentos inválidos: {problems}", True
        except DraftError as exc:
            output, failed = str(exc), True
        else:
            failed = False
        run.emit("tool_call", {"tool": call.name, "target": _target(call)[:200], "failed": failed})
        return self._result(call, output, failed)

    @staticmethod
    def _result(call: ToolCall, output: str, failed: bool) -> ToolResult:
        origin = f"{call.name} {_target(call)}".strip()
        return ToolResult(call.id, Untrusted(output, origin), failed)
