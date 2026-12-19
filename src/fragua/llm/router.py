"""Única puerta hacia los modelos: elige según el rol y controla el gasto antes de cada llamada."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from fragua.budget.guard import BudgetGuard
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
    Usage,
    UserMessage,
)
from fragua.llm.untrusted import NOTICE, Untrusted
from fragua.obs.trace import RunContext


class RoutingError(ModelError):
    pass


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
    budget: BudgetGuard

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
        try:
            reply = provider.complete(request)
        except ModelInterrupted as exc:
            if exc.usage:
                self._record(run, route.model, exc.usage)
            raise
        self._record(run, route.model, reply.usage)
        if reply.stop == "refused":
            raise ModelError(f"{route.model} se negó a responder por sus reglas de seguridad")
        if reply.stop == "truncated":
            # Puede traer pedidos de herramientas a medio escribir: no se usa nada.
            raise ModelError(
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
