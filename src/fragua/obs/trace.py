"""Trazas append-only particionadas por `instance_id`, con lectura global."""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol, cast

from pydantic import JsonValue

from fragua.errors import FraguaError
from fragua.jsonl import CorruptLine, append_line, read_lines
from fragua.obs.events import TRACE_SCHEMA_VERSION, InvalidTraceEvent, TraceEvent, parse_event
from fragua.obs.redact import redact
from fragua.schema import SchemaVersionError, UnsupportedSchemaVersion, check_schema_version


class CrossPartitionWrite(FraguaError):
    pass


class TraceSink(Protocol):
    def emit(self, fields: Mapping[str, object]) -> TraceEvent: ...


@dataclass(frozen=True)
class JsonlTraceSink:
    """Escribe en `<root>/<instance_id>/<owner__repo>/<run_id>.jsonl`."""

    root: Path
    instance_id: str

    def emit(self, fields: Mapping[str, object]) -> TraceEvent:
        event = parse_event(fields)
        if event.instance_id != self.instance_id:
            raise CrossPartitionWrite(
                f"la instancia `{self.instance_id}` no puede escribir en `{event.instance_id}`"
            )
        clean, kinds = redact(event.model_dump(mode="json"))
        if not isinstance(clean, dict):
            raise InvalidTraceEvent("el evento no es un objeto")
        clean_event = parse_event(cast(dict[str, object], clean))
        path = self._path(clean_event)
        append_line(path, clean_event.model_dump_json())
        if kinds:
            notice = clean_event.model_copy(
                update={
                    "event": "secret_redacted",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": Decimal(0),
                    "data": {"kinds": sorted(set(kinds)), "in_event": clean_event.event},
                }
            )
            append_line(path, notice.model_dump_json())
        return clean_event

    def _path(self, event: TraceEvent) -> Path:
        repo = event.repo.replace("/", "__") if event.repo else "_sf"
        return self.root / event.instance_id / repo / f"{event.run_id}.jsonl"


@dataclass(frozen=True)
class RunContext:
    """Identidad de una corrida: completa los campos comunes de cada evento."""

    sink: TraceSink
    clock: Callable[[], datetime]
    instance_id: str
    config_sha: str
    run_id: str
    role: str
    repo: str | None = None
    issue: int | None = None

    def emit(
        self,
        event: str,
        data: Mapping[str, JsonValue] | None = None,
        *,
        model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: Decimal = Decimal(0),
    ) -> TraceEvent:
        return self.sink.emit(
            {
                "schema_version": TRACE_SCHEMA_VERSION,
                "ts": self.clock(),
                "event": event,
                "run_id": self.run_id,
                "instance_id": self.instance_id,
                "repo": self.repo,
                "issue": self.issue,
                "config_sha": self.config_sha,
                "role": self.role,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "data": dict(data or {}),
            }
        )


type ProblemReporter = Callable[[str, str], None]
"""Recibe `(tipo de evento, ubicación)` por cada dato descartado."""


def read_traces(root: Path, report: ProblemReporter) -> Iterator[TraceEvent]:
    """Eventos de todas las particiones. Lo ilegible se descarta y se reporta, no se interpreta."""
    for path in sorted(root.glob("*/*/*.jsonl")):
        for location, item in read_lines(path):
            if isinstance(item, CorruptLine):
                report("corrupt_trace_line", location)
                continue
            try:
                check_schema_version(item, kind="trace_event", location=location)
                yield parse_event(item)
            except UnsupportedSchemaVersion:
                report("unsupported_schema_version", location)
            except (SchemaVersionError, InvalidTraceEvent):
                report("invalid_trace_event", location)
