"""Esquemas de los archivos de `fragua-config`."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from fragua.stacks import StackName

RepoName = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")]
GitHubLogin = Annotated[str, Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")]
Usd = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Mode(StrEnum):
    PROPOSALS_ONLY = "solo-propuestas"
    NORMAL = "normal"


class RepoEntry(StrictModel):
    name: RepoName
    stack: StackName
    test_command: Annotated[str, Field(min_length=1)] | None = None
    """Cómo se prueba el repo. Corre en una shell de Linux, dentro del sandbox."""
    base_branch: str = "main"
    mode: Mode = Mode.PROPOSALS_ONLY
    max_parallel_issues: Annotated[int, Field(ge=1)] = 1
    daily_budget_usd: Usd | None = None
    allowed_users: tuple[GitHubLogin, ...] = ()
    """Quiénes pueden marcar issues para que Fragua los trabaje. Sin nadie, no toma ninguno."""
    min_diff_coverage: Annotated[int, Field(ge=0, le=100)] | None = None
    """Por ciento de las líneas cambiadas que tienen que correr los tests. Sin él, el global."""

    def allows(self, login: str) -> bool:
        # GitHub no distingue mayúsculas en los nombres de usuario.
        return login.lower() in {user.lower() for user in self.allowed_users}


class ReposFile(StrictModel):
    schema_version: int
    repos: tuple[RepoEntry, ...]

    @field_validator("repos")
    @classmethod
    def _unique_names(cls, repos: tuple[RepoEntry, ...]) -> tuple[RepoEntry, ...]:
        # GitHub no distingue mayúsculas en owner/repo.
        names = [repo.name.lower() for repo in repos]
        if duplicated := {name for name in names if names.count(name) > 1}:
            raise ValueError(f"repos duplicados: {sorted(duplicated)}")
        return repos


class Period(StrEnum):
    TOTAL = "total"
    DAILY = "daily"
    MONTHLY = "monthly"


class Cap(StrictModel):
    limit_usd: Usd
    period: Period


class DailyCap(StrictModel):
    limit_usd: Usd
    period: Literal[Period.DAILY] = Period.DAILY


class BudgetPolicy(StrictModel):
    """Caps en cascada. `day` es el gasto diario de cada repo; `repo`, el de su período."""

    timezone: str
    warn_ratio: Annotated[Decimal, Field(gt=0, lt=1)] = Decimal("0.8")
    issue: Cap
    day: DailyCap
    repo: Cap
    instance: Cap
    global_: Annotated[Cap, Field(alias="global")]

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"zona horaria desconocida: {value}") from exc
        return value


class EvalMargins(StrictModel):
    """Cuánto puede empeorar cada KPI (en valor absoluto) sin frenar la publicación."""

    golden_resolution_rate: Ratio
    intake_rounds: Ratio
    intake_scope_equivalence: Ratio
    intake_unsupported_claims: Ratio
    reviewer_detection_rate: Ratio
    reviewer_false_positive_rate: Ratio


class EvalPolicy(StrictModel):
    repeat: Annotated[int, Field(ge=1)] = 3
    margins: EvalMargins


class CoderPolicy(StrictModel):
    max_retries: Annotated[int, Field(ge=0)] = 2
    """Correcciones después de una verificación fallida."""
    max_steps: Annotated[int, Field(ge=1)] = 60
    """Llamadas al modelo por pedido."""
    max_pr_retries: Annotated[int, Field(ge=0)] = 2
    """Correcciones de un PR abierto: cuando falla la CI o un control, o el Reviewer bloquea."""


class CheckpointPolicy(StrictModel):
    """Cuánto vale por dónde iba el trabajo de un issue que quedó a medias."""

    max_age_days: Annotated[int, Field(ge=1)] = 14
    """Más viejo que esto, se archiva y el issue empieza de nuevo."""
    max_base_commits: Annotated[int, Field(ge=1)] = 20
    """Commits nuevos de la base sobre los archivos del cambio, desde que se guardó."""
    purge_days: Annotated[int, Field(ge=1)] = 30
    archived_purge_days: Annotated[int, Field(ge=1)] = 90


class ReviewerPolicy(StrictModel):
    max_steps: Annotated[int, Field(ge=1)] = 30
    """Llamadas al modelo por revisión."""


class ControlsPolicy(StrictModel):
    """Los controles de Fragua sobre cada propuesta."""

    min_diff_coverage: Annotated[int, Field(ge=0, le=100)] = 80
    """Por ciento de las líneas de código cambiadas que tienen que correr los tests."""


class GlobalPoliciesFile(StrictModel):
    schema_version: int
    budget: BudgetPolicy
    evals: EvalPolicy
    coder: CoderPolicy = CoderPolicy()
    checkpoints: CheckpointPolicy = CheckpointPolicy()
    controls: ControlsPolicy = ControlsPolicy()
    reviewer: ReviewerPolicy = ReviewerPolicy()


class Endpoint(StrictModel):
    """Servidor compatible con la API Chat Completions de OpenAI."""

    url: str
    key_env: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = None
    """Variable de entorno con la clave: la clave en sí nunca va en la configuración."""
    output_limit: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    """Cómo se llama el límite de salida en ese servidor."""

    @model_validator(mode="after")
    def _key_is_sent_encrypted(self) -> Self:
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            raise ValueError("`url` tiene que ser una dirección http o https, sin usuario ni clave")
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if self.key_env and parts.scheme != "https" and not local:
            raise ValueError("con `key_env` la dirección tiene que ser https")
        return self


class ModelEntry(StrictModel):
    provider: str
    input_usd_per_mtok: Usd
    output_usd_per_mtok: Usd
    cache_read_usd_per_mtok: Usd | None = None
    cache_write_usd_per_mtok: Usd | None = None
    """Sin estos dos precios, el modelo se usa sin caché."""

    @model_validator(mode="after")
    def _both_cache_prices(self) -> Self:
        if (self.cache_read_usd_per_mtok is None) != (self.cache_write_usd_per_mtok is None):
            raise ValueError("los precios de lectura y escritura de caché van juntos")
        return self


class ToolName(StrEnum):
    READ = "leer"
    LIST = "listar"
    SEARCH = "buscar"
    EDIT = "editar"
    CREATE = "crear"
    DELETE = "borrar"
    EXECUTE = "ejecutar"


READ_ONLY: Final = (ToolName.READ, ToolName.LIST, ToolName.SEARCH)


class RoleRoute(StrictModel):
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    """Cuánto razona el modelo; sin definir, el valor por defecto del proveedor."""
    max_output_tokens: Annotated[int, Field(ge=1)] = 16000
    tools: tuple[ToolName, ...] = ()
    """Lo único que puede usar el agente. No cambia durante una corrida."""
    adversarial: bool = False
    """Solo para el Reviewer: revisa con el mismo modelo que el Coder, a propósito."""


class RoutingRulesFile(StrictModel):
    schema_version: int
    providers: dict[str, Endpoint] = {}
    """Se suman a los incluidos, o los reemplazan."""
    models: dict[str, ModelEntry]
    roles: dict[str, RoleRoute]

    @model_validator(mode="after")
    def _roles_use_known_models(self) -> Self:
        for role, route in self.roles.items():
            if route.model not in self.models:
                raise ValueError(f"el rol `{role}` usa un modelo sin declarar: {route.model}")
        if "anthropic" in self.providers:
            raise ValueError("`anthropic` ya viene incluido y no se puede redefinir")
        coder, reviewer = self.roles.get("coder"), self.roles.get("reviewer")
        if reviewer is not None:
            if writes := [tool.value for tool in reviewer.tools if tool not in READ_ONLY]:
                raise ValueError(f"el Reviewer solo puede leer: sacá {', '.join(writes)}")
            if coder is not None and reviewer.model == coder.model and not reviewer.adversarial:
                raise ValueError(
                    f"el Reviewer usa el mismo modelo que el Coder ({coder.model}): elegí otro o, "
                    "si es a propósito, declará `adversarial: true` en el rol `reviewer`"
                )
        return self


class ModesFile(StrictModel):
    schema_version: int
    kill_switch: bool
    drill_max_age_days: Annotated[int, Field(ge=1)] = 31
