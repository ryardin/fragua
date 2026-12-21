"""Reglas de presupuesto: puras y deterministas."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from fragua.budget.entries import BudgetEntry
from fragua.config.models import BudgetPolicy, Cap, Period, RepoEntry


class Level(StrEnum):
    ISSUE = "issue"
    DAY = "day"
    REPO = "repo"
    INSTANCE = "instance"
    GLOBAL = "global"


LEVEL_NAMES: Final = {
    Level.ISSUE: "issue",
    Level.DAY: "día",
    Level.REPO: "repo",
    Level.INSTANCE: "instancia",
    Level.GLOBAL: "global",
}
"""Cómo se muestra cada nivel. En la configuración se llaman como en `Level`."""


class Action(StrEnum):
    ALLOW = "allow"
    WARN = "warn"
    PAUSE = "pause"


@dataclass(frozen=True)
class Scope:
    repo: str
    instance_id: str
    issue: int | None = None


@dataclass(frozen=True)
class LevelStatus:
    level: Level
    key: str
    spent: Decimal
    limit: Decimal
    action: Action

    @property
    def remaining(self) -> Decimal:
        return max(self.limit - self.spent, Decimal(0))


@dataclass(frozen=True)
class BudgetDecision:
    levels: tuple[LevelStatus, ...]

    @property
    def action(self) -> Action:
        actions = {status.action for status in self.levels}
        if Action.PAUSE in actions:
            return Action.PAUSE
        return Action.WARN if Action.WARN in actions else Action.ALLOW

    def at(self, action: Action) -> tuple[LevelStatus, ...]:
        return tuple(status for status in self.levels if status.action is action)


def model_cost(
    input_tokens: int, output_tokens: int, input_price: Decimal, output_price: Decimal
) -> Decimal:
    """Costo en USD con precios por millón de tokens."""
    return (input_tokens * input_price + output_tokens * output_price) / Decimal(1_000_000)


def caps_for(policy: BudgetPolicy, repo: RepoEntry) -> dict[Level, Cap]:
    day = policy.day.limit_usd if repo.daily_budget_usd is None else repo.daily_budget_usd
    return {
        Level.ISSUE: policy.issue,
        Level.DAY: Cap(limit_usd=day, period=Period.DAILY),
        Level.REPO: policy.repo,
        Level.INSTANCE: policy.instance,
        Level.GLOBAL: policy.global_,
    }


def _in_level(entry: BudgetEntry, level: Level, scope: Scope) -> bool:
    same_repo = entry.repo.lower() == scope.repo.lower()
    match level:
        case Level.ISSUE:
            return same_repo and entry.issue == scope.issue
        case Level.DAY | Level.REPO:
            return same_repo
        case Level.INSTANCE:
            return entry.instance_id == scope.instance_id
        case Level.GLOBAL:
            return True


def _in_period(at: datetime, period: Period, now: datetime, zone: ZoneInfo) -> bool:
    local, today = at.astimezone(zone).date(), now.astimezone(zone).date()
    match period:
        case Period.TOTAL:
            return True
        case Period.DAILY:
            return local == today
        case Period.MONTHLY:
            return (local.year, local.month) == (today.year, today.month)


def _key(level: Level, scope: Scope) -> str:
    match level:
        case Level.ISSUE:
            return f"{scope.repo}#{scope.issue}"
        case Level.DAY | Level.REPO:
            return scope.repo
        case Level.INSTANCE:
            return scope.instance_id
        case Level.GLOBAL:
            return "global"


def evaluate(
    entries: Iterable[BudgetEntry],
    policy: BudgetPolicy,
    repo: RepoEntry,
    scope: Scope,
    now: datetime,
    next_cost: Decimal = Decimal(0),
) -> BudgetDecision:
    """Estado de cada nivel. `next_cost` es el costo máximo estimado de la próxima llamada."""
    ledger = tuple(entries)
    zone = ZoneInfo(policy.timezone)
    levels: list[LevelStatus] = []
    for level, cap in caps_for(policy, repo).items():
        if level is Level.ISSUE and scope.issue is None:
            continue
        spent = sum(
            (
                entry.cost_usd
                for entry in ledger
                if _in_level(entry, level, scope) and _in_period(entry.ts, cap.period, now, zone)
            ),
            Decimal(0),
        )
        if spent >= cap.limit_usd or spent + next_cost > cap.limit_usd:
            action = Action.PAUSE
        elif spent >= cap.limit_usd * policy.warn_ratio:
            action = Action.WARN
        else:
            action = Action.ALLOW
        levels.append(LevelStatus(level, _key(level, scope), spent, cap.limit_usd, action))
    return BudgetDecision(tuple(levels))
