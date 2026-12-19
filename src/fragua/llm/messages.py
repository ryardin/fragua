"""Vocabulario común entre los agentes y los proveedores de modelos."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from fragua.errors import FraguaError
from fragua.llm.untrusted import Untrusted

type Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ModelError(FraguaError):
    pass


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    """Sin contar los que se leyeron o escribieron en caché."""
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class ModelInterrupted(ModelError):
    """La llamada se cortó. `usage` es lo máximo que pudo consumir, o `None` si no empezó."""

    def __init__(self, message: str, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class UnusableReply(ModelInterrupted):
    """El modelo contestó algo que no sirve: es una falla suya, no del servicio."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, object]
    """JSON Schema de un objeto, con `required` y sin propiedades adicionales."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class UserMessage:
    parts: tuple[str | Untrusted, ...]
    """`str` es texto de Fragua; todo lo demás va como `Untrusted`."""


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    output: Untrusted
    failed: bool = False


@dataclass(frozen=True)
class ToolResults:
    results: tuple[ToolResult, ...]


@dataclass(frozen=True)
class Reply:
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: Usage
    stop: Literal["done", "tools", "truncated", "refused"]
    provider: str = ""
    native: tuple[Mapping[str, object], ...] = field(default=(), repr=False)
    """Contenido original, para devolvérselo intacto al mismo proveedor."""


type Message = UserMessage | ToolResults | Reply


@dataclass(frozen=True)
class ModelRequest:
    model: str
    system: str
    messages: Sequence[Message]
    tools: Sequence[Tool]
    max_output_tokens: int
    effort: Effort | None
    cache: bool


type OnWait = Callable[[float, str], None]
"""Recibe los segundos de espera antes de un reintento y el motivo."""


def ignore_wait(seconds: float, reason: str) -> None: ...


class ModelProvider(Protocol):
    def check(self, model: str) -> None:
        """Falla si la credencial no sirve o el modelo no está disponible. No genera gasto."""
        ...

    def count_tokens(self, request: ModelRequest) -> int:
        """Tokens de entrada del pedido, o una cota superior. No genera gasto."""
        ...

    def complete(self, request: ModelRequest, on_wait: OnWait = ignore_wait) -> Reply: ...
