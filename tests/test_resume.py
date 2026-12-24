"""Checkpoints, Ctrl+C y retomar el trabajo que quedó a medias."""

import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from fragua import sandbox
from fragua.app.checks import CiRun
from fragua.app.credentials import save as save_credentials
from fragua.app.issues import IssueClient, Marking
from fragua.app.pulls import PullClient, PullRequest, PullState, RepoWriter
from fragua.app.tokens import TokenCache
from fragua.cli import main as cli
from fragua.coder.agent import Attempt, NewTests, Outcome, Previous, Status
from fragua.coder.propose import Project
from fragua.coder.verify import Verification
from fragua.config.models import Mode, RepoEntry
from fragua.controls import COVERAGE, Finding, Verdict
from fragua.coverage import Measured
from fragua.errors import Cancelled, FraguaError
from fragua.github import Issue
from fragua.gitio import git
from fragua.home import Home
from fragua.obs.trace import RunContext
from fragua.proposals import Proposal
from fragua.run import CLOSED, LEASE_TTL, PAUSED, Job, Runner, marking_of, shielded
from fragua.sandbox import SandboxError
from fragua.state.labels import Status as Label
from fragua.state.store import Checkpoint, Item, Key, StaleFencingToken, WorkState
from fragua.work import (
    ARCHIVED,
    ARCHIVED_LOCAL,
    ARCHIVED_MOVED,
    ARCHIVED_OLD,
    ARCHIVED_PULL,
    CI_PASSED,
    OPENED,
    PULL_CLOSED,
    PULL_MERGED,
    REDO,
    REVIEW,
    STALE_NO_RETRIES,
    STALE_NOT_FIXED,
    UPDATE,
    UPDATED,
    Coding,
    Phase,
    Retry,
    Saved,
    Solution,
    changed_since,
    patch,
    rebase,
    tree_of,
)
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi, credentials
from tests.test_run import (
    NORMAL,
    REPO,
    FakeWriter,
    Setup,
    config_with,
    configured,
    docker_clean,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    marking,
    model_ready,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    run_api,
)
from tests.test_work import (
    GIT,
    GREEN,
    HUMAN,
    PASSED,
    body_of,
    connected_repo,
    fake_job,
    git_api,
    no_log,
    red,
)

KEY = Key.of(REPO, 7)
BRANCH = "agent/7-sumar-el-descuento"


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    state = WorkState(tmp_path / "work.db")
    return Setup(state, FakeWriter(), MemoryTraceSink(), FakeClock(), [], [])


# Una copia del repo con su historia


@dataclass(frozen=True)
class History:
    """La base, una propuesta sobre ella y dos versiones nuevas de la base."""

    repo: Path
    base: str
    proposal: str
    """Árbol: `a = 10` en app.py."""
    ahead: str
    """La base con un cambio en otro archivo: la propuesta aplica sin conflictos."""
    clash: str
    """La base con otro cambio en la misma línea: la propuesta ya no aplica."""

    def tree(self, commit: str) -> str:
        return tree_of(self.repo, commit)

    def show(self, tree: str, path: str) -> str:
        return git(self.repo, "show", f"{tree}:{path}")

    def on(self, commit: str, files: dict[str, str]) -> str:
        """Un árbol nuevo sobre `commit`, como el que deja el Coder."""
        git(self.repo, "checkout", "-q", "--detach", commit)
        for path, text in files.items():
            (self.repo / path).write_text(text, encoding="utf-8", newline="\n")
        commit_all(self.repo, "coder")
        return git(self.repo, "rev-parse", "HEAD^{tree}").strip()


@pytest.fixture
def history(tmp_path: Path) -> History:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8", newline="\n")
    (repo / "otro.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    base = commit_all(repo, "base")
    (repo / "app.py").write_text("a = 10\nb = 2\n", encoding="utf-8", newline="\n")
    commit_all(repo, "propuesta")
    proposal = git(repo, "rev-parse", "HEAD^{tree}").strip()
    git(repo, "reset", "-q", "--hard", base)
    (repo / "otro.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
    ahead = commit_all(repo, "avanza")
    (repo / "app.py").write_text("a = 100\nb = 2\n", encoding="utf-8", newline="\n")
    clash = commit_all(repo, "choca")
    return History(repo, base, proposal, ahead, clash)


# El checkpoint en la base de estado


def test_a_checkpoint_needs_the_lease(setup: Setup) -> None:
    state, now = setup.state, setup.clock.now
    lease = state.acquire(KEY, "esta", LEASE_TTL, now)
    assert lease is not None
    assert state.checkpoint(KEY) is None
    state.keep(lease, {"phase": "coding"}, now)
    state.keep(lease, {"phase": "pull"}, now)
    found = state.checkpoint(KEY)
    assert found is not None
    assert (found.data, found.saved_at) == ({"phase": "pull"}, now)

    later = now + LEASE_TTL + timedelta(seconds=1)
    other = state.acquire(KEY, "otra", LEASE_TTL, later)
    assert other is not None
    with pytest.raises(StaleFencingToken):
        state.keep(lease, {"phase": "vieja"}, later)
    assert state.checkpoint(KEY) == Checkpoint(KEY, {"phase": "pull"}, now)


def crashed(state: WorkState, clock: FakeClock, status: str, data: dict[str, object]) -> None:
    """Una corrida que tomó el issue 7 y terminó de golpe: su lease vence solo."""
    lease = state.acquire(KEY, "vieja", LEASE_TTL, clock.now)
    assert lease is not None
    state.save(
        lease, status, {"event": "issue-event:7", "title": "Sumar el descuento"}, 0, clock.now
    )
    if data:
        state.keep(lease, data, clock.now)  # pyright: ignore[reportArgumentType]


def test_unfinished_issues_are_those_nobody_works_on(setup: Setup) -> None:
    state, clock = setup.state, setup.clock
    crashed(state, clock, "in-progress", {})
    # Mientras el lease de la corrida vieja está vigente, nadie más lo toma.
    assert state.unfinished(clock.now) == []
    assert state.alive(clock.now) == {"vieja"}
    clock.advance(LEASE_TTL)
    assert [item.key for item in state.unfinished(clock.now)] == [KEY]
    assert state.alive(clock.now) == frozenset()

    for number, status in ((8, "paused"), (9, "needs-human-approval"), (10, "done")):
        lease = state.acquire(Key.of(REPO, number), "x", LEASE_TTL, clock.now)
        assert lease is not None
        state.save(lease, status, {}, 0, clock.now)
        state.release(lease)
    assert [item.key.issue for item in state.unfinished(clock.now)] == [7, 8]


def test_a_database_from_the_previous_version_gains_checkpoints(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "work.db"
    WorkState(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE checkpoints")
        db.execute("PRAGMA user_version = 1")
    state = WorkState(path)
    assert state.checkpoint(KEY) is None


# Contenedores de corridas que terminaron de golpe


def test_containers_carry_the_run_that_made_them() -> None:
    assert sandbox.labels() == ("--label", sandbox.LABEL)
    with sandbox.owned_by("central-1"):
        assert sandbox.labels() == (
            "--label",
            sandbox.LABEL,
            "--label",
            f"{sandbox.OWNER_LABEL}=central-1",
        )
    assert sandbox.labels() == ("--label", sandbox.LABEL)


@dataclass
class FakeDocker:
    containers: str = ""
    networks: str = ""
    calls: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    failing: bool = False

    def __call__(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:2] == ("container", "ls"):
            code = 1 if self.failing else 0
            return subprocess.CompletedProcess(args, code, self.containers, "sin daemon")
        if args[:2] == ("network", "ls"):
            return subprocess.CompletedProcess(args, 0, self.networks, "")
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.mark.scenario("RUN-003-S1")
def test_only_containers_of_runs_that_stopped_are_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker("c1 vieja\nc2 viva\n", "n1 vieja\nn2 viva\n\n")
    monkeypatch.setattr(sandbox, "docker", fake)
    assert sandbox.sweep({"viva"}) == 2
    removed = [call for call in fake.calls if call[0] in ("rm", "network") and "ls" not in call]
    assert removed == [("rm", "--force", "--volumes", "c1"), ("network", "rm", "n1")]
    listing = fake.calls[0]
    assert listing[:3] == ("container", "ls", "--all")
    assert f"label={sandbox.OWNER_LABEL}" in listing

    monkeypatch.setattr(sandbox, "docker", FakeDocker(failing=True))
    with pytest.raises(SandboxError, match="sin daemon"):
        sandbox.sweep(set())


def test_run_cleans_up_when_it_starts(
    home: Home,
    monkeypatch: pytest.MonkeyPatch,
    docker_clean: list[frozenset[str]],  # noqa: F811 - la fixture automática, para mirarla
) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    monkeypatch.setattr(cli, "_http", run_api().client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert docker_clean == [frozenset()]

    def broken(alive: frozenset[str]) -> int:
        raise SandboxError("Docker no responde")

    monkeypatch.setattr(cli, "sweep", broken)
    again = CliRunner().invoke(cli.app, ["run", "--once"])
    assert again.exit_code == 0
    assert "no pude revisar si quedaron contenedores" in again.output

    def three(alive: frozenset[str]) -> int:
        return 3

    monkeypatch.setattr(cli, "sweep", three)
    third = CliRunner().invoke(cli.app, ["run", "--once"])
    assert "Borré 3 contenedores o redes" in third.output


# Ctrl+C mientras se trabaja


@dataclass
class Stops:
    """Un trabajo que se corta con Ctrl+C, después de hacer algo o no."""

    before: Callable[[Job], None] = lambda job: None
    owners: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])

    def work(self, job: Job) -> None:
        self.owners.append(sandbox.labels())
        self.before(job)
        raise KeyboardInterrupt

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        self.work(job)


@pytest.mark.scenario("RUN-003-S1")
def test_ctrl_c_pauses_the_issue_and_frees_it(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    worker = Stops(lambda job: job.issue.keep({"phase": "coding", "tree": "t"}))
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls == ["labels", "ready-for-dev->in-progress", "in-progress->paused"]
    item = setup.state.item(KEY)
    assert item is not None
    assert item.state == "paused"
    # La marca original queda para retomarlo.
    assert item.data["event"] == "issue-event:7"
    assert setup.state.checkpoint(KEY) == Checkpoint(
        KEY, {"phase": "coding", "tree": "t"}, setup.clock.now
    )
    assert setup.tokens == ["emitido", "revocado"]
    assert setup.state.unfinished(setup.clock.now) == [item]
    assert setup.messages[-1] == PAUSED.format(issue=f"{REPO}#7")
    assert "work_paused" in [event.event for event in setup.sink.events]
    assert "work_failed" not in [event.event for event in setup.sink.events]
    # Lo que crea en Docker lleva la marca de la corrida.
    assert worker.owners == [(*sandbox.labels(), "--label", f"{sandbox.OWNER_LABEL}=esta")]


@pytest.mark.scenario("RUN-003-S1")
def test_a_second_ctrl_c_does_not_cut_the_pause_in_half(setup: Setup, tmp_path: Path) -> None:
    class Impatient(FakeWriter):
        def move(self, repo: str, number: int, current: Label, target: Label) -> None:
            if target is Label.PAUSED:
                # La persona aprieta Ctrl+C otra vez mientras Fragua cambia las labels.
                signal.raise_signal(signal.SIGINT)
            super().move(repo, number, current, target)

    setup.writer = Impatient()
    config = config_with(tmp_path, Mode.NORMAL)
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=Stops())(marking(7), config.repo(REPO))
    assert setup.writer.calls[-1] == "in-progress->paused"
    item = setup.state.item(KEY)
    assert item is not None
    assert item.state == "paused"
    assert setup.messages[-1] == PAUSED.format(issue=f"{REPO}#7")
    # Después, Ctrl+C vuelve a detener Fragua.
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_outside_the_main_thread_the_pause_is_not_shielded() -> None:
    import threading

    seen: list[object] = []

    def pause() -> None:
        with shielded():
            seen.append(signal.getsignal(signal.SIGINT))

    thread = threading.Thread(target=pause)
    thread.start()
    thread.join()
    assert seen == [signal.default_int_handler]


def test_ctrl_c_after_the_work_ended_changes_nothing(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)

    def finish(job: Job) -> None:
        job.issue.save(Label.NEEDS_HUMAN_DECISION, {"reason": "prueba"})

    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=Stops(finish))(marking(7), config.repo(REPO))
    assert setup.writer.calls[-1] == "ready-for-dev->in-progress"
    item = setup.state.item(KEY)
    assert item is not None
    assert item.state == "needs-human-decision"


def test_without_the_label_the_pause_still_counts(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    setup.writer.fail_on = "in-progress->paused"
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=Stops())(marking(7), config.repo(REPO))
    item = setup.state.item(KEY)
    assert item is not None
    assert item.state == "paused"
    assert "No pude poner la label `paused`" in setup.messages[-2]


def test_taking_an_issue_again_forgets_the_old_checkpoint(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    crashed(setup.state, setup.clock, "needs-human-decision", {"phase": "pull", "pull": 3})
    setup.clock.advance(LEASE_TTL)
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=Stops())(marking(7, event=99), config.repo(REPO))
    found = setup.state.checkpoint(KEY)
    assert found is not None
    assert found.data == {}


# Retomar al arrancar


@dataclass
class Resumes:
    seen: list[tuple[int, Checkpoint | None]] = field(
        default_factory=list[tuple[int, Checkpoint | None]]
    )

    def work(self, job: Job) -> None:
        raise AssertionError("un issue a medias no se empieza de nuevo")

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        self.seen.append((job.marking.number, checkpoint))
        job.issue.move(Label.IN_PROGRESS, Label.NEEDS_HUMAN_APPROVAL)
        job.issue.save(Label.NEEDS_HUMAN_APPROVAL, {})


@pytest.mark.parametrize(
    ("status", "moves"), [("paused", ["paused->in-progress"]), ("in-progress", [])]
)
def test_an_unfinished_issue_is_resumed_with_its_checkpoint(
    setup: Setup, tmp_path: Path, status: str, moves: list[str]
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    crashed(setup.state, setup.clock, status, {"phase": "coding"})
    setup.clock.advance(LEASE_TTL)
    item = setup.state.unfinished(setup.clock.now)[0]
    worker = Resumes()
    assert setup.taker(config, worker=worker).resume(item, config.repo(REPO))
    assert worker.seen == [(7, setup.state.checkpoint(KEY))]
    assert setup.writer.calls == ["labels", *moves, "in-progress->needs-human-approval"]
    assert setup.messages[0] == f"Retomo {REPO}#7: Sumar el descuento"
    assert "issue_resumed" in [event.event for event in setup.sink.events]
    assert setup.state.unfinished(setup.clock.now) == []


def test_the_marking_of_an_unfinished_issue_is_the_original(setup: Setup) -> None:
    original = marking(7)
    data = {
        "event": original.event_id,
        "actor": original.actor,
        "title": original.title,
        "at": original.at.isoformat(),
    }
    item = Item(KEY, "paused", 2, data, setup.clock.now)
    assert marking_of(REPO, item) == original
    # Uno guardado sin la marca completa igual se puede retomar.
    bare = Item(KEY, "paused", 2, {}, setup.clock.now)
    assert marking_of(REPO, bare) == Marking(REPO, 7, "", "", "", setup.clock.now)


@dataclass
class Taken:
    resumed: list[int] = field(default_factory=list[int])
    taken: list[int] = field(default_factory=list[int])

    def take(self, found: Marking, repo: RepoEntry) -> bool:
        self.taken.append(found.number)
        return True

    def resume(self, item: Item, repo: RepoEntry) -> bool:
        self.resumed.append(item.key.issue)
        return True


@dataclass
class Markings:
    found: list[Marking]

    def marked(self, repo: str) -> list[Marking] | None:
        return self.found


def runner(
    setup: Setup, taken: Taken, blocked: str | None = None, found: list[Marking] | None = None
) -> Runner:
    def new_run(repo: RepoEntry, number: int) -> RunContext:
        return make_run(setup.sink, setup.clock, repo=repo.name, issue=number)

    return Runner(
        Markings(found or []),
        setup.state,
        taken.take,
        lambda repo: blocked,
        new_run,
        setup.messages.append,
        setup.clock,
        taken.resume,
    )


def watched(name: str = REPO) -> RepoEntry:
    return RepoEntry(name=name, stack="python", mode=Mode.NORMAL, allowed_users=("ana",))


@pytest.mark.scenario("RUN-004-S1")
def test_unfinished_work_goes_before_new_issues(setup: Setup) -> None:
    crashed(setup.state, setup.clock, "in-progress", {})
    setup.clock.advance(LEASE_TTL)
    taken = Taken()
    tick = runner(setup, taken, found=[marking(8)])
    resumed = tick.tick([watched("Org/Tienda")])
    assert resumed is not None
    assert resumed.number == 7
    assert (taken.resumed, taken.taken) == ([7], [])


def test_unfinished_work_waits_for_the_brakes(setup: Setup) -> None:
    crashed(setup.state, setup.clock, "paused", {})
    setup.clock.advance(LEASE_TTL)
    taken = Taken()
    assert runner(setup, taken, "el kill switch está activo").tick([watched()]) is None
    assert taken.resumed == []
    assert setup.messages == [
        f"{REPO}#7 quedó a medias, pero Fragua no toma trabajo: el kill switch está activo"
    ]


def test_unfinished_work_of_an_unwatched_repo_waits(setup: Setup) -> None:
    crashed(setup.state, setup.clock, "paused", {})
    setup.clock.advance(LEASE_TTL)
    taken = Taken()
    runner(setup, taken, found=[]).tick([watched("org/otro")])
    assert taken.resumed == []


# Aplicar una propuesta sobre la base actual


def test_a_proposal_moves_to_the_new_base(history: History) -> None:
    diff = patch(history.repo, history.tree(history.base), history.proposal)
    same = rebase(history.repo, history.base, history.base, history.proposal, diff)
    assert same == history.proposal
    moved = rebase(history.repo, history.base, history.ahead, history.proposal, diff)
    assert moved is not None
    assert history.show(moved, "app.py") == "a = 10\nb = 2\n"
    assert history.show(moved, "otro.py") == "x = 2\n"
    assert rebase(history.repo, history.base, history.clash, history.proposal, diff) is None


def test_without_the_tree_the_proposal_is_rebuilt_from_its_diff(history: History) -> None:
    diff = patch(history.repo, history.tree(history.base), history.proposal)
    gone = "1" * 40
    moved = rebase(history.repo, history.base, history.ahead, gone, diff)
    assert moved is not None
    assert history.show(moved, "app.py") == "a = 10\nb = 2\n"
    assert rebase(history.repo, history.base, history.ahead, gone, "no es un diff") is None
    # Sin la base de la propuesta (la rama se reescribió), no hay cómo aplicarla.
    assert rebase(history.repo, "2" * 40, history.ahead, history.proposal, diff) is None


# Retomar el trabajo del Coder


def outcome(
    status: Status, tree: str, diff: str = "diff", error: FraguaError | None = None
) -> Outcome:
    attempts = (Attempt("Listo", tree, PASSED),) if status is Status.SOLVED else ()
    new = NewTests.CATCH if status is Status.SOLVED else None
    return Outcome(status, "Listo", diff, ("app.py",), attempts, error, new, tree)


def solved_on(history: History, base: str, tree: str, status: Status = Status.SOLVED) -> Solution:
    issue = Issue(7, "Sumar el descuento", "cuerpo", closed=False)
    error = Cancelled("lo detuviste") if status is Status.INTERRUPTED else None
    found = outcome(status, tree, error=error)
    return Solution(Proposal(REPO, issue, base, found, Decimal("0.1"), 3), history.repo, "main")


@dataclass
class Bench:
    """Las piezas de `Coding` que tocan la copia del repo, el Coder y la CI."""

    history: History
    head: str
    solutions: list[Solution] = field(default_factory=list[Solution])
    asked: list[Retry | None] = field(default_factory=list[Retry | None])
    verified: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    verdict: Verification = PASSED
    waited: list[str] = field(default_factory=list[str])
    ci: list[CiRun] = field(default_factory=list[CiRun])

    def coding(
        self, messages: list[str], max_retries: int = 2, max_base_commits: int = 20
    ) -> Coding:
        def solve(job: Job, retry: Retry | None) -> Solution:
            self.asked.append(retry)
            return self.solutions.pop(0)

        def wait(repo: str, sha: str) -> CiRun:
            self.waited.append(sha)
            return self.ci.pop(0) if self.ci else GREEN

        def verify(job: Job, commit: str, tree: str) -> Verification:
            self.verified.append((commit, tree))
            return self.verdict

        return Coding(
            solve,
            wait,
            no_log,
            messages.append,
            max_retries,
            lambda job: (self.history.repo, self.head),
            verify,
            timedelta(days=14),
            max_base_commits,
        )


def pull_checkpoint(history: History, retries: int = 0) -> dict[str, object]:
    """Lo que quedó de una corrida que abrió el PR #12 y terminó de golpe esperando la CI."""
    saved = Saved(
        phase=Phase.PULL,
        base=history.base,
        base_branch="main",
        tree=history.proposal,
        diff=patch(history.repo, history.tree(history.base), history.proposal),
        title="Sumar el descuento",
        branch=BRANCH,
        commit="pr1",
        pull=12,
        opened=OPENED.format(number=12),
        retries=retries,
        history=[f"{n}. Falló lint." for n in range(1, retries + 1)],
    )
    return saved.model_dump(mode="json")


def resumed(
    setup: Setup,
    tmp_path: Path,
    bench: Bench,
    data: dict[str, object],
    after: timedelta = LEASE_TTL,
    max_base_commits: int = 20,
) -> Coding:
    config = config_with(tmp_path, Mode.NORMAL)
    crashed(setup.state, setup.clock, "in-progress", data)
    setup.clock.advance(after)
    item = setup.state.unfinished(setup.clock.now)[0]
    worker = bench.coding(setup.messages, max_base_commits=max_base_commits)
    assert setup.taker(config, worker=worker).resume(item, config.repo(REPO))
    return worker


def saved(setup: Setup) -> Saved:
    found = setup.state.checkpoint(KEY)
    assert found is not None
    return Saved.model_validate(found.data)


@pytest.mark.scenario("RUN-004-S1")
def test_a_pr_left_open_is_resumed_without_opening_another(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.base)
    resumed(setup, tmp_path, bench, pull_checkpoint(history))
    assert setup.writer.calls == [
        "labels",
        "estado del PR #12",
        f"comentario: {OPENED.format(number=12)} {CI_PASSED} {HUMAN} {REVIEW}",
        "in-progress->needs-human-approval",
    ]
    # Se verifica antes de seguir, aunque la base no haya cambiado.
    assert bench.verified == [(history.base, history.proposal)]
    assert bench.waited == ["pr1"]
    assert bench.asked == []


def test_a_resumed_pr_is_reviewed_with_what_was_measured(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    crashed(setup.state, setup.clock, "in-progress", pull_checkpoint(history))
    setup.clock.advance(LEASE_TTL)
    item = setup.state.unfinished(setup.clock.now)[0]
    measured = Measured({})
    bench = Bench(history, history.base, verdict=Verification("passed", "", measured))
    seen: list[tuple[int, str, str, object]] = []

    def review(
        job: Job, source: Path, base: str, tree: str, verified: Verification
    ) -> tuple[Finding, ...]:
        seen.append((job.issue.number, base, tree, verified.coverage))
        return (Finding(COVERAGE, Verdict.FAILED, "Faltan tests"),)

    worker = replace(bench.coding(setup.messages, max_retries=0), review=review)
    assert setup.taker(config, worker=worker).resume(item, config.repo(REPO))
    assert seen == [(7, history.tree(history.base), history.proposal, measured)]
    # Lo que marcan los controles al retomar se publica y se corrige como siempre.
    assert ("pr1", COVERAGE, "failure") in setup.writer.checks


@pytest.mark.scenario("CHK-002-S1")
def test_a_pr_is_brought_up_to_date_with_the_base(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.ahead)
    resumed(setup, tmp_path, bench, pull_checkpoint(history))
    update = f"commit en {BRANCH}: {UPDATE.format(branch='main')} (trae {history.ahead})"
    assert setup.writer.calls[1:3] == ["estado del PR #12", update]
    [(commit, tree)] = bench.verified
    assert commit == history.ahead
    assert history.show(tree, "app.py") == "a = 10\nb = 2\n"
    assert history.show(tree, "otro.py") == "x = 2\n"
    # El commit sigue al último del PR y trae solo el cambio de la propuesta sobre la base nueva.
    assert setup.writer.parents == ["pr1"]
    assert [change.path for change in setup.writer.pushed[0]] == ["app.py"]
    assert bench.waited == ["c0ffee"]
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"
    assert (saved(setup).base, saved(setup).tree, saved(setup).commit) == (
        history.ahead,
        tree,
        "c0ffee",
    )


@pytest.mark.scenario("CHK-002-S2")
def test_a_pr_that_no_longer_applies_is_redone_by_the_coder(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    redone = history.on(history.clash, {"app.py": "a = 1000\nb = 2\n"})
    bench = Bench(history, history.clash, [solved_on(history, history.clash, redone)])
    data = pull_checkpoint(history)
    resumed(setup, tmp_path, bench, data)
    assert bench.asked == [Retry(history.clash, None, Previous.CONFLICT, str(data["diff"]))]
    assert bench.verified == []
    redo = REDO.format(branch="main", number=7)
    assert setup.writer.calls[2] == f"commit en {BRANCH}: {redo} (trae {history.clash})"
    assert [change.path for change in setup.writer.pushed[0]] == ["app.py"]
    # El cuerpo del PR pasa a ser el informe nuevo.
    assert setup.writer.calls[3] == f"PR {BRANCH} -> main: Sumar el descuento"
    comment = setup.writer.calls[-2]
    assert (
        "Correcciones:\n1. La propuesta ya no aplicaba sobre la versión actual del repo." in comment
    )
    assert (saved(setup).retries, saved(setup).base, saved(setup).tree) == (
        1,
        history.clash,
        redone,
    )


def test_a_pr_that_fails_on_the_new_base_is_corrected(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    fixed = history.on(history.ahead, {"app.py": "a = 11\nb = 2\n"})
    bench = Bench(history, history.ahead, [solved_on(history, history.ahead, fixed)])
    bench.verdict = Verification("failed", "FAILED tests/test_app.py::test_a")
    resumed(setup, tmp_path, bench, pull_checkpoint(history))
    [retry] = bench.asked
    assert retry is not None
    assert (retry.base, retry.previous, retry.evidence) == (
        history.ahead,
        Previous.STALE,
        "FAILED tests/test_app.py::test_a",
    )
    assert retry.tree is not None
    assert history.show(retry.tree, "otro.py") == "x = 2\n"
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"


def test_a_stale_pr_without_corrections_left_goes_to_a_person(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.clash)
    resumed(setup, tmp_path, bench, pull_checkpoint(history, retries=2))
    assert bench.asked == []
    assert setup.writer.calls[-2].startswith(
        f"comentario: {OPENED.format(number=12)} {STALE_NO_RETRIES}\n\nCorrecciones:\n1."
    )
    assert setup.writer.calls[-1] == "in-progress->needs-human-decision"
    item = setup.state.item(KEY)
    assert item is not None
    assert item.data["reason"] == "stale"


@pytest.mark.parametrize(
    ("state", "text", "label", "reason"),
    [
        (PullState.MERGED, PULL_MERGED, "done", "merged"),
        (PullState.CLOSED, PULL_CLOSED, "needs-human-decision", "pull_closed"),
    ],
)
def test_a_pr_closed_while_fragua_was_stopped_is_not_touched(
    setup: Setup,
    tmp_path: Path,
    history: History,
    state: PullState,
    text: str,
    label: str,
    reason: str,
) -> None:
    setup.writer.pull = state
    bench = Bench(history, history.ahead)
    resumed(setup, tmp_path, bench, pull_checkpoint(history))
    assert setup.writer.calls[1:] == [
        "estado del PR #12",
        f"comentario: {text.format(number=12)}",
        f"in-progress->{label}",
    ]
    assert (bench.verified, bench.waited, bench.asked) == ([], [], [])
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["reason"]) == (label, reason)
    # Integrado, ya no se va a retomar; cerrado, el issue sigue abierto para una persona.
    assert (setup.state.checkpoint(KEY) is None) is (state is PullState.MERGED)


@pytest.mark.parametrize("data", [{}, {"phase": "pull", "version": 9}, {"phase": "nada"}])
def test_without_a_usable_checkpoint_the_work_starts_over(
    setup: Setup, tmp_path: Path, history: History, data: dict[str, object]
) -> None:
    bench = Bench(history, history.base, [solved_on(history, history.base, history.proposal)])
    resumed(setup, tmp_path, bench, data)
    assert bench.asked == [None]
    assert "no había avance guardado" in setup.messages[1]
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"


def coding_checkpoint(history: History) -> dict[str, object]:
    return Saved(
        phase=Phase.CODING,
        base=history.base,
        base_branch="main",
        tree=history.proposal,
        diff=patch(history.repo, history.tree(history.base), history.proposal),
    ).model_dump(mode="json")


@pytest.mark.parametrize("moved", [False, True])
def test_the_coder_continues_its_unfinished_change(
    setup: Setup, tmp_path: Path, history: History, moved: bool
) -> None:
    head = history.ahead if moved else history.base
    bench = Bench(history, head, [solved_on(history, head, history.proposal)])
    resumed(setup, tmp_path, bench, coding_checkpoint(history))
    [retry] = bench.asked
    assert retry is not None
    assert (retry.base, retry.previous) == (head, Previous.PAUSED)
    assert retry.tree is not None
    assert history.show(retry.tree, "app.py") == "a = 10\nb = 2\n"
    assert history.show(retry.tree, "otro.py") == ("x = 2\n" if moved else "x = 1\n")
    assert "el Coder sigue desde donde quedó" in setup.messages[1]


def test_an_unfinished_change_that_no_longer_applies_is_redone(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    redone = history.on(history.clash, {"app.py": "a = 1000\nb = 2\n"})
    bench = Bench(history, history.clash, [solved_on(history, history.clash, redone)])
    data = coding_checkpoint(history)
    resumed(setup, tmp_path, bench, data)
    assert bench.asked == [Retry(history.clash, None, Previous.CONFLICT, str(data["diff"]))]


@pytest.mark.scenario("CHK-001-S1")
def test_ctrl_c_while_the_coder_works_keeps_its_change(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    stopped = solved_on(history, history.base, history.proposal, Status.INTERRUPTED)
    bench = Bench(history, history.base, [stopped])
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=bench.coding(setup.messages))(marking(7), config.repo(REPO))
    found = saved(setup)
    assert (found.phase, found.base, found.tree, found.diff) == (
        Phase.CODING,
        history.base,
        history.proposal,
        "diff",
    )
    assert setup.writer.calls == ["labels", "ready-for-dev->in-progress", "in-progress->paused"]


def test_ctrl_c_before_the_coder_changed_anything_keeps_nothing(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    stopped = solved_on(history, history.base, history.tree(history.base), Status.INTERRUPTED)
    bench = Bench(history, history.base, [stopped])
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=bench.coding(setup.messages))(marking(7), config.repo(REPO))
    assert setup.state.checkpoint(KEY) == Checkpoint(KEY, {}, setup.clock.now)


def test_each_step_of_the_pr_leaves_a_checkpoint(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    stopped = solved_on(history, history.base, history.proposal, Status.INTERRUPTED)
    bench = Bench(
        history, history.base, [solved_on(history, history.base, history.proposal), stopped]
    )
    bench.ci = [red(), red()]
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=bench.coding(setup.messages))(marking(7), config.repo(REPO))
    # Ctrl+C durante la corrección: el checkpoint es el de antes, con la CI repetida.
    found = saved(setup)
    assert (found.phase, found.pull, found.branch, found.commit, found.retries) == (
        Phase.PULL,
        12,
        BRANCH,
        "c0ffee2",
        0,
    )
    assert found.history == []
    assert found.opened == OPENED.format(number=12)
    assert found.diff == patch(history.repo, history.tree(history.base), history.proposal)
    assert setup.writer.calls[-1] == "in-progress->paused"


# Las piezas de la CLI para retomar


def test_the_cli_updates_the_copy_and_checks_without_the_model(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = connected_repo(home)
    fetched: list[tuple[str, str]] = []

    def update(source: Path, url: str, branch: str, env: dict[str, str]) -> str:
        fetched.append((url, branch))
        return "base9"

    checked: list[tuple[str, str, str]] = []

    def check(
        run: RunContext, project: Project, command: str, tree: str, notify: object
    ) -> Verification:
        checked.append((project.commit, command, tree))
        return PASSED

    monkeypatch.setattr(cli, "update_source", update)
    monkeypatch.setattr(cli, "check", check)

    def nothing(*args: object) -> None:
        return None

    def token(repo: str) -> str:
        return TOKEN

    monkeypatch.setattr(cli, "_prepare_docker", nothing)
    tokens = cast(TokenCache, token)
    latest = cli._latest(tokens, home.config)  # pyright: ignore[reportPrivateUsage]
    source, head = latest(fake_job(entry))
    assert (source, head) == (home.source_of(REPO), "base9")
    assert fetched == [("https://github.com/org/tienda.git", "main")]

    verify = cli._verifier(home.config, MemoryTraceSink(), "central", 15)  # pyright: ignore[reportPrivateUsage]
    assert verify(fake_job(entry), "base9", "arbol") == PASSED
    assert checked == [("base9", "pytest", "arbol")]


def test_a_redo_that_changes_nothing_goes_to_a_person(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    # El Coder "termina" sin cambiar la versión actual: no hay nada que subir.
    same = solved_on(history, history.clash, history.tree(history.clash))
    bench = Bench(history, history.clash, [same])
    resumed(setup, tmp_path, bench, pull_checkpoint(history))
    assert setup.writer.pushed == []
    assert setup.writer.calls[-2].startswith(
        f"comentario: {OPENED.format(number=12)} {STALE_NOT_FIXED}"
    )
    assert setup.writer.calls[-1] == "in-progress->needs-human-decision"


# Commits que traen la base y estado del PR en GitHub


def test_a_commit_can_bring_in_the_base() -> None:
    api = git_api()
    PullClient(api.client(), lambda repo: TOKEN).push(
        REPO, BRANCH, "pr1", "t1", "Actualizar con main", (), merge="base2"
    )
    assert body_of(api, "POST", f"{GIT}/commits")["parents"] == ["pr1", "base2"]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"state": "open", "merged": False}, PullState.OPEN),
        ({"state": "closed", "merged": False}, PullState.CLOSED),
        ({"state": "closed", "merged": True}, PullState.MERGED),
    ],
)
def test_the_state_of_a_pr_is_read_from_github(
    reply: dict[str, object], expected: PullState
) -> None:
    api = FakeApi()
    api.on("GET", "/repos/org/tienda/pulls/12", httpx.Response(200, json=reply))
    client = PullClient(api.client(), lambda repo: TOKEN)
    assert client.state(REPO, 12) is expected
    assert RepoWriter(cast(IssueClient, None), client).pull_state(REPO, 12) is expected


@pytest.mark.scenario("RUN-004-S1")
def test_run_resumes_unfinished_work_when_it_starts(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    # Una corrida anterior lo tomó y terminó de golpe hace rato.
    crashed(WorkState(home.state / "work.db"), FakeClock(), "in-progress", {})
    monkeypatch.setattr(cli, "_http", run_api().client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Retomo org/tienda#7: Sumar el descuento" in result.output
    assert "Tomé" not in result.output


# Checkpoints viejos y trabajo que ya no se sigue


@pytest.mark.parametrize("status", ["paused", "in-progress"])
@pytest.mark.scenario("CHK-004-S1")
def test_an_issue_closed_while_fragua_was_stopped_is_not_resumed(
    setup: Setup, tmp_path: Path, status: str
) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    crashed(setup.state, setup.clock, status, {"phase": "coding"})
    setup.clock.advance(LEASE_TTL)
    setup.writer.open = False
    item = setup.state.unfinished(setup.clock.now)[0]
    worker = Resumes()
    assert setup.taker(config, worker=worker).resume(item, config.repo(REPO))
    assert worker.seen == []
    assert setup.writer.calls == ["labels", f"{status}->done"]
    found = setup.state.item(KEY)
    assert found is not None
    assert (found.state, found.data["reason"], found.data["title"]) == (
        "done",
        "closed",
        "Sumar el descuento",
    )
    assert setup.state.checkpoint(KEY) is None
    assert setup.messages[-1] == CLOSED.format(issue=f"{REPO}#7")
    assert setup.state.unfinished(setup.clock.now) == []


@pytest.mark.scenario("CHK-003-S1")
def test_a_pr_checkpoint_of_twenty_days_is_archived_and_the_issue_starts_over(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.ahead, [solved_on(history, history.ahead, history.proposal)])
    resumed(setup, tmp_path, bench, pull_checkpoint(history), after=timedelta(days=20))
    # Antes de archivar se mira el PR: si se integró, no hay nada que rehacer.
    assert setup.writer.calls[1] == "estado del PR #12"
    why = ARCHIVED_OLD.format(days=20)
    link = ARCHIVED_PULL.format(url=f"https://github.com/{REPO}/pull/12")
    assert setup.writer.calls[2] == f"comentario: {ARCHIVED.format(why=why)}{link}"
    # Empieza desde el issue, sin verificar ni rebasar lo viejo.
    assert bench.asked == [None]
    assert bench.verified == []
    assert setup.writer.calls[3].startswith(f"commit en {BRANCH}: Sumar el descuento (#7)")
    [archived] = setup.state.archived(setup.clock.now)
    assert (archived.reason, archived.data["pull"]) == ("old", 12)
    assert [e.data for e in setup.sink.events if e.event == "checkpoint_archived"] == [
        {"reason": "old", "phase": "pull"}
    ]
    # El checkpoint nuevo es el del trabajo nuevo.
    assert saved(setup).retries == 0
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"


def test_a_checkpoint_of_two_weeks_is_still_resumed(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.base)
    resumed(setup, tmp_path, bench, pull_checkpoint(history), after=timedelta(days=14))
    assert setup.state.archived(setup.clock.now - timedelta(days=30)) == []
    assert bench.verified == [(history.base, history.proposal)]


def test_an_old_unfinished_change_is_archived_on_this_machine(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    bench = Bench(history, history.base, [solved_on(history, history.base, history.proposal)])
    resumed(setup, tmp_path, bench, coding_checkpoint(history), after=timedelta(days=15))
    why = ARCHIVED_OLD.format(days=15)
    assert setup.writer.calls[1] == f"comentario: {ARCHIVED.format(why=why)}{ARCHIVED_LOCAL}"
    assert bench.asked == [None]
    assert f"archivé el avance guardado ({why})" in setup.messages[1]


@pytest.mark.parametrize(("head", "archived"), [("ahead", False), ("clash", True)])
def test_a_checkpoint_is_archived_when_the_base_moved_over_its_files(
    setup: Setup, tmp_path: Path, history: History, head: str, archived: bool
) -> None:
    commit = getattr(history, head)
    solution = solved_on(history, commit, history.on(commit, {"app.py": "a = 5\nb = 2\n"}))
    bench = Bench(history, commit, [solution])
    resumed(setup, tmp_path, bench, coding_checkpoint(history), max_base_commits=0)
    found = setup.state.archived(setup.clock.now)
    assert bool(found) is archived
    if archived:
        why = ARCHIVED_MOVED.format(branch="main", count=1)
        assert setup.writer.calls[1] == f"comentario: {ARCHIVED.format(why=why)}{ARCHIVED_LOCAL}"
        assert found[0].reason == "moved"
        assert bench.asked == [None]
    else:
        [retry] = bench.asked
        assert retry is not None
        assert retry.previous is Previous.PAUSED


def test_a_pr_restarted_from_the_issue_updates_the_same_pr(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    class Reused(FakeWriter):
        def open_draft(
            self, repo: str, branch: str, base: str, title: str, body: str
        ) -> PullRequest:
            super().open_draft(repo, branch, base, title, body)
            return PullRequest(12, f"https://github.com/{repo}/pull/12", True, reused=True)

    setup.writer = Reused()
    bench = Bench(history, history.base, [solved_on(history, history.base, history.proposal)])
    resumed(setup, tmp_path, bench, pull_checkpoint(history), after=timedelta(days=20))
    assert setup.writer.calls[-2].startswith(f"comentario: {UPDATED.format(number=12)}")


def test_how_much_the_base_moved_over_the_proposal(history: History) -> None:
    diff = patch(history.repo, history.tree(history.base), history.proposal)
    base, proposal = history.base, history.proposal
    assert changed_since(history.repo, base, base, proposal, diff) == 0
    assert changed_since(history.repo, base, history.ahead, proposal, diff) == 0
    assert changed_since(history.repo, base, history.clash, proposal, diff) == 1
    # Sin el árbol de la propuesta, se rearma con el diff.
    assert changed_since(history.repo, base, history.clash, "0" * 40, diff) == 1
    assert changed_since(history.repo, base, history.clash, "0" * 40, "no es un diff") == 0
    assert changed_since(history.repo, "f" * 40, history.clash, proposal, diff) == 0
    # Una propuesta que no cambia nada no tiene archivos que mirar.
    empty = history.tree(base)
    assert changed_since(history.repo, base, history.clash, empty, "") == 0
