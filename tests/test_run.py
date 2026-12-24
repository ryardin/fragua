import json
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from fragua.app.credentials import save as save_credentials
from fragua.app.issues import IssueClient, Marking
from fragua.app.pulls import (
    FileChange,
    LineComment,
    Merge,
    Merged,
    PullDetails,
    PullRequest,
    PullReview,
    PullState,
    Queue,
)
from fragua.app.tokens import GitHubApp, TokenCache
from fragua.cli import main as cli
from fragua.config.loader import DirectoryTree, FraguaConfig, load_pinned, load_tree
from fragua.config.models import Mode, RepoEntry
from fragua.errors import FraguaError
from fragua.github import GitHubError
from fragua.home import Home
from fragua.modes.guard import ConfigModeStore, WriteGuard
from fragua.modes.kill_switch import KillSwitch, KillSwitchActive
from fragua.obs.trace import RunContext
from fragua.run import FAILED, LEASE_TTL, GitHubWriter, Job, NotWriting, Runner, Taker, Worker
from fragua.scaffold import create_config
from fragua.state.labels import InvalidTransition, Status
from fragua.state.store import Checkpoint, Key, StaleFencingToken, WorkState
from tests.conftest import commit_all
from tests.fakes import FakeClock, FakeSwitchSource, MemoryArtifacts, MemoryTraceSink
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi, credentials, ready_api

REPO = "org/tienda"
WHEN = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
PULL = 12
"""El número de los PRs que abre el writer falso."""


def marking(number: int, actor: str = "ana", minutes: int = 0, event: int | None = None) -> Marking:
    return Marking(
        REPO,
        number,
        f"Issue {number}",
        f"issue-event:{event or number}",
        actor,
        WHEN + timedelta(minutes=minutes),
    )


def entry(mode: Mode = Mode.NORMAL, users: tuple[str, ...] = ("Ana",)) -> RepoEntry:
    return RepoEntry(name=REPO, stack="python", mode=mode, allowed_users=users)


# Cliente de issues


def issue_json(number: int, pull_request: bool = False) -> dict[str, object]:
    data: dict[str, object] = {"number": number, "title": f"Issue {number}"}
    if pull_request:
        data["pull_request"] = {"url": "x"}
    return data


def labeled(
    event_id: int, actor: str, label: str = "ready-for-dev", minute: int = 0
) -> dict[str, object]:
    return {
        "id": event_id,
        "event": "labeled",
        "actor": {"login": actor},
        "label": {"name": label},
        "created_at": (WHEN + timedelta(minutes=minute)).isoformat(),
    }


ISSUES = "/repos/org/tienda/issues"


@pytest.mark.scenario("RUN-001-S1")
def test_marked_issues_use_conditional_requests() -> None:
    api = FakeApi()

    def issues(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            json=[issue_json(7), issue_json(8, True), issue_json(9)],
            headers={"etag": 'W/"v1"'},
        )

    api.on("GET", ISSUES, issues)
    api.on(
        "GET",
        f"{ISSUES}/7/events",
        httpx.Response(
            200,
            json=[
                labeled(1, "ana", minute=1),
                labeled(2, "ana", "bug", minute=2),
                {
                    "id": 3,
                    "event": "unlabeled",
                    "actor": {"login": "ana"},
                    "label": {"name": "ready-for-dev"},
                    "created_at": WHEN.isoformat(),
                },
                labeled(4, "beto", minute=4),
            ],
        ),
    )
    api.on("GET", f"{ISSUES}/9/events", httpx.Response(200, json=[labeled(5, "ana")]))
    client = IssueClient(api.client(), lambda repo: TOKEN)

    found = client.marked(REPO)
    assert found == [
        Marking(REPO, 7, "Issue 7", "issue-event:4", "beto", WHEN + timedelta(minutes=4)),
        Marking(REPO, 9, "Issue 9", "issue-event:5", "ana", WHEN),
    ]
    query = api.seen[0].url.params
    assert (query["labels"], query["state"]) == ("ready-for-dev", "open")
    assert api.seen[0].headers["authorization"] == f"Bearer {TOKEN}"

    before = len(api.seen)
    assert client.marked(REPO) is None
    assert len(api.seen) == before + 1
    assert api.seen[-1].headers["if-none-match"] == 'W/"v1"'


def test_marking_history_is_read_across_pages() -> None:
    api = FakeApi()
    api.on("GET", ISSUES, httpx.Response(200, json=[issue_json(7)]))
    second = "https://api.github.com/repos/org/tienda/issues/7/events?page=2"

    def events(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[labeled(9, "beto")])
        return httpx.Response(
            200, json=[labeled(1, "ana")], headers={"link": f'<{second}>; rel="next"'}
        )

    api.on("GET", f"{ISSUES}/7/events", events)
    found = IssueClient(api.client(), lambda repo: TOKEN).marked(REPO)
    assert found is not None
    assert [(item.event_id, item.actor) for item in found] == [("issue-event:9", "beto")]


def test_links_to_other_hosts_are_not_followed() -> None:
    api = FakeApi()
    api.on("GET", ISSUES, httpx.Response(200, json=[issue_json(7)]))
    api.on(
        "GET",
        f"{ISSUES}/7/events",
        httpx.Response(
            200, json=[labeled(1, "ana")], headers={"link": '<https://otro.com/x>; rel="next"'}
        ),
    )
    IssueClient(api.client(), lambda repo: TOKEN).marked(REPO)
    assert all(request.url.host == "api.github.com" for request in api.seen)


def test_labels_are_created_only_if_missing() -> None:
    api = FakeApi()
    existing = [{"name": "In-Progress"}, {"name": "ready-for-dev"}, {"name": "bug"}]
    api.on("GET", "/repos/org/tienda/labels", httpx.Response(200, json=existing))
    created: list[str] = []

    def create(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        created.append(body["name"])
        return httpx.Response(422 if body["name"] == "done" else 201)

    api.on("POST", "/repos/org/tienda/labels", create)
    IssueClient(api.client(), lambda repo: TOKEN).ensure_labels(REPO)
    assert sorted(created) == sorted(
        ["ready-for-spec", "paused", "needs-human-decision", "needs-human-approval", "done"]
    )


def test_move_adds_the_new_label_before_removing_the_old() -> None:
    api = FakeApi()
    api.on("POST", f"{ISSUES}/7/labels", httpx.Response(200, json=[]))
    api.on("DELETE", f"{ISSUES}/7/labels/ready-for-dev", httpx.Response(404))
    client = IssueClient(api.client(), lambda repo: TOKEN)
    client.move(REPO, 7, Status.READY_FOR_DEV, Status.IN_PROGRESS)
    assert api.calls() == [f"POST {ISSUES}/7/labels", f"DELETE {ISSUES}/7/labels/ready-for-dev"]
    assert json.loads(api.seen[0].content) == {"labels": ["in-progress"]}

    with pytest.raises(InvalidTransition):
        client.move(REPO, 7, Status.READY_FOR_DEV, Status.DONE)
    assert len(api.seen) == 2

    api.on(
        "POST", f"{ISSUES}/7/labels", httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
    )
    with pytest.raises(GitHubError, match="límite"):
        client.move(REPO, 7, Status.READY_FOR_DEV, Status.IN_PROGRESS)


def test_token_cache_reuses_refreshes_and_revokes() -> None:
    api = ready_api()
    clock = FakeClock(datetime.now(UTC))
    tokens = TokenCache(GitHubApp(api.client(), credentials(), clock))
    assert tokens(REPO) == TOKEN
    assert tokens("Org/Tienda") == TOKEN
    assert api.calls().count("POST /app/installations/7/access_tokens") == 1

    clock.advance(timedelta(minutes=56))
    tokens(REPO)
    assert api.calls().count("POST /app/installations/7/access_tokens") == 2
    assert api.calls().count("DELETE /installation/token") == 1

    tokens.close()
    assert api.calls().count("DELETE /installation/token") == 2

    with pytest.raises(GitHubError, match="no está instalada"):
        TokenCache(GitHubApp(FakeApi().client(), credentials())).__call__(REPO)


# Vuelta de `run`


@dataclass
class FakeMarkings:
    found: list[Marking] | None = None
    asked: int = 0

    def marked(self, repo: str) -> list[Marking] | None:
        self.asked += 1
        result, self.found = self.found, None
        return result


@dataclass
class Taken:
    items: list[int] = field(default_factory=list[int])
    accept: bool = True

    def __call__(self, found: Marking, repo: RepoEntry) -> bool:
        self.items.append(found.number)
        return self.accept


def make_runner(
    state: WorkState,
    markings: FakeMarkings,
    taken: Taken,
    sink: MemoryTraceSink,
    blocked: str | None = None,
) -> tuple[Runner, list[str]]:
    messages: list[str] = []
    clock = FakeClock()

    def new_run(repo: RepoEntry, number: int) -> RunContext:
        return make_run(sink, clock, repo=repo.name, issue=number)

    return Runner(
        markings, state, taken, lambda repo: blocked, new_run, messages.append, clock
    ), messages


@pytest.fixture
def state(tmp_path: Path) -> WorkState:
    return WorkState(tmp_path / "work.db")


@pytest.mark.scenario("GH-003-S1")
def test_issues_marked_by_others_are_ignored(state: WorkState) -> None:
    sink = MemoryTraceSink()
    markings = FakeMarkings([marking(7, actor="intruso")])
    taken = Taken()
    runner, messages = make_runner(state, markings, taken, sink)
    assert runner.tick([entry()]) is None
    assert taken.items == []
    assert "Ignoré org/tienda#7: lo marcó intruso" in messages[0]
    assert "--allow intruso" in messages[0]
    assert sink.events[-1].event == "ignored_actor"
    assert sink.events[-1].data == {"event": "issue-event:7", "actor": "intruso"}

    assert runner.tick([entry()]) is None
    assert len(messages) == 1


@pytest.mark.scenario("RUN-002-S1")
def test_marked_issues_are_taken_one_at_a_time_in_order(state: WorkState) -> None:
    clock = FakeClock()
    markings = FakeMarkings(
        [marking(9, minutes=5), marking(7, actor="ANA", minutes=1), marking(8, minutes=3)]
    )
    taken = Taken()
    runner, _ = make_runner(state, markings, taken, MemoryTraceSink())
    first = runner.tick([entry()])
    assert first is not None
    assert first.number == 7
    assert taken.items == [7]
    state.first_time("issue-event:7", clock.now)
    runner.tick([entry()])
    state.first_time("issue-event:8", clock.now)
    runner.tick([entry()])
    assert taken.items == [7, 8, 9]


@pytest.mark.scenario("RUN-001-S1")
def test_no_changes_means_no_work(state: WorkState) -> None:
    markings = FakeMarkings([marking(7)])
    taken = Taken(accept=False)
    runner, _ = make_runner(state, markings, taken, MemoryTraceSink())
    assert runner.tick([entry()]) is None
    assert taken.items == [7]

    state.first_time("issue-event:7", FakeClock().now)
    taken.items.clear()
    assert runner.tick([entry()]) is None
    assert markings.asked == 2
    assert taken.items == []


@pytest.mark.scenario("RUN-005-S1")
def test_blocked_runner_says_why_and_waits(state: WorkState) -> None:
    taken = Taken()
    runner, messages = make_runner(
        state,
        FakeMarkings([marking(7), marking(8)]),
        taken,
        MemoryTraceSink(),
        "presupuesto agotado",
    )
    assert runner.tick([entry()]) is None
    assert taken.items == []
    assert messages == ["2 issues esperan, pero Fragua no toma trabajo: presupuesto agotado"]
    runner.tick([entry()])
    assert len(messages) == 2

    quiet, notes = make_runner(
        state, FakeMarkings([]), taken, MemoryTraceSink(), "presupuesto agotado"
    )
    quiet.tick([entry()])
    assert notes == []


# Tomar un issue


LEFT = "Lo deja para una persona."


@dataclass(frozen=True)
class HandsOver:
    """Un trabajo mínimo: comenta y deja el issue a una persona."""

    def work(self, job: Job) -> None:
        job.issue.comment(LEFT)
        job.issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
        job.issue.save(Status.NEEDS_HUMAN_DECISION, {"reason": "prueba"})

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        self.work(job)


@dataclass
class FakeWriter:
    calls: list[str] = field(default_factory=list[str])
    pushed: list[tuple[FileChange, ...]] = field(default_factory=list[tuple[FileChange, ...]])
    bodies: list[str] = field(default_factory=list[str])
    parents: list[str] = field(default_factory=list[str])
    commits: int = 0
    pull: PullState = PullState.OPEN
    fail_on: str = ""
    open: bool = True
    checks: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    published: list[tuple[str, str, tuple[LineComment, ...]]] = field(
        default_factory=list[tuple[str, str, tuple[LineComment, ...]]]
    )
    """Las reviews que publicó Fragua."""
    approvals: list[PullReview] = field(default_factory=list[PullReview])
    """Las reviews de personas que devuelve GitHub."""
    head: str = ""
    """La punta del PR; vacía: el último commit que subió Fragua."""
    merges: list[Merged] = field(default_factory=list[Merged])
    """Qué responde GitHub a cada intento de integrar; si se acaban, integra."""
    drafts: bool = True
    lane: Queue = field(default_factory=lambda: Queue(enabled=False, queued=False))
    """La merge queue de la rama base, vista desde el PR."""
    queued: list[str] = field(default_factory=list[str])
    """Los commits que Fragua puso en la cola."""
    pull_comments: list[str] = field(default_factory=list[str])

    def ensure_labels(self, repo: str) -> None:
        self.calls.append("labels")

    def move(self, repo: str, number: int, current: Status, target: Status) -> None:
        if f"{current}->{target}" == self.fail_on:
            raise FraguaError("GitHub no responde")
        self.calls.append(f"{current}->{target}")

    def comment(self, repo: str, number: int, body: str) -> None:
        if number == PULL:
            # Los comentarios en el PR van aparte: los del issue cuentan la historia.
            self.pull_comments.append(body)
        else:
            self.calls.append(f"comentario: {body}")

    def push(
        self,
        repo: str,
        branch: str,
        base_commit: str,
        base_tree: str,
        message: str,
        changes: Sequence[FileChange],
        merge: str | None = None,
    ) -> str:
        self.calls.append(f"commit en {branch}: {message}" + (f" (trae {merge})" if merge else ""))
        self.pushed.append(tuple(changes))
        self.parents.append(base_commit)
        self.commits += 1
        return "c0ffee" if self.commits == 1 else f"c0ffee{self.commits}"

    def open_draft(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        self.calls.append(f"PR {branch} -> {base}: {title}")
        self.bodies.append(body)
        return PullRequest(PULL, f"https://github.com/{repo}/pull/{PULL}", draft=True)

    def pull_state(self, repo: str, number: int) -> PullState:
        self.calls.append(f"estado del PR #{number}")
        return self.pull

    def issue_open(self, repo: str, number: int) -> bool:
        return self.open

    def check_run(
        self, repo: str, sha: str, name: str, conclusion: str, title: str, summary: str
    ) -> None:
        self.checks.append((sha, name, conclusion))

    def review(
        self, repo: str, number: int, sha: str, body: str, comments: Sequence[LineComment]
    ) -> None:
        self.calls.append(f"revisión del PR #{number} en {sha}")
        self.published.append((sha, body, tuple(comments)))

    def pull_details(self, repo: str, number: int) -> PullDetails:
        last = "c0ffee" if self.commits <= 1 else f"c0ffee{self.commits}"
        return PullDetails(self.pull, self.head or last, self.drafts)

    def reviews(self, repo: str, number: int) -> list[PullReview]:
        return list(self.approvals)

    def ready(self, repo: str, number: int) -> None:
        self.drafts = False

    def merge(self, repo: str, number: int, sha: str, title: str) -> Merged:
        self.calls.append(f"integrar el PR #{number} en {sha}: {title}")
        return self.merges.pop(0) if self.merges else Merged(Merge.MERGED)

    def delete_branch(self, repo: str, branch: str) -> None:
        self.calls.append(f"borrar {branch}")

    def queue(self, repo: str, number: int) -> Queue:
        return self.lane

    def enqueue(self, repo: str, number: int, sha: str) -> Merged:
        self.calls.append(f"a la cola el PR #{number} en {sha}")
        self.queued.append(sha)
        return self.merges.pop(0) if self.merges else Merged(Merge.QUEUED)


@dataclass
class Setup:
    state: WorkState
    writer: FakeWriter
    sink: MemoryTraceSink
    clock: FakeClock
    messages: list[str]
    tokens: list[str]

    def taker(
        self,
        config: FraguaConfig,
        switch: FakeSwitchSource | None = None,
        worker: Worker | None = None,
        renew_every: float = 3600,
    ) -> Taker:
        guard = WriteGuard(
            ConfigModeStore(config), KillSwitch([switch or FakeSwitchSource()]), MemoryArtifacts()
        )

        @contextmanager
        def writer_for(repo: str) -> Generator[GitHubWriter]:
            self.tokens.append("emitido")
            try:
                yield self.writer
            finally:
                self.tokens.append("revocado")

        def new_run(repo: RepoEntry, number: int) -> RunContext:
            return make_run(self.sink, self.clock, repo=repo.name, issue=number)

        return Taker(
            self.state,
            writer_for,
            guard,
            worker or HandsOver(),
            new_run,
            self.clock,
            "esta",
            self.messages.append,
            renew_every,
        )


@pytest.fixture
def setup(state: WorkState) -> Setup:
    return Setup(state, FakeWriter(), MemoryTraceSink(), FakeClock(), [], [])


def config_with(tmp_path: Path, mode: Mode) -> FraguaConfig:
    create_config(tmp_path / "config")
    (tmp_path / "config" / "repos.yaml").write_text(
        f"schema_version: 1\nrepos:\n  - {{ name: {REPO}, stack: python, mode: {mode.value} }}\n",
        encoding="utf-8",
    )
    return load_tree(DirectoryTree(tmp_path / "config"))


def test_taking_an_issue_marks_it_and_leaves_it_to_a_person(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    assert setup.taker(config)(marking(7), config.repo(REPO))
    assert setup.writer.calls == [
        "labels",
        "ready-for-dev->in-progress",
        f"comentario: {LEFT}",
        "in-progress->needs-human-decision",
    ]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.state, item.version) == ("needs-human-decision", 2)
    assert setup.state.seen("issue-event:7")
    assert setup.tokens == ["emitido", "revocado"]
    assert setup.state.acquire(Key.of(REPO, 7), "otra", timedelta(minutes=1), setup.clock.now)
    events = [event.event for event in setup.sink.events]
    assert events[0] == "issue_taken"
    assert events.count("effect_executed") == 4
    assert setup.messages == ["Tomé org/tienda#7: Issue 7"]

    # Una persona lo vuelve a marcar: es otro evento y se toma otra vez.
    setup.clock.advance(timedelta(minutes=2))
    assert setup.taker(config)(marking(7, event=70), config.repo(REPO))
    final = setup.state.item(Key.of(REPO, 7))
    assert final is not None
    assert final.version == 4


@dataclass(frozen=True)
class LosesItsLease:
    """Mientras trabaja, el lease vence y otra corrida toma el issue."""

    setup: "Setup"

    def work(self, job: Job) -> None:
        self.setup.clock.advance(LEASE_TTL + timedelta(seconds=1))
        assert self.setup.state.acquire(
            job.issue.lease.key, "otra", LEASE_TTL, self.setup.clock.now
        )
        job.issue.comment("tarde")

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        self.work(job)


@pytest.mark.scenario("STATE-002-S1")
def test_a_run_that_lost_the_issue_does_not_write_to_github(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    taker = setup.taker(config, worker=LosesItsLease(setup))
    with pytest.raises(StaleFencingToken):
        taker(marking(7), config.repo(REPO))
    assert setup.writer.calls == ["labels", "ready-for-dev->in-progress"]
    events = [event.event for event in setup.sink.events]
    assert "stale_fencing_token" in events
    # Perder el issue no es una falla del trabajo: no se avisa ni se intenta dejarlo a nadie.
    assert "work_failed" not in events
    assert not any("No pude terminar" in message for message in setup.messages)
    assert setup.tokens == ["emitido", "revocado"]


@pytest.mark.scenario("STATE-001-S1")
def test_an_issue_held_by_another_run_is_left_alone(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    assert setup.state.acquire(Key.of(REPO, 7), "otra", timedelta(minutes=5), setup.clock.now)
    assert not setup.taker(config)(marking(7), config.repo(REPO))
    assert setup.writer.calls == []
    assert setup.tokens == []
    assert "otra corrida" in setup.messages[0]


def test_nothing_is_written_outside_normal_mode(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.PROPOSALS_ONLY)
    with pytest.raises(NotWriting):
        setup.taker(config)(marking(7), config.repo(REPO))
    assert setup.writer.calls == []
    assert not setup.state.seen("issue-event:7")
    assert setup.tokens == ["emitido", "revocado"]
    assert setup.state.acquire(Key.of(REPO, 7), "otra", timedelta(minutes=5), setup.clock.now)


def test_kill_switch_stops_writes_and_frees_the_issue(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    with pytest.raises(KillSwitchActive):
        setup.taker(config, FakeSwitchSource("simulacro"))(marking(7), config.repo(REPO))
    assert setup.writer.calls == []
    assert setup.state.acquire(Key.of(REPO, 7), "otra", timedelta(minutes=5), setup.clock.now)


# CLI


def configured(home: Home, repos: str) -> None:
    create_config(home.config)
    (home.config / "repos.yaml").write_text(f"schema_version: 1\nrepos:\n{repos}", encoding="utf-8")
    commit_all(home.config, "repos")


NORMAL = f"  - {{ name: {REPO}, stack: python, mode: normal, allowed_users: [ana] }}\n"


def run_api() -> FakeApi:
    api = ready_api()
    api.on("GET", ISSUES, httpx.Response(200, json=[issue_json(7)], headers={"etag": '"e"'}))
    api.on("GET", f"{ISSUES}/7/events", httpx.Response(200, json=[labeled(11, "ana")]))
    api.on("GET", "/repos/org/tienda/labels", httpx.Response(200, json=[]))
    api.on("POST", "/repos/org/tienda/labels", httpx.Response(201))
    api.on("POST", f"{ISSUES}/7/labels", httpx.Response(200, json=[]))
    api.on("DELETE", f"{ISSUES}/7/labels/ready-for-dev", httpx.Response(200, json=[]))
    api.on("DELETE", f"{ISSUES}/7/labels/in-progress", httpx.Response(200, json=[]))
    api.on("POST", f"{ISSUES}/7/comments", httpx.Response(201))
    api.on("GET", f"{ISSUES}/7", httpx.Response(200, json={"state": "open"}))
    api.on("GET", "/repos/org/tienda/git/matching-refs/heads/agent/", httpx.Response(200, json=[]))
    return api


@pytest.fixture(autouse=True)
def model_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    def ready(*args: object) -> str:
        return "anthropic/modelo"

    monkeypatch.setattr(cli, "check_role", ready)


@pytest.fixture(autouse=True)
def docker_clean(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str]]:
    """Al arrancar, `run` busca contenedores de corridas anteriores: acá no hay Docker."""
    asked: list[frozenset[str]] = []

    def sweep(alive: frozenset[str]) -> int:
        asked.append(alive)
        return 0

    monkeypatch.setattr(cli, "sweep", sweep)
    return asked


def test_run_takes_a_marked_issue(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    api = run_api()
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Mirando org/tienda cada 60 segundos" in result.output
    assert "Tomé org/tienda#7: Issue 7" in result.output
    # El repo no tiene copia local: el trabajo falla y el issue queda para una persona.
    assert "No pude terminar org/tienda#7: falta completar la conexión" in result.output
    calls = api.calls()
    assert calls.count(f"POST {ISSUES}/7/comments") == 1
    comment = next(r for r in api.seen if r.url.path == f"{ISSUES}/7/comments")
    assert json.loads(comment.content) == {"body": FAILED}
    assert json.loads(
        next(r.content for r in api.seen if r.url.path.endswith("/7/labels") and r.method == "POST")
    ) == {"labels": ["in-progress"]}
    # Un token para consultar y otro para la corrida, y los dos revocados.
    assert calls.count("POST /app/installations/7/access_tokens") == 2
    assert calls.count("DELETE /installation/token") == 2
    assert TOKEN not in result.output

    again = CliRunner().invoke(cli.app, ["run", "--once"])
    assert again.exit_code == 0
    assert "Tomé" not in again.output


def test_run_needs_the_app_and_a_normal_repo(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    configured(home, f"  - {{ name: {REPO}, stack: python }}\n")
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code != 0
    assert "fragua app create" in f"{result.output}{result.exception}"

    save_credentials(home.secrets, credentials())
    monkeypatch.setattr(cli, "_http", FakeApi().client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code != 0
    assert "fragua mode set owner/repo normal" in f"{result.output}{result.exception}"


def test_run_does_not_start_without_the_model(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    api = run_api()
    monkeypatch.setattr(cli, "_http", api.client)

    def missing(*args: object) -> str:
        raise FraguaError("falta la credencial del modelo: ejecutá `ant auth login`")

    monkeypatch.setattr(cli, "check_role", missing)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code != 0
    assert "falta la credencial del modelo" in f"{result.output}{result.exception}"
    # No consultó ni tomó ningún issue.
    assert api.seen == []


def test_run_survives_github_errors(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    api = run_api()
    api.on("GET", ISSUES, httpx.Response(502))
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "502" in result.output
    assert "Vuelvo a probar" in result.output


@pytest.mark.scenario("MRG-004-S1")
def test_mode_set_normal_needs_the_app_and_reports_protections(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured(home, f"  - {{ name: {REPO}, stack: python, allowed_users: [ana] }}\n")
    result = CliRunner().invoke(cli.app, ["mode", "set", REPO, "normal"])
    assert result.exit_code != 0
    assert "fragua app create" in f"{result.output}{result.exception}"

    save_credentials(home.secrets, credentials())
    monkeypatch.setattr(cli, "_http", FakeApi().client)
    result = CliRunner().invoke(cli.app, ["mode", "set", REPO, "normal"])
    assert result.exit_code != 0
    assert "installations/new" in f"{result.output}{result.exception}"
    assert load_pinned(home.config).config.repo(REPO).mode is Mode.PROPOSALS_ONLY

    api = ready_api(
        **{
            "GET /repos/org/tienda/branches/main": httpx.Response(200, json={"protected": False}),
            "GET /repos/org/tienda/rules/branches/main": httpx.Response(200, json=[]),
            "GET /repos/org/tienda/labels": httpx.Response(200, json=[{"name": "bug"}]),
            "POST /repos/org/tienda/labels": httpx.Response(201),
        }
    )
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["mode", "set", REPO, "normal"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "quedó en modo normal" in result.output
    assert api.calls().count("POST /repos/org/tienda/labels") == 7
    assert "incluida `ready-for-dev`" in result.output
    assert api.calls()[-1] == "DELETE /installation/token"
    assert "A la rama main le falta" in result.output
    assert "Pueden marcar issues con `ready-for-dev`: ana" in result.output
    assert load_pinned(home.config).config.repo(REPO).mode is Mode.NORMAL

    result = CliRunner().invoke(cli.app, ["mode", "set", REPO, "solo-propuestas"])
    assert result.exit_code == 0
    assert load_pinned(home.config).config.repo(REPO).mode is Mode.PROPOSALS_ONLY

    result = CliRunner().invoke(cli.app, ["mode", "set", "org/otro", "solo-propuestas"])
    assert result.exit_code != 0
    assert "no está conectado" in f"{result.output}{result.exception}"
