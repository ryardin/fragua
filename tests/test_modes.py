import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua.cli.main import app
from fragua.config.loader import FraguaConfig
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.modes.drill import DrillLog, overdue_notice, run_drill
from fragua.modes.guard import (
    ConfigModeStore,
    Effect,
    EffectKind,
    Executed,
    FileArtifactStore,
    Proposed,
    WriteGuard,
)
from fragua.modes.kill_switch import ConfigFlag, KillSwitch, KillSwitchActive, LocalOverride
from fragua.modes.runs import KillSwitchWatcher, RunHooks, RunRegistry
from tests.conftest import commit_all
from tests.fakes import FakeClock, FakeSwitchSource, MemoryArtifacts, MemoryTraceSink
from tests.helpers import make_run, replace_in


@dataclass
class Remote:
    pushes: list[str] = field(default_factory=list[str])

    def push(self) -> str:
        self.pushes.append("agent/12-x")
        return "ok"


def push_effect(repo: str) -> Effect:
    return Effect(EffectKind.PUSH, repo, "push agent/12-x", "diff --git a/x b/x\n")


def make_guard(config: FraguaConfig, source: FakeSwitchSource | None = None) -> WriteGuard:
    switch = KillSwitch([source or FakeSwitchSource()])
    return WriteGuard(ConfigModeStore(config), switch, MemoryArtifacts())


@pytest.mark.scenario("MODE-001-S1")
def test_repo_without_mode_only_proposes(config: FraguaConfig) -> None:
    assert ConfigModeStore(config).mode_of("org/b") == "solo-propuestas"


@pytest.mark.scenario("MODE-002-S1")
def test_push_becomes_an_artifact(
    config: FraguaConfig, sink: MemoryTraceSink, clock: FakeClock, tmp_path: Path
) -> None:
    remote = Remote()
    store = FileArtifactStore(tmp_path / "artifacts")
    guard = WriteGuard(ConfigModeStore(config), KillSwitch([FakeSwitchSource()]), store)
    outcome = guard.execute(make_run(sink, clock, repo="org/b"), push_effect("org/b"), remote.push)
    assert remote.pushes == []
    assert isinstance(outcome, Proposed)
    assert sink.events[-1].event == "effect_proposed"
    assert sink.events[-1].data["artifact"] == outcome.artifact
    saved = next((tmp_path / "artifacts").rglob("push-*.txt"))
    assert saved.resolve().as_uri() == outcome.artifact
    assert saved.read_text("utf-8") == "diff --git a/x b/x\n"


@pytest.mark.scenario("MODE-002-S2")
def test_push_runs_in_normal_mode(
    config: FraguaConfig, sink: MemoryTraceSink, clock: FakeClock
) -> None:
    remote = Remote()
    outcome = make_guard(config).execute(make_run(sink, clock), push_effect("org/a"), remote.push)
    assert outcome == Executed("ok")
    assert len(remote.pushes) == 1
    assert sink.names() == ["effect_started", "effect_executed"]


def test_failed_effect_is_traced(
    config: FraguaConfig, sink: MemoryTraceSink, clock: FakeClock
) -> None:
    def fail() -> None:
        raise OSError("red caída")

    with pytest.raises(OSError, match="red"):
        make_guard(config).execute(make_run(sink, clock), push_effect("org/a"), fail)
    assert sink.names() == ["effect_started", "effect_failed"]


def test_effect_on_another_repo_is_refused(
    config: FraguaConfig, sink: MemoryTraceSink, clock: FakeClock
) -> None:
    remote = Remote()
    with pytest.raises(FraguaError, match="org/a"):
        make_guard(config).execute(
            make_run(sink, clock, repo="org/b"), push_effect("org/a"), remote.push
        )
    assert remote.pushes == []


@pytest.mark.scenario("MODE-003-S1")
def test_kill_command_blocks_writes(
    config: FraguaConfig, sink: MemoryTraceSink, clock: FakeClock, tmp_path: Path
) -> None:
    override = LocalOverride(tmp_path / "kill_switch.json")
    guard = WriteGuard(ConfigModeStore(config), KillSwitch([override]), MemoryArtifacts())
    remote = Remote()
    run = make_run(sink, clock)
    guard.execute(run, push_effect("org/a"), remote.push)

    started = time.monotonic()
    result = CliRunner().invoke(app, ["mode", "kill", "--state-dir", str(tmp_path)])
    assert result.exit_code == 0
    with pytest.raises(KillSwitchActive):
        guard.execute(run, push_effect("org/a"), remote.push)
    assert time.monotonic() - started < 10
    assert len(remote.pushes) == 1
    assert sink.events[-1].event == "effect_rejected"


@pytest.mark.scenario("MODE-003-S2")
def test_resume_restores_mode_only_if_flag_is_off(config_repo: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    state = ["--state-dir", str(tmp_path / "state")]
    repo = ["--config-repo", str(config_repo)]
    override = LocalOverride(tmp_path / "state" / "kill_switch.json")

    runner.invoke(app, ["mode", "kill", *state])
    assert override.active_reason()
    assert runner.invoke(app, ["mode", "resume", *state, *repo]).exit_code == 0
    assert override.active_reason() is None

    replace_in(config_repo / "modes.yaml", "kill_switch: false", "kill_switch: true")
    commit_all(config_repo)
    result = runner.invoke(app, ["mode", "resume", *state, *repo])
    assert isinstance(result.exception, KillSwitchActive)


def test_config_flag_is_read_from_live_branch_not_from_tag(config_repo: Path) -> None:
    now = [0.0]
    flag = ConfigFlag(config_repo, monotonic=lambda: now[0])
    assert flag.active_reason() is None
    replace_in(config_repo / "modes.yaml", "kill_switch: false", "kill_switch: true")
    commit_all(config_repo)
    now[0] = flag.ttl_seconds
    assert flag.active_reason()
    assert flag.ttl_seconds + flag.fetch_timeout < 10


def test_config_flag_follows_the_remote(config_repo: Path, tmp_path: Path) -> None:
    clone = tmp_path / "clon"
    git(config_repo, "clone", "-q", str(config_repo), str(clone))
    flag = ConfigFlag(clone, remote="origin", ttl_seconds=0)
    assert flag.active_reason() is None
    replace_in(config_repo / "modes.yaml", "kill_switch: false", "kill_switch: true")
    commit_all(config_repo)
    assert flag.active_reason()


@pytest.mark.parametrize("content", ["", "{", "[]", '{"schema_version": 9}'])
def test_unreadable_state_counts_as_active(tmp_path: Path, content: str) -> None:
    path = tmp_path / "kill_switch.json"
    path.write_text(content, encoding="utf-8")
    assert KillSwitch([LocalOverride(path)]).active_reason()


def test_unreachable_config_counts_as_active(tmp_path: Path) -> None:
    assert KillSwitch([ConfigFlag(tmp_path / "no-existe")]).active_reason()


def recorder(log: list[str], name: str, *, fails: bool = False) -> Callable[[], None]:
    def step() -> None:
        log.append(name)
        if fails:
            raise RuntimeError(name)

    return step


@pytest.mark.scenario("MODE-004-S1")
def test_running_work_is_stopped_in_order(sink: MemoryTraceSink, clock: FakeClock) -> None:
    log: list[str] = []
    registry = RunRegistry()
    source = FakeSwitchSource()
    for run_id, fails in (("run-1", True), ("run-2", False)):
        hooks = RunHooks(
            cancel=recorder(log, f"{run_id}:cancel"),
            checkpoint=recorder(log, f"{run_id}:checkpoint", fails=fails),
            release_lease=recorder(log, f"{run_id}:release"),
        )
        registry.register(make_run(sink, clock, run_id=run_id), hooks)
    registry.register(
        make_run(sink, clock, run_id="run-3"),
        RunHooks(*[recorder(log, "run-3")] * 3),
    )
    registry.finish("run-3")

    watcher = KillSwitchWatcher(KillSwitch([source]), registry)
    assert watcher.poll_once() is False
    assert log == []
    source.reason = "incidente"
    assert watcher.poll_once() is True
    assert watcher.poll_once() is True
    assert log == [f"run-{n}:{s}" for n in (1, 2) for s in ("cancel", "checkpoint", "release")]
    assert sink.names() == ["run_stopped", "run_stopped"]
    assert sink.events[0].data["failures"] == ["checkpoint: RuntimeError: run-1:checkpoint"]


def test_watcher_thread_reacts_by_itself(sink: MemoryTraceSink, clock: FakeClock) -> None:
    stopped, stop = threading.Event(), threading.Event()
    registry = RunRegistry()
    registry.register(make_run(sink, clock), RunHooks(stopped.set, lambda: None, lambda: None))
    switch = KillSwitch([FakeSwitchSource("incidente")])
    thread = threading.Thread(target=KillSwitchWatcher(switch, registry, 0.01).run, args=(stop,))
    thread.start()
    try:
        assert stopped.wait(5)
    finally:
        stop.set()
        thread.join(5)


@pytest.mark.scenario("MODE-005-S1")
def test_overdue_drill_is_announced(config_repo: Path, tmp_path: Path, clock: FakeClock) -> None:
    override = LocalOverride(tmp_path / "kill_switch.json")
    log = DrillLog(tmp_path / "drills.jsonl")
    assert overdue_notice(log.last_success(), clock.now, 31)

    result = run_drill(override, KillSwitch([override]), log, clock)
    assert result.passed
    assert override.active_reason() is None
    assert log.last_success() == clock.now
    assert overdue_notice(log.last_success(), clock.now + timedelta(days=31), 31) is None
    assert overdue_notice(log.last_success(), clock.now + timedelta(days=31, hours=1), 31)

    args = ["summary", "--config-repo", str(config_repo), "--config-ref", "v1.4.0"]
    result_cli = CliRunner().invoke(app, [*args, "--state-dir", str(tmp_path / "vacio")])
    assert result_cli.exit_code == 0
    assert "Simulacro" in result_cli.output


def test_failed_drill_does_not_count(tmp_path: Path, clock: FakeClock) -> None:
    log = DrillLog(tmp_path / "drills.jsonl")
    disconnected = KillSwitch([FakeSwitchSource()])
    assert not run_drill(LocalOverride(tmp_path / "k.json"), disconnected, log, clock).passed
    assert log.last_success() is None


def test_drill_keeps_a_real_activation(tmp_path: Path, clock: FakeClock) -> None:
    override = LocalOverride(tmp_path / "kill_switch.json")
    switch = KillSwitch([override])
    ticks = iter([0.0, 1.0])

    def monotonic_with_incident() -> float:
        value = next(ticks)
        if value:
            override.engage("incidente real", clock())
        return value

    log = DrillLog(tmp_path / "drills.jsonl")
    result = run_drill(override, switch, log, clock, monotonic_with_incident)
    assert not result.passed
    assert override.active_reason() == "incidente real"
    with pytest.raises(FraguaError, match="activo"):
        run_drill(override, switch, log, clock)
