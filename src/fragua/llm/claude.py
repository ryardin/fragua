"""Proveedor `anthropic`: modelos Claude, con el SDK oficial."""

from dataclasses import dataclass, field
from typing import Any, Final, cast

import anthropic
from anthropic.types import (
    CacheControlEphemeralParam,
    MessageParam,
    OutputConfigParam,
    ToolParam,
    ToolResultBlockParam,
)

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

NAME: Final = "anthropic"
_STOPS: Final = {
    "end_turn": "done",
    "tool_use": "tools",
    "max_tokens": "truncated",
    "model_context_window_exceeded": "truncated",
    "refusal": "refused",
}
_NO_CREDENTIALS: Final = (
    "falta la credencial del modelo: ejecutá `ant auth login` o definí la variable "
    "de entorno ANTHROPIC_API_KEY"
)


def _message(message: Message) -> MessageParam:
    if isinstance(message, UserMessage):
        texts = [p.render() if isinstance(p, Untrusted) else p for p in message.parts]
        return {"role": "user", "content": [{"type": "text", "text": text} for text in texts]}
    if isinstance(message, ToolResults):
        results: list[ToolResultBlockParam] = [
            {
                "type": "tool_result",
                "tool_use_id": result.call_id,
                "content": result.output.render(),
                "is_error": result.failed,
            }
            for result in message.results
        ]
        return {"role": "user", "content": results}
    if message.provider == NAME:
        # Incluye el razonamiento firmado: el modelo lo rechaza si vuelve modificado.
        return {"role": "assistant", "content": cast(Any, list(message.native))}
    content: list[Any] = [{"type": "text", "text": message.text}] if message.text else []
    content += [
        {"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.arguments)}
        for call in message.tool_calls
    ]
    return {"role": "assistant", "content": content}


def _client() -> anthropic.Anthropic:
    client = anthropic.Anthropic()
    # El SDK las usa tal cual: un salto de línea al final alcanza para que las rechacen.
    client.api_key = client.api_key and client.api_key.strip()
    client.auth_token = client.auth_token and client.auth_token.strip()
    return client


def _key(client: anthropic.Anthropic) -> tuple[str, str]:
    """Variable y clave en uso; vacías con `ant auth login`. Falla si está mal pegada."""
    if client.api_key is not None:
        variable, raw = "ANTHROPIC_API_KEY", client.api_key
    elif client.auth_token is not None:
        variable, raw = "ANTHROPIC_AUTH_TOKEN", client.auth_token
    else:
        return "", ""
    key = clean_key(raw, variable)
    if not key:
        raise ModelError(_NO_CREDENTIALS)
    return variable, key


def _explain(exc: anthropic.AnthropicError, client: anthropic.Anthropic) -> str:
    match exc:
        case anthropic.AuthenticationError():
            variable, key = _key(client)
            if key:
                return rejected_key(NAME, variable, key)
            return "tu sesión de Anthropic no es válida o venció: ejecutá `ant auth login`"
        case anthropic.APIStatusError() if out_of_funds(exc.status_code, exc.message):
            return f"{no_funds(NAME)}: {exc.message}"
        case anthropic.PermissionDeniedError():
            return f"la credencial no tiene permiso para usar este modelo: {exc.message}"
        case anthropic.NotFoundError():
            return f"el modelo no existe o no está disponible para tu cuenta: {exc.message}"
        case anthropic.RateLimitError():
            return "se alcanzó el límite de uso de tu cuenta del proveedor: probá más tarde"
        case anthropic.APIStatusError() if exc.status_code >= 500:
            return f"el proveedor tiene problemas (error {exc.status_code}): probá más tarde"
        case anthropic.APIStatusError():
            return f"el proveedor rechazó el pedido: {exc.message}"
        case anthropic.APIConnectionError():
            return "no hay conexión con el proveedor del modelo"
        case _:
            return f"falló la llamada al modelo: {exc}"


@dataclass(frozen=True)
class _Parameters:
    messages: list[MessageParam]
    tools: list[ToolParam] | anthropic.Omit
    cache_control: CacheControlEphemeralParam | anthropic.Omit
    output_config: OutputConfigParam | anthropic.Omit


def _parameters(request: ModelRequest) -> _Parameters:
    tools: list[ToolParam] = [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": dict(tool.parameters),
            "strict": True,
        }
        for tool in request.tools
    ]
    return _Parameters(
        messages=[_message(message) for message in request.messages],
        tools=tools or anthropic.omit,
        cache_control={"type": "ephemeral"} if request.cache else anthropic.omit,
        output_config={"effort": request.effort} if request.effort else anthropic.omit,
    )


def _usage(usage: anthropic.types.Usage) -> Usage:
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cache_write_tokens=usage.cache_creation_input_tokens or 0,
    )


def _reply(message: anthropic.types.Message) -> Reply:
    stop = _STOPS.get(message.stop_reason or "")
    usage = _usage(message.usage)
    if stop is None:
        raise UnusableReply(f"el modelo se detuvo por `{message.stop_reason}`", usage)
    return Reply(
        text="".join(block.text for block in message.content if block.type == "text"),
        tool_calls=tuple(
            ToolCall(block.id, block.name, dict(block.input))
            for block in message.content
            if block.type == "tool_use"
        ),
        usage=usage,
        stop=cast(Any, stop),
        provider=NAME,
        native=tuple(
            {k: v for k, v in block.to_dict().items() if k != "parsed_output"}
            for block in message.content
        ),
    )


@dataclass(frozen=True)
class ClaudeProvider:
    """Toma la credencial del entorno. Nunca pasa por la configuración ni por el sandbox."""

    client: anthropic.Anthropic = field(default_factory=_client)

    def check(self, model: str) -> None:
        # Contar tokens es gratis y exige una credencial válida y acceso al modelo.
        hello = (UserMessage(("Hola",)),)
        self.count_tokens(ModelRequest(model, "", hello, (), 1, None, cache=False))

    def count_tokens(self, request: ModelRequest) -> int:
        _key(self.client)
        parameters = _parameters(request)
        try:
            count = self.client.messages.count_tokens(
                model=request.model,
                system=request.system,
                messages=parameters.messages,
                tools=parameters.tools,
                cache_control=parameters.cache_control,
                output_config=parameters.output_config,
            )
        except TypeError as exc:
            # Así avisa el SDK que no encontró ninguna credencial.
            if "authentication" in str(exc):
                raise ModelError(_NO_CREDENTIALS) from exc
            raise
        except anthropic.AnthropicError as exc:
            raise ModelError(_explain(exc, self.client)) from exc
        return count.input_tokens

    def complete(self, request: ModelRequest, on_wait: OnWait = ignore_wait) -> Reply:
        """El SDK reintenta por su cuenta, pocas veces, y no avisa: `on_wait` no se usa."""
        _key(self.client)
        parameters = _parameters(request)
        started: Usage | None = None
        try:
            with self.client.messages.stream(
                model=request.model,
                max_tokens=request.max_output_tokens,
                system=request.system,
                messages=parameters.messages,
                tools=parameters.tools,
                cache_control=parameters.cache_control,
                output_config=parameters.output_config,
            ) as stream:
                for event in stream:
                    if event.type == "message_start":
                        started = _usage(event.message.usage)
                message = stream.get_final_message()
        except (anthropic.AnthropicError, KeyboardInterrupt) as exc:
            reason = "la cancelaste"
            if isinstance(exc, anthropic.AnthropicError):
                reason = _explain(exc, self.client)
            raise ModelInterrupted(
                f"se interrumpió la llamada al modelo: {reason}",
                # No se sabe cuánto llegó a escribir: se cuenta el máximo.
                started
                and Usage(
                    started.input_tokens,
                    request.max_output_tokens,
                    started.cache_read_tokens,
                    started.cache_write_tokens,
                ),
            ) from exc
        return _reply(message)
