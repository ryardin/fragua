"""Asientos de gasto y su libro append-only."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from fragua.config.models import RepoName, Usd
from fragua.errors import FraguaError
from fragua.jsonl import CorruptLine, append_line, read_lines
from fragua.obs.events import Identifier
from fragua.obs.trace import CrossPartitionWrite
from fragua.schema import check_schema_version


class LedgerError(FraguaError):
    pass


class BudgetEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = 1
    ts: AwareDatetime
    kind: Literal["model", "compute"]
    repo: RepoName
    issue: int | None
    instance_id: Identifier
    run_id: Identifier
    model: str | None = None
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    input_usd_per_mtok: Usd = Decimal(0)
    output_usd_per_mtok: Usd = Decimal(0)
    cache_read_tokens: Annotated[int, Field(ge=0)] = 0
    cache_write_tokens: Annotated[int, Field(ge=0)] = 0
    cache_read_usd_per_mtok: Usd = Decimal(0)
    cache_write_usd_per_mtok: Usd = Decimal(0)
    cost_usd: Usd


class BudgetLedger(Protocol):
    def append(self, entry: BudgetEntry) -> None: ...
    def entries(self) -> Sequence[BudgetEntry]: ...


@dataclass(frozen=True)
class JsonlBudgetLedger:
    """Un archivo por instancia; la lectura es global."""

    root: Path
    instance_id: str

    def append(self, entry: BudgetEntry) -> None:
        if entry.instance_id != self.instance_id:
            raise CrossPartitionWrite(
                f"la instancia `{self.instance_id}` no puede escribir en `{entry.instance_id}`"
            )
        append_line(self.root / f"{self.instance_id}.jsonl", entry.model_dump_json())

    def entries(self) -> Sequence[BudgetEntry]:
        """Un asiento ilegible es un error: ignorarlo subestimaría el gasto."""
        result: list[BudgetEntry] = []
        for path in sorted(self.root.glob("*.jsonl")):
            for location, item in read_lines(path):
                if isinstance(item, CorruptLine):
                    raise LedgerError(str(item))
                check_schema_version(item, kind="budget_entry", location=location)
                try:
                    result.append(BudgetEntry.model_validate(item))
                except ValidationError as exc:
                    raise LedgerError(f"{location}: asiento inválido") from exc
        return result
