"""Checkpoints viejos, archivados y purgados, y las ramas que dejó Fragua."""

import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from fragua.app.credentials import save as save_credentials
from fragua.app.issues import IssueClient
from fragua.app.pulls import PullClient, PullState, RepoWriter
from fragua.cli import main as cli
from fragua.config.loader import FraguaConfig
from fragua.config.models import CheckpointPolicy, Mode, RepoEntry
from fragua.home import Home
from fragua.modes.guard import ConfigModeStore, WriteGuard
from fragua.modes.kill_switch import KillSwitch, KillSwitchActive
from fragua.obs.trace import RunContext
from fragua.run import LEASE_TTL
from fragua.state.store import Key, LeaseLost, WorkState
from fragua.tidy import Tidied, Tidy, describe
from fragua.work import Coding
from tests.conftest import commit_all
from tests.fakes import FakeClock, FakeSwitchSource, MemoryArtifacts, MemoryTraceSink
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi, credentials
from tests.test_run import (
    NORMAL,
    REPO,
    config_with,
    configured,
    docker_clean,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    model_ready,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    run_api,
)

KEY = Key.of(REPO, 7)
BOT = "fragua-app[bot]"
DAY = timedelta(days=1)


@pytest.fixture
def state(tmp_path: Path) -> WorkState:
    return WorkState(tmp_path / "work.db")


def worked(
    state: WorkState,
    clock: FakeClock,
    number: int,
    status: str,
    data: dict[str, object] | None = None,
) -> None:
    """Una corrida trabajó el issue, lo dejó en `status` con un checkpoint y soltó el lease."""
    lease = state.acquire(Key.of(REPO, number), "vieja", LEASE_TTL, clock.now)
    assert lease is not None
    state.save(lease, status, {"title": f"Issue {number}"}, 0, clock.now)
    if data is not None:
        state.keep(lease, data, clock.now)  # pyright: ignore[reportArgumentType]
    state.release(lease)


# El registro local


def test_an_archived_checkpoint_is_no_longer_resumed(state: WorkState) -> None:
    clock = FakeClock()
    lease = state.acquire(KEY, "esta", LEASE_TTL, clock.now)
    assert lease is not None
    assert state.archive(lease, "old", clock.now) is None
    state.keep(lease, {}, clock.now)
    # Un checkpoint vacío no tiene nada que archivar.
    assert state.archive(lease, "old", clock.now) is None
    state.keep(lease, {"phase": "pull"}, clock.now)
    saved_at = clock.now
    clock.advance(timedelta(minutes=1))
    archived = state.archive(lease, "moved", clock.now)
    assert archived is not None
    assert (archived.data, archived.saved_at, archived.archived_at, archived.reason) == (
        {"phase": "pull"},
        saved_at,
        clock.now,
        "moved",
    )
    assert state.checkpoint(KEY) is None
    assert state.archived(clock.now) == [archived]
    assert state.archived(clock.now + timedelta(seconds=1)) == []

    later = clock.now + LEASE_TTL
    other = state.acquire(KEY, "otra", LEASE_TTL, later)
    assert other is not None
    state.keep(other, {"phase": "coding"}, later)
    with pytest.raises(LeaseLost):
        state.archive(lease, "old", later)
    assert state.checkpoint(KEY) is not None


def test_only_checkpoints_with_something_saved_are_listed(state: WorkState) -> None:
    clock = FakeClock()
    worked(state, clock, 7, "needs-human-approval", {"phase": "pull"})
    worked(state, clock, 8, "needs-human-approval", {})
    assert [checkpoint.key for checkpoint in state.checkpoints()] == [KEY]


def test_old_checkpoints_are_purged(state: WorkState) -> None:
    clock = FakeClock()
    worked(state, clock, 7, "needs-human-approval", {"phase": "pull"})
    worked(state, clock, 8, "in-progress", {"phase": "pull"})
    worked(state, clock, 9, "needs-human-decision", {"phase": "pull"})
    lease = state.acquire(Key.of(REPO, 10), "archiva", LEASE_TTL, clock.now)
    assert lease is not None
    state.keep(lease, {"phase": "coding"}, clock.now)
    state.archive(lease, "old", clock.now)
    state.release(lease)
    clock.advance(30 * DAY)
    worked(state, clock, 11, "needs-human-approval", {"phase": "pull"})
    # Alguien trabaja el 9 justo ahora.
    assert state.acquire(Key.of(REPO, 9), "viva", LEASE_TTL, clock.now) is not None

    assert state.purge(clock.now, 30 * DAY, 90 * DAY) == 1
    # Los de issues a medias se archivan al retomarlos; el 11 es reciente.
    left = [checkpoint.key.issue for checkpoint in state.checkpoints()]
    assert left == [8, 9, 11]
    assert len(state.archived(clock.now - 60 * DAY)) == 1

    clock.advance(60 * DAY)
    assert state.purge(clock.now, 30 * DAY, 90 * DAY) == 3
    assert state.archived(clock.now - 365 * DAY) == []
    assert [checkpoint.key.issue for checkpoint in state.checkpoints()] == [8]


def test_a_checkpoint_is_forgotten_only_if_nobody_works_on_it(state: WorkState) -> None:
    clock = FakeClock()
    worked(state, clock, 7, "needs-human-approval", {"phase": "pull"})
    lease = state.acquire(KEY, "viva", LEASE_TTL, clock.now)
    assert lease is not None
    assert not state.forget(KEY, clock.now)
    assert state.forget(KEY, clock.now, lease)
    assert state.checkpoint(KEY) is None
    assert not state.forget(KEY, clock.now, lease)
    state.release(lease)
    with pytest.raises(LeaseLost):
        state.forget(KEY, clock.now, lease)


def test_a_database_from_the_previous_version_gains_archived_checkpoints(tmp_path: Path) -> None:
    path = tmp_path / "work.db"
    WorkState(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE archived")
        db.execute("PRAGMA user_version = 2")
    assert WorkState(path).archived(FakeClock().now) == []


# La limpieza al arrancar


@dataclass
class FakeLeftovers:
    closed: set[int] = field(default_factory=set[int])
    branches: list[str] = field(default_factory=list[str])
    pulls: dict[str, list[PullState]] = field(default_factory=dict[str, list[PullState]])
    commits: dict[str, list[str | None] | None] = field(
        default_factory=dict[str, list[str | None] | None]
    )
    asked: list[int] = field(default_factory=list[int])
    deleted: list[str] = field(default_factory=list[str])

    def issue_open(self, repo: str, number: int) -> bool:
        self.asked.append(number)
        return number not in self.closed

    def agent_branches(self, repo: str) -> list[str]:
        return self.branches

    def pulls_of(self, repo: str, branch: str) -> list[PullState]:
        return self.pulls.get(branch, [])

    def authors(self, repo: str, base: str, branch: str) -> list[str | None] | None:
        assert base == "main"
        return self.commits.get(branch, [BOT])

    def delete_branch(self, repo: str, branch: str) -> None:
        self.deleted.append(branch)


@dataclass
class Cleaner:
    state: WorkState
    github: FakeLeftovers
    clock: FakeClock
    sink: MemoryTraceSink

    def tidy(self, config: FraguaConfig, switch: FakeSwitchSource | None = None) -> Tidy:
        guard = WriteGuard(
            ConfigModeStore(config), KillSwitch([switch or FakeSwitchSource()]), MemoryArtifacts()
        )

        def new_run(repo: RepoEntry, number: int) -> RunContext:
            return make_run(self.sink, self.clock, repo=repo.name, issue=number)

        return Tidy(
            self.state,
            self.github,
            guard,
            new_run,
            lambda: self.clock.now,
            "limpia",
            BOT,
            CheckpointPolicy(),
        )


@pytest.fixture
def cleaner(state: WorkState) -> Cleaner:
    return Cleaner(state, FakeLeftovers(), FakeClock(), MemoryTraceSink())


@pytest.mark.scenario("CHK-004-S1")
def test_the_checkpoint_of_a_closed_issue_is_removed(cleaner: Cleaner, tmp_path: Path) -> None:
    state, clock = cleaner.state, cleaner.clock
    worked(state, clock, 7, "needs-human-approval", {"phase": "pull"})
    worked(state, clock, 8, "needs-human-approval", {"phase": "pull"})
    worked(state, clock, 9, "paused", {"phase": "coding"})
    cleaner.github.closed = {7, 9}
    config = config_with(tmp_path, Mode.NORMAL)
    done = cleaner.tidy(config)([config.repo(REPO)])
    assert done == Tidied(purged=1)
    # El 9 está a medias: al retomarlo se ve que se cerró.
    assert cleaner.github.asked == [7, 8]
    assert [checkpoint.key.issue for checkpoint in state.checkpoints()] == [8, 9]


def test_only_watched_repos_are_asked(cleaner: Cleaner, tmp_path: Path) -> None:
    worked(cleaner.state, cleaner.clock, 7, "needs-human-approval", {"phase": "pull"})
    cleaner.github.closed = {7}
    assert cleaner.tidy(config_with(tmp_path, Mode.NORMAL))([]) == Tidied()
    assert cleaner.github.asked == []


def test_old_checkpoints_are_purged_when_run_starts(cleaner: Cleaner, tmp_path: Path) -> None:
    worked(cleaner.state, cleaner.clock, 7, "needs-human-approval", {"phase": "pull"})
    cleaner.clock.advance(31 * DAY)
    config = config_with(tmp_path, Mode.NORMAL)
    assert cleaner.tidy(config)([config.repo(REPO)]) == Tidied(purged=1)
    assert cleaner.github.asked == []


def test_branches_fragua_no_longer_needs_are_deleted(cleaner: Cleaner, tmp_path: Path) -> None:
    state, clock, github = cleaner.state, cleaner.clock, cleaner.github
    github.branches = [
        "agent/1-sin-pr",
        "agent/2-pr-cerrado",
        "agent/3-pr-integrado",
        "agent/4-pr-abierto",
        "agent/5-a-medias",
        "agent/6-con-commits-de-otra-persona",
        "agent/7-sin-commits",
        "agent/8-demasiados-commits",
        "agent/9-tomado",
        "agent/sin-numero",
    ]
    github.pulls = {
        "agent/2-pr-cerrado": [PullState.CLOSED],
        "agent/3-pr-integrado": [PullState.MERGED],
        "agent/4-pr-abierto": [PullState.CLOSED, PullState.OPEN],
    }
    github.commits = {
        "agent/6-con-commits-de-otra-persona": [BOT, "ana"],
        "agent/7-sin-commits": [],
        "agent/8-demasiados-commits": None,
    }
    worked(state, clock, 5, "paused", {"phase": "coding"})
    assert state.acquire(Key.of(REPO, 9), "viva", LEASE_TTL, clock.now) is not None
    config = config_with(tmp_path, Mode.NORMAL)
    assert cleaner.tidy(config)([config.repo(REPO)]) == Tidied(branches=3)
    assert github.deleted == ["agent/1-sin-pr", "agent/2-pr-cerrado", "agent/3-pr-integrado"]
    # Cada borrado pasa por el lease del issue y lo suelta.
    assert state.alive(clock.now) == {"viva"}
    executed = [e.data["summary"] for e in cleaner.sink.events if e.event == "effect_executed"]
    assert executed[0] == "borrar la rama `agent/1-sin-pr`"


def test_branches_are_not_deleted_outside_normal_mode(cleaner: Cleaner, tmp_path: Path) -> None:
    cleaner.github.branches = ["agent/1-sin-pr"]
    config = config_with(tmp_path, Mode.PROPOSALS_ONLY)
    assert cleaner.tidy(config)([config.repo(REPO)]) == Tidied()
    assert cleaner.github.deleted == []
    assert cleaner.state.alive(cleaner.clock.now) == frozenset()


def test_branches_are_not_deleted_with_the_kill_switch(cleaner: Cleaner, tmp_path: Path) -> None:
    cleaner.github.branches = ["agent/1-sin-pr"]
    config = config_with(tmp_path, Mode.NORMAL)
    with pytest.raises(KillSwitchActive):
        cleaner.tidy(config, FakeSwitchSource("simulacro"))([config.repo(REPO)])
    assert cleaner.github.deleted == []
    assert cleaner.state.alive(cleaner.clock.now) == frozenset()


def test_what_was_cleaned_is_described() -> None:
    assert describe(Tidied()) == []
    assert describe(Tidied(2, 3)) == [
        "Borré 2 checkpoints viejos o de issues cerrados.",
        "Borré 3 ramas de Fragua que ya no tenían un PR abierto.",
    ]


# GitHub


def client_for(api: FakeApi) -> RepoWriter:
    http = api.client()

    def tokens(repo: str) -> str:
        return TOKEN

    return RepoWriter(IssueClient(http, tokens), PullClient(http, tokens))


@pytest.mark.parametrize(("state", "expected"), [("open", True), ("closed", False)])
def test_whether_an_issue_is_open_is_read_from_github(state: str, expected: bool) -> None:
    api = FakeApi()
    api.on("GET", "/repos/org/tienda/issues/7", httpx.Response(200, json={"state": state}))
    assert client_for(api).issue_open(REPO, 7) is expected


def test_branches_and_their_prs_are_read_from_github() -> None:
    api = FakeApi()
    refs = [{"ref": "refs/heads/agent/1-a"}, {"ref": "refs/heads/agent/2-b"}]
    api.on(
        "GET", "/repos/org/tienda/git/matching-refs/heads/agent/", httpx.Response(200, json=refs)
    )
    pulls = [
        {"state": "open", "merged_at": None},
        {"state": "closed", "merged_at": None},
        {"state": "closed", "merged_at": "2026-12-01T00:00:00Z"},
    ]
    api.on("GET", "/repos/org/tienda/pulls", httpx.Response(200, json=pulls))
    github = client_for(api)
    assert github.agent_branches(REPO) == ["agent/1-a", "agent/2-b"]
    assert github.pulls_of(REPO, "agent/1-a") == [
        PullState.OPEN,
        PullState.CLOSED,
        PullState.MERGED,
    ]
    asked = api.seen[-1].url.params
    assert (asked["head"], asked["state"]) == ("org:agent/1-a", "all")


def test_the_authors_of_a_branch_are_read_from_github() -> None:
    api = FakeApi()
    path = "/repos/org/tienda/compare/main...agent/1-a"
    commits = [{"author": {"login": BOT}}, {"author": None}]
    api.on("GET", path, httpx.Response(200, json={"total_commits": 2, "commits": commits}))
    github = client_for(api)
    assert github.authors(REPO, "main", "agent/1-a") == [BOT, None]
    # Si GitHub no devuelve todos los commits, no se sabe de quién son.
    api.on("GET", path, httpx.Response(200, json={"total_commits": 300, "commits": commits}))
    assert github.authors(REPO, "main", "agent/1-a") is None
    assert github.authors(REPO, "main", "agent/2-no-existe") is None


@pytest.mark.parametrize("status", [204, 422])
def test_a_branch_is_deleted_on_github(status: int) -> None:
    api = FakeApi()
    path = "/repos/org/tienda/git/refs/heads/agent/1-a"
    api.on("DELETE", path, httpx.Response(status))
    client_for(api).delete_branch(REPO, "agent/1-a")
    assert api.calls() == [f"DELETE {path}"]


def test_a_failed_branch_deletion_is_an_error() -> None:
    with pytest.raises(Exception, match="borrar la rama"):
        client_for(FakeApi()).delete_branch(REPO, "agent/1-a")


# La CLI


def test_run_tidies_up_when_it_starts(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    api = run_api()
    refs = [{"ref": "refs/heads/agent/3-viejo"}]
    api.on(
        "GET", "/repos/org/tienda/git/matching-refs/heads/agent/", httpx.Response(200, json=refs)
    )
    api.on("GET", "/repos/org/tienda/pulls", httpx.Response(200, json=[]))
    slug = credentials().slug
    commits = {"total_commits": 1, "commits": [{"author": {"login": f"{slug}[bot]"}}]}
    api.on(
        "GET", "/repos/org/tienda/compare/main...agent/3-viejo", httpx.Response(200, json=commits)
    )
    api.on("DELETE", "/repos/org/tienda/git/refs/heads/agent/3-viejo", httpx.Response(204))
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Borré 1 ramas de Fragua que ya no tenían un PR abierto." in result.output
    assert "DELETE /repos/org/tienda/git/refs/heads/agent/3-viejo" in api.calls()

    failing = run_api()
    failing.on("GET", "/repos/org/tienda/git/matching-refs/heads/agent/", httpx.Response(500))
    monkeypatch.setattr(cli, "_http", failing.client)
    again = CliRunner().invoke(cli.app, ["run", "--once"])
    assert again.exit_code == 0, f"{again.output}{again.exception}"
    assert "Aviso: no pude limpiar lo que dejaron otras corridas" in again.output


def test_the_summary_lists_checkpoints_archived_today(home: Home) -> None:
    configured(home, NORMAL)
    state = WorkState(home.state / "work.db")
    for number, reason, ago in ((7, "old", 0), (8, "moved", 0), (9, "old", 2)):
        clock = FakeClock()
        clock.now = cli.utc_now() - ago * DAY
        lease = state.acquire(Key.of(REPO, number), "x", LEASE_TTL, clock.now)
        assert lease is not None
        state.keep(lease, {"phase": "pull"}, clock.now)
        state.archive(lease, reason, clock.now)
        state.release(lease)
    result = CliRunner().invoke(cli.app, ["summary"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Archivé el avance de org/tienda#7 (era viejo)" in result.output
    assert "Archivé el avance de org/tienda#8 (la base cambió mucho)" in result.output
    assert "#9" not in result.output


def test_run_uses_the_configured_checkpoint_limits(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured(home, NORMAL)
    policies = home.config / "global_policies.yaml"
    text = policies.read_text(encoding="utf-8")
    text = text.replace("max_age_days: 14", "max_age_days: 5")
    text = text.replace("max_base_commits: 20", "max_base_commits: 3")
    policies.write_text(text, encoding="utf-8")
    commit_all(home.config, "checkpoints más cortos")
    save_credentials(home.secrets, credentials())
    monkeypatch.setattr(cli, "_http", run_api().client)
    built: list[Coding] = []

    def coding(*args: object) -> Coding:
        made = Coding(*args)  # pyright: ignore[reportArgumentType]
        built.append(made)
        return made

    monkeypatch.setattr(cli, "Coding", coding)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert [(c.max_age, c.max_base_commits) for c in built] == [(5 * DAY, 3)]
