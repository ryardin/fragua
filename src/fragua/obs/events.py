"""Esquema de los eventos de traza."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, ValidationError

from fragua.config.models import RepoName
from fragua.errors import FraguaError

# Forman parte de rutas: sin separadores y sin empezar con punto.
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$")]
TRACE_SCHEMA_VERSION = 1


class InvalidTraceEvent(FraguaError):
    pass


class TraceEvent(BaseModel):
    """Los campos que no aplican se declaran `None` a propósito; nunca se omiten."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int
    ts: AwareDatetime
    event: str
    run_id: Identifier
    instance_id: Identifier
    repo: RepoName | None
    issue: int | None
    config_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    role: str
    model: str | None
    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]
    cost_usd: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
    data: dict[str, JsonValue]


def parse_event(fields: Mapping[str, object]) -> TraceEvent:
    try:
        return TraceEvent.model_validate(fields)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()
        )
        raise InvalidTraceEvent(f"evento de traza inválido: {detail}") from exc
