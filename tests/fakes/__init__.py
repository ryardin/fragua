"""Fakes en memoria de los puertos de Fragua."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from fragua.budget.entries import BudgetEntry
from fragua.modes.guard import Effect
from fragua.obs.events import TraceEvent, parse_event
from fragua.obs.trace import RunContext


@dataclass
class FakeClock:
    now: datetime = datetime(2026, 1, 15, 15, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@dataclass
class MemoryTraceSink:
    events: list[TraceEvent] = field(default_factory=list[TraceEvent])

    def emit(self, fields: Mapping[str, object]) -> TraceEvent:
        event = parse_event(fields)
        self.events.append(event)
        return event

    def names(self) -> list[str]:
        return [event.event for event in self.events]


@dataclass
class MemoryLedger:
    items: list[BudgetEntry] = field(default_factory=list[BudgetEntry])

    def append(self, entry: BudgetEntry) -> None:
        self.items.append(entry)

    def entries(self) -> list[BudgetEntry]:
        return list(self.items)


@dataclass
class MemoryArtifacts:
    saved: list[Effect] = field(default_factory=list[Effect])

    def save(self, run: RunContext, effect: Effect) -> str:
        self.saved.append(effect)
        return f"memory://{run.run_id}/{len(self.saved)}"


@dataclass
class FakeSwitchSource:
    reason: str | None = None
    error: Exception | None = None

    def active_reason(self) -> str | None:
        if self.error:
            raise self.error
        return self.reason


@dataclass
class RecordingNotifier:
    messages: list[str] = field(default_factory=list[str])

    def notify(self, message: str) -> None:
        self.messages.append(message)


@dataclass
class RecordingEscalator:
    labels: list[tuple[str, int, str]] = field(default_factory=list[tuple[str, int, str]])

    def add_label(self, repo: str, issue: int, label: str) -> None:
        self.labels.append((repo, issue, label))
