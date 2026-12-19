"""Única puerta hacia los modelos: elige según el rol y controla el gasto antes de cada llamada."""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from fragua.config.models import ModelEntry, RoleRoute, RoutingRulesFile
from fragua.llm.messages import (
    Message,
    ModelError,
    ModelInterrupted,
    ModelProvider,
    ModelRequest,
    Reply,
    Tool,
    ToolResults,
    UnusableReply,
    Usage,
    UserMessage,
)
from fragua.llm.untrusted import NOTICE, Untrusted
from fragua.obs.trace import RunContext


class RoutingError(ModelError):
    pass


class CallBudget(Protocol):
    def authorize_model_call(
        self, run: RunContext, model: str, input_tokens: int, max_output_tokens: int
    ) -> None:
        """Lanza un error si la llamada podría superar un límite."""
        ...

    def record_model_call(
        self,
        run: RunContext,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> object: ...


def route_for(rules: RoutingRulesFile, role: str) -> tuple[RoleRoute, ModelEntry]:
    route = rules.roles.get(role)
    if route is None:
        raise RoutingError(f"el rol `{role}` no tiene un modelo asignado en routing_rules.yaml")
    return route, rules.models[route.model]


def provider_for(providers: Mapping[str, ModelProvider], entry: ModelEntry) -> ModelProvider:
    provider = providers.get(entry.provider)
    if provider is None:
        known = ", ".join(sorted(providers))
        raise RoutingError(f"proveedor desconocido: `{entry.provider}`. Disponibles: {known}")
    return provider


@dataclass(frozen=True)
class ModelRouter:
    rules: RoutingRulesFile
    providers: Mapping[str, ModelProvider]
    budget: CallBudget

    def call(
        self, run: RunContext, system: str, messages: Sequence[Message], tools: Sequence[Tool] = ()
    ) -> Reply:
        """Llama al modelo del rol de la corrida.

        `messages` solo puede crecer entre llamadas: cambiar lo ya enviado invalida el
        razonamiento previo del modelo y la caché.
        """
        route, entry = route_for(self.rules, run.role)
        provider = provider_for(self.providers, entry)
        _report_suspicions(run, messages)
        request = ModelRequest(
            model=route.model,
            system=f"{system}\n\n{NOTICE}",
            messages=messages,
            tools=tools,
            max_output_tokens=route.max_output_tokens,
            effort=route.effort,
            cache=entry.cache_write_usd_per_mtok is not None,
        )
        tokens = provider.count_tokens(request)
        self.budget.authorize_model_call(run, route.model, tokens, route.max_output_tokens)
        waited = 0.0

        def on_wait(seconds: float, reason: str) -> None:
            nonlocal waited
            waited += seconds
            run.emit("model_wait", {"seconds": seconds, "reason": reason}, model=route.model)

        started = time.monotonic()
        try:
            reply = provider.complete(request, on_wait)
        except ModelInterrupted as exc:
            if exc.usage:
                self._record(run, route.model, exc.usage)
            raise
        answered = round(time.monotonic() - started - waited, 1)
        run.emit("model_answered", {"seconds": answered, "waited": waited}, model=route.model)
        self._record(run, route.model, reply.usage)
        if reply.stop == "refused":
            raise UnusableReply(f"{route.model} se negó a responder por sus reglas de seguridad")
        if reply.stop == "truncated":
            # Puede traer pedidos de herramientas a medio escribir: no se usa nada.
            raise UnusableReply(
                f"la respuesta de {route.model} superó el límite de {route.max_output_tokens} "
                "tokens (`max_output_tokens` en routing_rules.yaml) o el contexto del modelo"
            )
        return reply

    def _record(self, run: RunContext, model: str, usage: Usage) -> None:
        self.budget.record_model_call(
            run,
            model,
            usage.input_tokens,
            usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
        )


def _report_suspicions(run: RunContext, messages: Sequence[Message]) -> None:
    """Revisa solo lo agregado desde la última respuesta, para no repetir avisos."""
    for message in reversed(messages):
        if isinstance(message, Reply):
            return
        for text in _untrusted(message):
            if kinds := text.suspicions():
                run.emit("injection_suspected", {"origin": text.origin, "kinds": list(kinds)})


def _untrusted(message: UserMessage | ToolResults) -> list[Untrusted]:
    if isinstance(message, ToolResults):
        return [result.output for result in message.results]
    return [part for part in message.parts if isinstance(part, Untrusted)]
