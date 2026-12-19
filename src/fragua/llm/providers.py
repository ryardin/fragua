"""Proveedores disponibles: los incluidos más los que declare la configuración."""

from collections.abc import Mapping

from fragua.config.models import Endpoint, RoutingRulesFile
from fragua.llm.claude import NAME, ClaudeProvider
from fragua.llm.compatible import PRESETS, CompatibleProvider
from fragua.llm.messages import ModelProvider
from fragua.llm.router import provider_for, route_for


def endpoints(rules: RoutingRulesFile) -> Mapping[str, Endpoint]:
    return {**PRESETS, **rules.providers}


def build_providers(rules: RoutingRulesFile) -> Mapping[str, ModelProvider]:
    compatible = {name: CompatibleProvider(name, item) for name, item in endpoints(rules).items()}
    return {**compatible, NAME: ClaudeProvider()}


def check_role(rules: RoutingRulesFile, providers: Mapping[str, ModelProvider], role: str) -> str:
    """Comprueba sin gastar la credencial y el modelo de un rol. Devuelve `proveedor/modelo`."""
    route, entry = route_for(rules, role)
    provider_for(providers, entry).check(route.model)
    return f"{entry.provider}/{route.model}"
