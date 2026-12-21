"""Modelos de cualquier proveedor que acepte el formato Chat Completions de OpenAI."""

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, cast

import httpx
from pydantic import BaseModel, ValidationError

from fragua.config.models import Endpoint
from fragua.llm.credentials import clean_key, no_funds, out_of_funds, rejected_key
from fragua.llm.messages import (
    Message,
    ModelError,
    ModelInterrupted,
    ModelRequest,
    OnWait,
    Reply,
    ToolCall,
    ToolResults,
    UnusableReply,
    Usage,
    UserMessage,
    ignore_wait,
)
from fragua.llm.untrusted import Untrusted

LOCAL: Final = "ollama"
PRESETS: Final[Mapping[str, Endpoint]] = {
    "gemini": Endpoint(
        url="https://generativelanguage.googleapis.com/v1beta/openai", key_env="GEMINI_API_KEY"
    ),
    "groq": Endpoint(
        url="https://api.groq.com/openai/v1",
        key_env="GROQ_API_KEY",
        output_limit="max_completion_tokens",
    ),
    "mistral": Endpoint(url="https://api.mistral.ai/v1", key_env="MISTRAL_API_KEY"),
    LOCAL: Endpoint(url="http://localhost:11434/v1"),
    "openai": Endpoint(
        url="https://api.openai.com/v1",
        key_env="OPENAI_API_KEY",
        output_limit="max_completion_tokens",
    ),
    "openrouter": Endpoint(url="https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY"),
}
_STOPS: Final[Mapping[str, Literal["done", "tools", "truncated", "refused"]]] = {
    "stop": "done",
    "tool_calls": "tools",
    "function_call": "tools",
    "length": "truncated",
    "model_length": "truncated",
    "content_filter": "refused",
}
_RETRIES: Final = 4
_TEMPORARY: Final = frozenset({429, 500, 502, 503, 504, 529})
_MAX_WAIT: Final = 60
_MESSAGE_OVERHEAD: Final = 50


class _Details(BaseModel):
    cached_tokens: int | None = None
    cache_write_tokens: int | None = None


class _Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int = 0
    total_tokens: int = 0
    prompt_tokens_details: _Details | None = None


class _Choice(BaseModel):
    message: dict[str, Any]
    finish_reason: str | None = None


class _Completion(BaseModel):
    choices: list[_Choice]
    usage: _Usage | None = None


class _Model(BaseModel):
    id: str


class _Models(BaseModel):
    data: list[_Model]


def _wire(message: Message, provider: str) -> list[dict[str, Any]]:
    if isinstance(message, UserMessage):
        texts = [p.render() if isinstance(p, Untrusted) else p for p in message.parts]
        return [{"role": "user", "content": "\n\n".join(texts)}]
    if isinstance(message, ToolResults):
        return [
            {
                "role": "tool",
                "tool_call_id": result.call_id,
                "content": ("ERROR:\n" if result.failed else "") + result.output.render(),
            }
            for result in message.results
        ]
    if message.provider == provider:
        # Intacto: algunos proveedores agregan datos propios que exigen recibir de vuelta.
        return [dict(item) for item in message.native]
    reply: dict[str, Any] = {"role": "assistant", "content": message.text}
    if message.tool_calls:
        reply["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(dict(call.arguments), ensure_ascii=False),
                },
            }
            for call in message.tool_calls
        ]
    return [reply]


def _size(value: object) -> int:
    """Cota de tokens: ningún token ocupa menos de un byte."""
    return len(json.dumps(value, ensure_ascii=False).encode())


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    parts = cast(list[object], content) if isinstance(content, list) else []
    blocks = (cast(dict[str, object], part) for part in parts if isinstance(part, dict))
    return "".join(str(block.get("text", "")) for block in blocks if block.get("type") == "text")


def _arguments(raw: object) -> dict[str, object]:
    """Si no es un objeto JSON queda vacío: la herramienta le explica al modelo qué falta."""
    try:
        value: object = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _error_detail(response: httpx.Response) -> str:
    try:
        body: object = response.json()
    except ValueError:
        return ""
    # Gemini envuelve el error en una lista.
    if isinstance(body, list) and body:
        body = cast(list[object], body)[0]
    error = cast(dict[str, object], body).get("error") if isinstance(body, dict) else None
    message = cast(dict[str, object], error).get("message") if isinstance(error, dict) else error
    return f": {str(message)[:500]}" if message else ""


@dataclass(frozen=True)
class CompatibleProvider:
    """Toma la clave del entorno. Nunca pasa por la configuración ni por el sandbox."""

    name: str
    endpoint: Endpoint
    # Sin seguir redirecciones: llevarían el código y la clave a otro servidor.
    client: httpx.Client = field(
        default_factory=lambda: httpx.Client(timeout=httpx.Timeout(600, connect=15))
    )
    sleep: Callable[[float], None] = time.sleep

    def check(self, model: str) -> None:
        if self.name == "openrouter":
            # Su lista de modelos es pública: no comprueba la clave.
            self._expect_ok(self._send("GET", "key"))
        response = self._expect_ok(self._send("GET", "models"))
        try:
            known = {item.id for item in _Models.model_validate_json(response.content).data}
        except ValidationError as exc:
            raise ModelError(f"`{self.name}` devolvió una lista de modelos inesperada") from exc
        if not known & {model, f"models/{model}"}:
            raise ModelError(f"`{self.name}` no ofrece el modelo `{model}` para tu cuenta")

    def count_tokens(self, request: ModelRequest) -> int:
        """Cota superior, sin consultar a nadie: no todos los proveedores saben contar gratis.

        Parte de lo que informó la última respuesta y supone lo peor para lo agregado después.
        """
        for index in range(len(request.messages) - 1, -1, -1):
            reply = request.messages[index]
            if isinstance(reply, Reply) and reply.provider == self.name:
                usage = reply.usage
                known = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
                added = [m for item in request.messages[index + 1 :] for m in self._wire(item)]
                new = _size(added) + _MESSAGE_OVERHEAD * (len(added) + 1)
                return known + usage.output_tokens + new
        body = self._body(request)
        return _size(body) + _MESSAGE_OVERHEAD * len(body["messages"])

    def complete(self, request: ModelRequest, on_wait: OnWait = ignore_wait) -> Reply:
        worst = Usage(self.count_tokens(request), request.max_output_tokens)
        try:
            response = self._send("POST", "chat/completions", self._body(request), worst, on_wait)
        except KeyboardInterrupt as exc:
            raise ModelInterrupted("cancelaste la llamada al modelo", worst) from exc
        try:
            self._expect_ok(response)
        except ModelError as exc:
            raise ModelInterrupted(str(exc)) from exc
        try:
            completion = _Completion.model_validate_json(response.content)
            choice = completion.choices[0]
        except (ValidationError, IndexError) as exc:
            reason = f"`{self.name}` no devolvió una respuesta{_error_detail(response)}"
            raise ModelInterrupted(reason, worst) from exc
        # Si no informa el consumo, se cuenta el máximo.
        usage = _usage(completion.usage) if completion.usage else worst
        return self._reply(choice, usage)

    def _reply(self, choice: _Choice, usage: Usage) -> Reply:
        message = {key: value for key, value in choice.message.items() if value is not None}
        message.setdefault("role", "assistant")
        message.setdefault("content", "")
        calls: list[ToolCall] = []
        for index, call in enumerate(message.get("tool_calls") or ()):
            # Algunos no identifican el pedido, y sin eso no se le puede contestar.
            call["id"] = call.get("id") or f"call_{index}"
            function = call.get("function") or {}
            arguments = _arguments(function.get("arguments"))
            calls.append(ToolCall(call["id"], str(function.get("name", "")), arguments))
        if not calls:
            message.pop("tool_calls", None)
        stop = _STOPS.get(choice.finish_reason or "")
        if message.get("refusal"):
            stop = "refused"
        if stop is None:
            raise UnusableReply(f"el modelo se detuvo por `{choice.finish_reason}`", usage)
        if stop in ("done", "tools"):
            stop = "tools" if calls else "done"
        text = _text(message["content"])
        return Reply(text, tuple(calls), usage, stop, self.name, (message,))

    def _wire(self, message: Message) -> list[dict[str, Any]]:
        return _wire(message, self.name)

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": request.system},
                *(item for message in request.messages for item in self._wire(message)),
            ],
            self.endpoint.output_limit: request.max_output_tokens,
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.parameters),
                    },
                }
                for tool in request.tools
            ]
        if request.effort:
            body["reasoning_effort"] = request.effort
        return body

    def _send(
        self,
        method: str,
        path: str,
        body: object = None,
        worst: Usage | None = None,
        on_wait: OnWait = ignore_wait,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if variable := self.endpoint.key_env:
            key = self._key()
            if not key:
                raise ModelError(
                    f"falta la clave de `{self.name}`: guardala en la variable {variable}"
                )
            headers["Authorization"] = f"Bearer {key}"
        url = f"{self.endpoint.url.rstrip('/')}/{path}"
        for attempt in range(_RETRIES + 1):
            try:
                response = self.client.request(method, url, json=body, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise ModelInterrupted(f"no hay conexión con `{self.name}` ({url})") from exc
            except httpx.HTTPError as exc:
                # El pedido salió: pudo cobrarse aunque no haya llegado la respuesta.
                reason = f"se cortó la conexión con `{self.name}`: {type(exc).__name__}"
                raise ModelInterrupted(reason, worst) from exc
            wait = _wait(response, attempt)
            if wait is None:
                return response
            limited = response.status_code == 429
            on_wait(wait, "límite de uso" if limited else f"error {response.status_code}")
            self.sleep(wait)
        raise AssertionError("inalcanzable")  # pragma: no cover

    def _key(self) -> str:
        variable = self.endpoint.key_env
        return clean_key(os.environ.get(variable), variable) if variable else ""

    def _expect_ok(self, response: httpx.Response) -> httpx.Response:
        if response.status_code == 200:
            return response
        detail = _error_detail(response)
        if key := self._key():
            # Algunos servidores repiten en el error la clave que recibieron.
            detail = detail.replace(key, "[clave]")
        # Gemini responde 400, y no 401, si la clave es incorrecta o venció.
        bad_key = response.status_code == 400 and "api key" in detail.lower()
        match 401 if bad_key else response.status_code:
            case status if out_of_funds(status, detail):
                reason = f"{no_funds(self.name)}{detail}"
            case 401 if self.endpoint.key_env:
                reason = f"{rejected_key(self.name, self.endpoint.key_env, key)}{detail}"
            case 401:
                reason = (
                    f"`{self.name}` pide una clave: indicá en `key_env`, en routing_rules.yaml, "
                    f"la variable de entorno que la contiene{detail}"
                )
            case 403:
                reason = (
                    f"`{self.name}` no te permite usar este modelo: puede faltarle permiso a tu "
                    f"clave o a tu cuenta{detail}"
                )
            case 404:
                reason = f"`{self.name}` no encontró el modelo o la dirección{detail}"
            case 429:
                reason = f"se alcanzó el límite de uso de `{self.name}`: probá más tarde{detail}"
            case status if status >= 500:
                reason = f"`{self.name}` tiene problemas (error {status}): probá más tarde{detail}"
            case status:
                reason = f"`{self.name}` rechazó el pedido (error {status}){detail}"
        raise ModelError(reason)


def _wait(response: httpx.Response, attempt: int) -> float | None:
    """Segundos de espera antes de reintentar, o `None` si no tiene sentido."""
    if response.status_code not in _TEMPORARY or attempt == _RETRIES:
        return None
    if out_of_funds(response.status_code, _error_detail(response)):
        return None
    try:
        wait = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        wait = 5 * 2**attempt
    return wait if 0 <= wait <= _MAX_WAIT else None


def _usage(usage: _Usage) -> Usage:
    details = usage.prompt_tokens_details or _Details()
    read, written = details.cached_tokens or 0, details.cache_write_tokens or 0
    return Usage(
        input_tokens=max(usage.prompt_tokens - read - written, 0),
        # El total incluye el razonamiento aunque el proveedor lo omita en la salida.
        output_tokens=max(usage.completion_tokens, usage.total_tokens - usage.prompt_tokens),
        cache_read_tokens=read,
        cache_write_tokens=written,
    )
