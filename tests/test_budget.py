from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from fragua.budget.entries import BudgetEntry, JsonlBudgetLedger, LedgerError
from fragua.budget.guard import BudgetExceeded, BudgetGuard, CheckpointAndEscalate, WarningLog
from fragua.budget.policy import Action, Level, Scope, evaluate, model_cost
from fragua.cli.main import app
from fragua.config.loader import DirectoryTree, FraguaConfig, load_tree
from fragua.config.models import BudgetPolicy, RepoEntry
from fragua.errors import FraguaError
from fragua.modes.guard import ConfigModeStore, WriteGuard
from fragua.modes.kill_switch import KillSwitch
from fragua.obs.trace import CrossPartitionWrite, RunContext
from fragua.schema import UnsupportedSchemaVersion
from tests.conftest import TEMPLATE
from tests.fakes import (
    FakeClock,
    FakeSwitchSource,
    MemoryArtifacts,
    MemoryLedger,
    MemoryTraceSink,
    RecordingEscalator,
    RecordingNotifier,
)
from tests.helpers import make_run

NOW = datetime(2026, 1, 15, 15, 0, tzinfo=UTC)
REPO = RepoEntry(name="org/a", stack="python")
SCOPE = Scope("org/a", "central", 12)
POLICY = load_tree(DirectoryTree(TEMPLATE)).policies.budget.model_copy(
    update={"timezone": "America/Argentina/Buenos_Aires"}
)


def entry(
    cost: str | Decimal,
    *,
    repo: str = "org/a",
    issue: int | None = 12,
    instance: str = "central",
    ts: datetime = NOW,
) -> BudgetEntry:
    return BudgetEntry(
        ts=ts,
        kind="compute",
        repo=repo,
        issue=issue,
        instance_id=instance,
        run_id="run-1",
        cost_usd=Decimal(cost),
    )


def blocked(entries: list[BudgetEntry], now: datetime = NOW, next_cost: str = "0") -> set[Level]:
    decision = evaluate(entries, POLICY, REPO, SCOPE, now, Decimal(next_cost))
    return {status.level for status in decision.at(Action.PAUSE)}


@dataclass
class World:
    """`BudgetGuard` con todos sus puertos en memoria."""

    config: FraguaConfig
    root: Path
    sink: MemoryTraceSink
    clock: FakeClock
    ledger: MemoryLedger = field(default_factory=MemoryLedger)
    notifier: RecordingNotifier = field(default_factory=RecordingNotifier)
    escalator: RecordingEscalator = field(default_factory=RecordingEscalator)
    source: FakeSwitchSource = field(default_factory=FakeSwitchSource)
    checkpoints: list[str] = field(default_factory=list[str])

    def guard(self) -> BudgetGuard:
        writes = WriteGuard(
            ConfigModeStore(self.config), KillSwitch([self.source]), MemoryArtifacts()
        )
        pauser = CheckpointAndEscalate(
            lambda run: self.checkpoints.append(run.run_id), writes, self.escalator
        )
        return BudgetGuard(
            self.config, self.ledger, WarningLog(self.root / "warnings"), self.notifier, pauser
        )

    def run(self, issue: int | None = 12) -> RunContext:
        return make_run(self.sink, self.clock, issue=issue)


@pytest.fixture
def world(config: FraguaConfig, tmp_path: Path, sink: MemoryTraceSink, clock: FakeClock) -> World:
    return World(config, tmp_path, sink, clock)


@pytest.mark.scenario("BUD-001-S1")
def test_model_call_is_recorded_with_price_and_cost(world: World) -> None:
    recorded = world.guard().record_model_call(world.run(), "example-coder", 100_000, 20_000)
    assert world.ledger.items == [recorded]
    assert (recorded.input_tokens, recorded.output_tokens) == (100_000, 20_000)
    assert (recorded.input_usd_per_mtok, recorded.output_usd_per_mtok) == (3, 15)
    assert recorded.cost_usd == Decimal("0.6")
    assert (recorded.repo, recorded.issue, recorded.instance_id) == ("org/a", 12, "central")
    assert world.sink.events[0].cost_usd == Decimal("0.6")


def test_model_without_price_is_refused(world: World) -> None:
    with pytest.raises(FraguaError, match="precio"):
        world.guard().authorize_model_call(world.run(), "otro", 1, 1)


def test_cost_is_exact() -> None:
    assert model_cost(1, 1, Decimal("0.1"), Decimal("0.2")) == Decimal("0.0000003")


@pytest.mark.scenario("BUD-002-S1")
def test_global_cap_blocks_an_issue_with_budget_left() -> None:
    others = [entry("300", repo="org/z", issue=1, instance="hotfix-1")]
    assert blocked(others) == {Level.GLOBAL}


def test_each_level_counts_only_its_own_spend() -> None:
    assert blocked([entry("5")]) == {Level.ISSUE}
    assert blocked([entry("20", issue=13)]) == {Level.DAY}
    assert blocked([entry("200", issue=13, ts=NOW - timedelta(days=2), instance="x")]) == {
        Level.REPO
    }
    assert blocked([entry("200", repo="org/z")]) == {Level.INSTANCE}


amounts = st.decimals(min_value=0, max_value=400, places=2)
entries_strategy = st.lists(
    st.builds(
        entry,
        amounts,
        repo=st.sampled_from(["org/a", "org/z"]),
        issue=st.sampled_from([12, 13, None]),
        instance=st.sampled_from(["central", "hotfix-1"]),
        ts=st.sampled_from([NOW, NOW - timedelta(days=1), NOW - timedelta(days=40)]),
    ),
    max_size=8,
)


@given(entries=entries_strategy, extra=amounts, next_cost=amounts)
def test_more_spend_never_relaxes_the_decision(
    entries: list[BudgetEntry], extra: Decimal, next_cost: Decimal
) -> None:
    order = list(Action)
    before = evaluate(entries, POLICY, REPO, SCOPE, NOW, next_cost)
    after = evaluate([*entries, entry(extra)], POLICY, REPO, SCOPE, NOW, next_cost)
    assert order.index(after.action) >= order.index(before.action)


@given(entries=entries_strategy, next_cost=amounts)
def test_an_allowed_call_never_exceeds_any_cap(
    entries: list[BudgetEntry], next_cost: Decimal
) -> None:
    if evaluate(entries, POLICY, REPO, SCOPE, NOW, next_cost).action is Action.PAUSE:
        return
    after = evaluate([*entries, entry(next_cost)], POLICY, REPO, SCOPE, NOW)
    assert all(status.spent <= status.limit for status in after.levels)


@pytest.mark.scenario("BUD-003-S1")
def test_eighty_percent_warns_once_per_day_and_scope(world: World) -> None:
    run = world.run(issue=None)
    world.guard().record_compute(run, Decimal("15.99"))
    assert world.notifier.messages == []
    world.guard().record_compute(run, Decimal("0.01"))
    world.guard().record_compute(run, Decimal("0.01"))  # otra instancia del guard: no repite
    assert len(world.notifier.messages) == 1
    assert world.notifier.messages[0].startswith("Presupuesto día de org/a: 16.00 de 20")
    world.clock.advance(timedelta(days=1))
    world.guard().record_compute(run, Decimal(16))
    assert len(world.notifier.messages) == 2


@pytest.mark.scenario("BUD-003-S2")
def test_call_over_the_cap_is_not_made_and_issue_is_paused(world: World) -> None:
    world.ledger.append(entry("4.9"))
    with pytest.raises(BudgetExceeded) as caught:
        world.guard().authorize_model_call(world.run(), "example-coder", 0, 10_000)
    assert [status.level for status in caught.value.blocking] == [Level.ISSUE]
    assert str(caught.value).startswith("presupuesto agotado: issue (")
    assert len(world.ledger.items) == 1
    assert world.checkpoints == ["run-1"]
    assert world.escalator.labels == [("org/a", 12, "needs-human-decision")]
    assert "budget_paused" in world.sink.names()


def test_pause_under_kill_switch_still_saves_the_checkpoint(world: World) -> None:
    world.ledger.append(entry("5"))
    world.source.reason = "incidente"
    with pytest.raises(BudgetExceeded):
        world.guard().authorize_model_call(world.run(), "example-coder", 1, 1)
    assert world.checkpoints == ["run-1"]
    assert world.escalator.labels == []


def test_call_that_exactly_fits_is_allowed(world: World) -> None:
    world.ledger.append(entry("4.85"))
    world.guard().authorize_model_call(world.run(), "example-coder", 0, 10_000)


@pytest.mark.scenario("BUD-004-S1")
def test_daily_cap_resets_at_local_midnight() -> None:
    # Buenos Aires es UTC-3: el 15 local termina a las 03:00 UTC del 16.
    before = datetime(2026, 1, 16, 2, 59, tzinfo=UTC)
    after = datetime(2026, 1, 16, 3, 0, tzinfo=UTC)
    spend = [entry("20", issue=13)]
    assert blocked(spend, before) == {Level.DAY}
    assert blocked(spend, after) == set()
    assert blocked([*spend, entry("5")], after) == {Level.ISSUE}


def test_repo_can_override_its_daily_cap() -> None:
    repo = RepoEntry(name="org/a", stack="python", daily_budget_usd=Decimal(1))
    decision = evaluate([entry("1", issue=13)], POLICY, repo, SCOPE, NOW)
    assert [status.level for status in decision.at(Action.PAUSE)] == [Level.DAY]


def test_ledger_is_partitioned_and_fails_on_corruption(tmp_path: Path) -> None:
    central = JsonlBudgetLedger(tmp_path, "central")
    hotfix = JsonlBudgetLedger(tmp_path, "hotfix-1")
    central.append(entry("1"))
    hotfix.append(entry("2", instance="hotfix-1"))
    assert sum(item.cost_usd for item in central.entries()) == 3
    with pytest.raises(CrossPartitionWrite):
        central.append(entry("1", instance="hotfix-1"))

    path = tmp_path / "central.jsonl"
    good = path.read_text("utf-8")
    path.write_text(good.replace('"schema_version":1', '"schema_version":2'), encoding="utf-8")
    with pytest.raises(UnsupportedSchemaVersion):
        central.entries()
    path.write_text(good + '{"cort', encoding="utf-8")
    with pytest.raises(LedgerError):
        central.entries()


@pytest.mark.scenario("BUD-005-S1")
def test_status_shows_spend_and_limit_of_every_level(config_repo: Path, tmp_path: Path) -> None:
    state = tmp_path / "state"
    today = datetime.now(UTC)
    ledger = JsonlBudgetLedger(state / "ledger", "central")
    ledger.append(entry("4.5", ts=today))
    ledger.append(entry("5", issue=13, ts=today))
    result = CliRunner().invoke(
        app,
        [
            *("budget", "status", "--repo", "org/a", "--state-dir", str(state)),
            *("--config-repo", str(config_repo), "--config-ref", "v1.4.0"),
        ],
    )
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == ["nivel", "clave", "gasto", "límite", "resta", "estado"]
    rows = {(*line.split()[:4], line.split("  ")[-1]) for line in lines[1:]}
    assert rows == {
        ("issue", "org/a#12", "4.5000", "5.0000", "cerca del límite"),
        ("issue", "org/a#13", "5.0000", "5.0000", "límite alcanzado"),
        ("día", "org/a", "9.5000", "20.0000", "dentro del límite"),
        ("repo", "org/a", "9.5000", "200.0000", "dentro del límite"),
        ("instancia", "central", "9.5000", "200.0000", "dentro del límite"),
        ("global", "global", "9.5000", "300.0000", "dentro del límite"),
    }


def test_policy_accepts_the_alias() -> None:
    assert BudgetPolicy.model_validate(POLICY.model_dump(by_alias=True)) == POLICY
