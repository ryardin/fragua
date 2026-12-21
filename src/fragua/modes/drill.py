"""Simulacro mensual del kill switch."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from fragua.errors import FraguaError
from fragua.jsonl import CorruptLine, append_line, read_lines
from fragua.modes.kill_switch import KillSwitch, LocalOverride
from fragua.schema import SchemaVersionError, check_schema_version

MAX_SECONDS = 10


class DrillResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = 1
    at: AwareDatetime
    passed: bool
    seconds: float
    detail: str


@dataclass(frozen=True)
class DrillLog:
    path: Path

    def append(self, result: DrillResult) -> None:
        append_line(self.path, result.model_dump_json())

    def last_success(self) -> datetime | None:
        """Una línea ilegible no cuenta como simulacro exitoso."""
        latest: datetime | None = None
        for location, item in read_lines(self.path):
            if isinstance(item, CorruptLine):
                continue
            try:
                check_schema_version(item, kind="drill", location=location)
                result = DrillResult.model_validate(item)
            except (SchemaVersionError, ValidationError):
                continue
            if result.passed and (latest is None or result.at > latest):
                latest = result.at
        return latest


def run_drill(
    override: LocalOverride,
    kill_switch: KillSwitch,
    log: DrillLog,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
) -> DrillResult:
    """Activa el freno real, comprueba que bloquea, lo quita y registra el resultado."""
    if (reason := kill_switch.active_reason()) is not None:
        raise FraguaError(f"no se hace un simulacro con el kill switch activo: {reason}")
    started = monotonic()
    token = override.engage("simulacro", clock())
    try:
        blocked = kill_switch.active_reason() is not None
        seconds = monotonic() - started
    finally:
        # Si alguien lo activó de verdad durante el simulacro, se respeta esa activación.
        released = override.release(only_token=token)
    restored = released and kill_switch.active_reason() is None
    problems = [
        text
        for failed, text in (
            (not blocked, "el freno no bloqueó"),
            (seconds >= MAX_SECONDS, f"tardó {seconds:.1f} s"),
            (not restored, "el kill switch quedó activo"),
        )
        if failed
    ]
    result = DrillResult(
        at=clock(), passed=not problems, seconds=seconds, detail="; ".join(problems) or "ok"
    )
    log.append(result)
    return result


def overdue_notice(last_success: datetime | None, now: datetime, max_age_days: int) -> str | None:
    if last_success is None:
        return (
            "Simulacro del kill switch pendiente: nunca se hizo con éxito. "
            "Hacelo con `fragua mode drill`."
        )
    if now - last_success > timedelta(days=max_age_days):
        days = (now - last_success).days
        return (
            f"Simulacro del kill switch vencido: el último exitoso fue hace {days} días. "
            "Hacelo con `fragua mode drill`."
        )
    return None
