"""Autoriza cada llamada antes de hacerla y registra su costo después."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from fragua.budget.entries import BudgetEntry, BudgetLedger
from fragua.budget.policy import (
    LEVEL_NAMES,
    Action,
    BudgetDecision,
    LevelStatus,
    Scope,
    evaluate,
    model_cost,
)
from fragua.config.loader import FraguaConfig
from fragua.config.models import ModelEntry
from fragua.errors import FraguaError
from fragua.modes.guard import Effect, EffectKind, WriteGuard
from fragua.modes.kill_switch import KillSwitchActive
from fragua.obs.trace import RunContext

NEEDS_DECISION = "needs-human-decision"


class BudgetExceeded(FraguaError):
    def __init__(self, decision: BudgetDecision) -> None:
        self.blocking = decision.at(Action.PAUSE)
        detail = ", ".join(
            f"{LEVEL_NAMES[s.level]} ({s.spent}/{s.limit} USD)" for s in self.blocking
        )
        super().__init__(f"presupuesto agotado: {detail}")


class Notifier(Protocol):
    def notify(self, message: str) -> None: ...


class PauseHandler(Protocol):
    def pause(self, run: RunContext, reason: str) -> None: ...


class Escalator(Protocol):
    def add_label(self, repo: str, issue: int, label: str) -> None: ...


@dataclass(frozen=True)
class CheckpointAndEscalate:
    """Guarda el trabajo y escala el issue. La label es un efecto externo: pasa por el guard."""

    checkpoint: Callable[[RunContext], None]
    write_guard: WriteGuard
    escalator: Escalator

    def pause(self, run: RunContext, reason: str) -> None:
        self.checkpoint(run)
        if run.repo is None or run.issue is None:
            return
        repo, issue = run.repo, run.issue
        effect = Effect(
            kind=EffectKind.LABEL,
            repo=repo,
            summary=f"{NEEDS_DECISION} en #{issue}",
            artifact=f"{repo}#{issue}: agregar label `{NEEDS_DECISION}`\n\n{reason}\n",
        )
        try:
            self.write_guard.execute(
                run, effect, lambda: self.escalator.add_label(repo, issue, NEEDS_DECISION)
            )
        except KillSwitchActive:
            return  # El guard ya registró el rechazo y el checkpoint está guardado.


@dataclass(frozen=True)
class WarningLog:
    """Recuerda qué avisos ya se dieron, también entre reinicios."""

    root: Path

    def first_time(self, key: dict[str, str]) -> bool:
        line = json.dumps(key, sort_keys=True)
        path = self.root / f"{key['date']}.jsonl"
        if path.exists() and line in path.read_text(encoding="utf-8").splitlines():
            return False
        self.root.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return True


@dataclass(frozen=True)
class BudgetGuard:
    config: FraguaConfig
    ledger: BudgetLedger
    warnings: WarningLog
    notifier: Notifier
    pauser: PauseHandler

    def authorize_model_call(
        self, run: RunContext, model: str, input_tokens: int, max_output_tokens: int
    ) -> None:
        """Se llama antes de cada llamada, con el máximo de tokens que podría consumir."""
        decision = self._evaluate(run, self.worst_cost(model, input_tokens, max_output_tokens))
        if decision.action is Action.PAUSE:
            error = BudgetExceeded(decision)
            run.emit("budget_paused", {"levels": [s.level.value for s in error.blocking]})
            self.pauser.pause(run, str(error))
            raise error

    def worst_cost(self, model: str, input_tokens: int, max_output_tokens: int) -> Decimal:
        prices = self._prices(model)
        # Todavía no se sabe qué parte irá a caché, y escribirla cuesta más que la entrada común.
        input_price = max(prices.input_usd_per_mtok, prices.cache_write_usd_per_mtok or Decimal(0))
        return model_cost(input_tokens, max_output_tokens, input_price, prices.output_usd_per_mtok)

    def record_model_call(
        self,
        run: RunContext,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> BudgetEntry:
        """`input_tokens` no incluye los de caché, que tienen su propio precio."""
        prices = self._prices(model)
        # Sin precio de caché declarado, se cobra como entrada común.
        read_price, write_price = prices.cache_read_usd_per_mtok, prices.cache_write_usd_per_mtok
        if read_price is None or write_price is None:
            read_price = write_price = prices.input_usd_per_mtok
        cost = model_cost(
            input_tokens, output_tokens, prices.input_usd_per_mtok, prices.output_usd_per_mtok
        ) + model_cost(cache_read_tokens, cache_write_tokens, read_price, write_price)
        entry = BudgetEntry(
            ts=run.clock(),
            kind="model",
            repo=_repo(run),
            issue=run.issue,
            instance_id=run.instance_id,
            run_id=run.run_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            input_usd_per_mtok=prices.input_usd_per_mtok,
            output_usd_per_mtok=prices.output_usd_per_mtok,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            cache_read_usd_per_mtok=read_price,
            cache_write_usd_per_mtok=write_price,
            cost_usd=cost,
        )
        self._record(run, entry, "model_call")
        return entry

    def record_compute(self, run: RunContext, cost_usd: Decimal) -> BudgetEntry:
        entry = BudgetEntry(
            ts=run.clock(),
            kind="compute",
            repo=_repo(run),
            issue=run.issue,
            instance_id=run.instance_id,
            run_id=run.run_id,
            cost_usd=cost_usd,
        )
        self._record(run, entry, "compute")
        return entry

    def _record(self, run: RunContext, entry: BudgetEntry, event: str) -> None:
        self.ledger.append(entry)
        run.emit(
            event,
            {
                "cache_read_tokens": entry.cache_read_tokens,
                "cache_write_tokens": entry.cache_write_tokens,
            },
            model=entry.model,
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cost_usd=entry.cost_usd,
        )
        for status in self._evaluate(run).levels:
            # Un gasto que salta del 70 al 100 % también tiene que avisar.
            if status.action is not Action.ALLOW:
                self._warn_once(run, status)

    def _warn_once(self, run: RunContext, status: LevelStatus) -> None:
        zone = ZoneInfo(self.config.policies.budget.timezone)
        date = run.clock().astimezone(zone).date().isoformat()
        if self.warnings.first_time({"date": date, "level": status.level, "key": status.key}):
            name = LEVEL_NAMES[status.level]
            message = f"Presupuesto {name} de {status.key}: {status.spent} de {status.limit} USD"
            run.emit("budget_warning", {"level": status.level.value, "key": status.key})
            self.notifier.notify(message)

    def _evaluate(self, run: RunContext, next_cost: Decimal = Decimal(0)) -> BudgetDecision:
        repo = self.config.repo(_repo(run))
        scope = Scope(repo.name, run.instance_id, run.issue)
        return evaluate(
            self.ledger.entries(),
            self.config.policies.budget,
            repo,
            scope,
            run.clock(),
            next_cost,
        )

    def _prices(self, model: str) -> ModelEntry:
        entry = self.config.routing.models.get(model)
        if entry is None:
            raise FraguaError(f"el modelo `{model}` no tiene precio en routing_rules.yaml")
        return entry


def _repo(run: RunContext) -> str:
    if run.repo is None:
        raise FraguaError("una corrida con gasto necesita un repo al que imputarlo")
    return run.repo
