"""Integración: la aprobación vale para el diff que se vio, y Fragua integra de a un PR."""

import json
from dataclasses import replace
from pathlib import Path
from typing import cast

import httpx
import pytest

from fragua.app.checks import Check, CheckState, CiResult, CiRun
from fragua.app.issues import Marking
from fragua.app.pulls import (
    Merge,
    Merged,
    PullClient,
    PullDetails,
    PullReview,
    PullState,
    Queue,
)
from fragua.app.tokens import TokenCache
from fragua.cli import main as cli
from fragua.config.loader import DirectoryTree, FraguaConfig, load_tree
from fragua.config.models import Mode, RepoEntry
from fragua.errors import FraguaError
from fragua.github import GitHubError
from fragua.gitio import git
from fragua.merge import approval, has_news, own_patch, same_change
from fragua.run import LEASE_TTL, REPO_LOCK, Job, Runner, Taker
from fragua.scaffold import create_config
from fragua.state.store import Item, Key, WorkState
from fragua.work import (
    BASE_MOVING,
    CI_FAILED,
    CLOSED_WAITING,
    INTEGRATED,
    INTEGRATED_QUEUE,
    LEFT_QUEUE,
    LEFT_QUEUE_NO_RETRIES,
    MERGED_OUTSIDE,
    OPENED,
    QUEUED,
    STALE_APPROVAL,
    Coding,
    Saved,
)
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi
from tests.test_resume import (
    BRANCH,
    KEY,
    Bench,
    History,
    crashed,
    pull_checkpoint,
)
from tests.test_resume import (
    history as history,  # pyright: ignore[reportUnusedImport] - fixture
)
from tests.test_run import REPO, FakeWriter, Setup
from tests.test_work import PULLS, fake_job


def alike(source: Path, base: str, approved: str, head: str) -> bool:
    return True


def different(source: Path, base: str, approved: str, head: str) -> bool:
    return False


class NoMarks:
    def marked(self, repo: str) -> list[Marking]:
        return []


RED = CiRun(CiResult.FAILED, (Check("tests", CheckState.FAILED, "u"),))


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(
        WorkState(tmp_path / "work.db"), FakeWriter(), MemoryTraceSink(), FakeClock(), [], []
    )


def review(user: str, state: str, commit: str = "pr1", number: int = 0) -> PullReview:
    return PullReview(number, user, state, commit)


def numbered(*reviews: PullReview) -> list[PullReview]:
    return [replace(item, id=index + 1) for index, item in enumerate(reviews)]


def allowed(user: str) -> bool:
    return user.lower() in {"ana", "beto"}


# --- Quién aprobó


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([review("ana", "APPROVED")], ("ana", "pr1")),
        ([review("Ana", "APPROVED")], ("Ana", "pr1")),
        ([review("zoe", "APPROVED")], None),
        ([review("ana", "COMMENTED")], None),
        ([review("ana", "APPROVED"), review("ana", "COMMENTED", "pr2")], ("ana", "pr1")),
        ([review("ana", "APPROVED"), review("ana", "CHANGES_REQUESTED", "pr2")], None),
        ([review("ana", "CHANGES_REQUESTED"), review("ana", "APPROVED", "pr2")], ("ana", "pr2")),
        ([review("ana", "APPROVED"), review("beto", "CHANGES_REQUESTED")], None),
        ([review("ana", "APPROVED"), review("zoe", "CHANGES_REQUESTED")], ("ana", "pr1")),
        ([review("ana", "APPROVED"), review("ana", "DISMISSED")], None),
        ([review("Ana", "APPROVED"), review("ana", "CHANGES_REQUESTED", "pr2")], None),
        # La misma persona escrita distinto: cuenta su última decisión.
        ([review("ana", "CHANGES_REQUESTED"), review("Ana", "APPROVED", "pr2")], ("Ana", "pr2")),
        ([review("ana", "APPROVED"), review("beto", "APPROVED", "pr2")], ("beto", "pr2")),
        ([review("beto", "APPROVED", "pr2"), review("ana", "APPROVED")], ("ana", "pr1")),
        ([], None),
    ],
)
def test_who_approved(reviews: list[PullReview], expected: tuple[str, str] | None) -> None:
    found = approval(numbered(*reviews), allowed)
    assert (None if found is None else (found.user, found.commit)) == expected


def test_the_approval_says_which_review_it_was() -> None:
    found = approval(numbered(review("zoe", "APPROVED"), review("ana", "APPROVED")), allowed)
    assert found is not None
    assert found.review == 2


def test_news_is_a_change_of_state_or_a_new_approval() -> None:
    open_pull = PullDetails(PullState.OPEN, "pr1", draft=False)
    approved = numbered(review("ana", "APPROVED"))
    assert has_news(replace(open_pull, state=PullState.MERGED), [], allowed, None)
    assert has_news(replace(open_pull, state=PullState.CLOSED), [], allowed, None)
    assert not has_news(open_pull, [], allowed, None)
    assert has_news(open_pull, approved, allowed, None)
    # Una aprobación que ya se vio que no valía no vuelve a ser novedad.
    assert not has_news(open_pull, approved, allowed, 1)
    assert has_news(open_pull, approved, allowed, 7)


# --- El diff propio


@pytest.fixture
def branches(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Una base, un PR sobre ella, la base que avanza y el PR actualizado con un merge."""
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8", newline="\n")
    (repo / "otro.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    base = commit_all(repo, "base")
    git(repo, "checkout", "-q", "-b", "pr")
    (repo / "app.py").write_text("a = 10\n", encoding="utf-8", newline="\n")
    approved = commit_all(repo, "propuesta")
    git(repo, "checkout", "-q", "--detach", base)
    (repo / "otro.py").write_text("x = 2\n", encoding="utf-8", newline="\n")
    ahead = commit_all(repo, "avanza")
    git(repo, "checkout", "-q", "pr")
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    git(repo, *identity, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", ahead)
    updated = git(repo, "rev-parse", "HEAD").strip()
    (repo / "app.py").write_text("a = 11\n", encoding="utf-8", newline="\n")
    changed = commit_all(repo, "otro cambio")
    commits = {"base": base, "approved": approved, "ahead": ahead, "updated": updated}
    return repo, {**commits, "changed": changed}


@pytest.mark.scenario("MRG-003-S2")
def test_bringing_the_base_keeps_the_approval(branches: tuple[Path, dict[str, str]]) -> None:
    repo, c = branches
    assert same_change(repo, c["ahead"], c["approved"], c["updated"])
    assert own_patch(repo, c["ahead"], c["approved"]) == own_patch(repo, c["ahead"], c["updated"])


@pytest.mark.scenario("MRG-003-S1")
def test_changing_the_code_invalidates_the_approval(
    branches: tuple[Path, dict[str, str]],
) -> None:
    repo, c = branches
    assert not same_change(repo, c["ahead"], c["approved"], c["changed"])
    assert same_change(repo, c["ahead"], c["changed"], c["changed"])


def test_a_commit_without_changes_has_no_patch(branches: tuple[Path, dict[str, str]]) -> None:
    repo, c = branches
    assert own_patch(repo, c["ahead"], c["base"]) == ""
    assert own_patch(repo, c["ahead"], c["approved"]) != ""


# --- En `fragua run`


def config_for(tmp_path: Path) -> FraguaConfig:
    create_config(tmp_path / "config")
    (tmp_path / "config" / "repos.yaml").write_text(
        f"schema_version: 1\nrepos:\n"
        f"  - {{ name: {REPO}, stack: python, mode: normal, allowed_users: [ana] }}\n",
        encoding="utf-8",
    )
    return load_tree(DirectoryTree(tmp_path / "config"))


def waiting(setup: Setup, history: History) -> None:
    """El issue 7 con su PR #12 abierto, esperando aprobación."""
    crashed(setup.state, setup.clock, "needs-human-approval", pull_checkpoint(history))
    setup.clock.advance(LEASE_TTL)
    setup.writer.head = "pr1"


def integrate(setup: Setup, tmp_path: Path, worker: Coding) -> Taker:
    config = config_for(tmp_path)
    taker = replace(setup.taker(config, worker=worker), integrator=worker)
    [item] = setup.state.waiting("needs-human-approval", setup.clock.now)
    assert taker.integrate(item, config.repo(REPO))
    return taker


def state(setup: Setup) -> str:
    item = setup.state.item(KEY)
    assert item is not None
    return item.state


@pytest.mark.scenario("MRG-001-S1")
def test_an_approved_pr_is_integrated(setup: Setup, tmp_path: Path, history: History) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    bench = Bench(history, history.base)
    integrate(setup, tmp_path, bench.coding(setup.messages))
    calls = setup.writer.calls
    assert calls.index("needs-human-approval->in-progress") < calls.index(
        "integrar el PR #12 en pr1: Sumar el descuento (#7)"
    )
    assert calls[-3:] == [
        f"comentario: {INTEGRATED.format(number=12, user='ana')}",
        "in-progress->done",
        f"borrar {BRANCH}",
    ]
    assert not setup.writer.drafts
    # La base no avanzó: lo verificado y la CI de antes siguen valiendo.
    assert (bench.verified, bench.waited) == ([], [])
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["reason"], item.data["approved_by"]) == ("done", "merged", "ana")
    assert setup.state.checkpoint(KEY) is None
    assert setup.state.acquire(Key.of(REPO, REPO_LOCK), "otra", LEASE_TTL, setup.clock.now)


def test_without_approval_nothing_changes(setup: Setup, tmp_path: Path, history: History) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("zoe", "APPROVED"), review("ana", "COMMENTED"))
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    assert state(setup) == "needs-human-approval"


def test_a_pr_merged_outside_fragua_ends_the_issue(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.pull = PullState.MERGED
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-2:] == [
        f"comentario: {MERGED_OUTSIDE.format(number=12)}",
        "needs-human-approval->done",
    ]
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["reason"]) == ("done", "merged_outside")
    assert setup.state.checkpoint(KEY) is None


def test_a_closed_pr_goes_to_a_person(setup: Setup, tmp_path: Path, history: History) -> None:
    waiting(setup, history)
    setup.writer.pull = PullState.CLOSED
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-3:] == [
        f"comentario: {CLOSED_WAITING.format(number=12)}",
        "needs-human-approval->in-progress",
        "in-progress->needs-human-decision",
    ]


def test_when_the_base_moved_the_pr_is_updated_and_verified_first(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    bench = Bench(history, history.ahead)
    compared: list[tuple[str, str, str]] = []

    def same(source: Path, base: str, approved: str, head: str) -> bool:
        compared.append((base, approved, head))
        return True

    worker = replace(bench.coding(setup.messages), same=same)
    integrate(setup, tmp_path, worker)
    # Se actualizó con la base, se verificó y se esperó la CI sobre ese commit.
    assert any(call.startswith(f"commit en {BRANCH}") for call in setup.writer.calls)
    assert setup.writer.parents[-1] == "pr1"
    assert bench.verified
    assert bench.waited == ["c0ffee"]
    assert compared == [(history.ahead, "pr1", "c0ffee")]
    assert "integrar el PR #12 en c0ffee: Sumar el descuento (#7)" in setup.writer.calls
    assert state(setup) == "done"


def test_an_approval_for_other_code_is_not_used(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED", "viejo"))
    worker = replace(
        Bench(history, history.base).coding(setup.messages),
        same=different,
    )
    integrate(setup, tmp_path, worker)
    assert setup.writer.pull_comments == [STALE_APPROVAL.format(user="ana")]
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["approval_seen"]) == ("needs-human-approval", 1)
    # La misma aprobación no vuelve a ser novedad.
    details = setup.writer.pull_details(REPO, 12)
    assert not has_news(details, setup.writer.approvals, allowed, item.data["approval_seen"])


def test_the_approved_commits_are_fetched_before_comparing(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED", "viejo"))
    fetched: list[tuple[str, ...]] = []

    def fetching(job: Job, source: Path, commits: tuple[str, ...]) -> None:
        fetched.append(commits)

    worker = replace(
        Bench(history, history.base).coding(setup.messages),
        fetch=fetching,
        same=alike,
    )
    integrate(setup, tmp_path, worker)
    assert fetched == [("viejo", "pr1")]


def test_if_the_base_keeps_moving_it_tries_again_later(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    repo = history.repo
    git(repo, "checkout", "-q", "--detach", history.ahead)
    newer: list[str] = []
    for value in ("3", "4"):
        (repo / "otro.py").write_text(f"x = {value}\n", encoding="utf-8", newline="\n")
        newer.append(commit_all(repo, f"avanza {value}"))
    # Cada vez que mira, la base ya avanzó otra vez.
    heads = iter([history.base, history.ahead, history.ahead, newer[0], newer[0], newer[1]])

    def latest(job: Job) -> tuple[Path, str]:
        return repo, next(heads)

    worker = replace(
        Bench(history, history.base).coding(setup.messages),
        latest=latest,
        same=alike,
    )
    integrate(setup, tmp_path, worker)
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    assert setup.writer.calls[-2:] == [
        f"comentario: {BASE_MOVING.format(branch='main', number=12)}",
        "in-progress->needs-human-approval",
    ]


def test_github_refusing_the_merge_goes_to_a_person(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.merges = [Merged(Merge.REFUSED, "Squash merges are not allowed")]
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-2:] == [
        "comentario: GitHub no dejó integrar el PR #12: Squash merges are not allowed. "
        "Lo deja para que decida una persona.",
        "in-progress->needs-human-decision",
    ]


def test_a_pr_that_changed_while_merging_waits_again(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.merges = [Merged(Merge.MOVED)]
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"
    assert state(setup) == "needs-human-approval"


def test_a_failing_ci_after_updating_goes_the_usual_way(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    bench = Bench(history, history.ahead, ci=[RED, RED, RED])
    # Aunque la aprobación valiera para el código, con la CI en rojo no se integra.
    worker = replace(bench.coding(setup.messages, max_retries=0), same=alike)
    integrate(setup, tmp_path, worker)
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    assert setup.writer.calls[-2].startswith(f"comentario: {OPENED.format(number=12)} {CI_FAILED}")
    assert state(setup) == "needs-human-decision"


def test_an_approval_already_seen_is_not_looked_at_again(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    crashed(setup.state, setup.clock, "needs-human-approval", pull_checkpoint(history))
    lease = setup.state.acquire(KEY, "vieja", LEASE_TTL, setup.clock.now)
    assert lease is None
    setup.clock.advance(LEASE_TTL)
    lease = setup.state.acquire(KEY, "vieja", LEASE_TTL, setup.clock.now)
    assert lease is not None
    data = {"pull": 12, "approval_seen": 1}
    setup.state.save(lease, "needs-human-approval", data, 1, setup.clock.now)
    setup.state.release(lease)
    setup.writer.head = "pr1"
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    assert "needs-human-approval->in-progress" not in setup.writer.calls


def test_a_read_error_leaves_the_pr_waiting(
    setup: Setup, tmp_path: Path, history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting(setup, history)

    def broken(repo: str, number: int) -> PullDetails:
        raise GitHubError("no se pudo leer el PR #12: GitHub respondió 502")

    monkeypatch.setattr(setup.writer, "pull_details", broken)
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert state(setup) == "needs-human-approval"
    assert not any("->" in call for call in setup.writer.calls)
    assert setup.messages[-1].endswith("GitHub respondió 502")


def test_one_integration_at_a_time_per_repo(setup: Setup, tmp_path: Path, history: History) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    assert setup.state.acquire(Key.of(REPO, REPO_LOCK), "otra", LEASE_TTL, setup.clock.now)
    config = config_for(tmp_path)
    worker = Bench(history, history.base).coding(setup.messages)
    taker = replace(setup.taker(config, worker=worker), integrator=worker)
    [item] = setup.state.waiting("needs-human-approval", setup.clock.now)
    assert not taker.integrate(item, config.repo(REPO))
    assert setup.messages[-1] == f"Otra corrida está integrando en {REPO}: espero."
    assert state(setup) == "needs-human-approval"


def test_without_an_integrator_nothing_is_integrated(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    config = config_for(tmp_path)
    [item] = setup.state.waiting("needs-human-approval", setup.clock.now)
    assert not setup.taker(config).integrate(item, config.repo(REPO))


def test_the_runner_integrates_only_prs_with_news(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    config = config_for(tmp_path)
    repo = config.repo(REPO)
    integrated: list[int] = []
    news = [False, True]

    def integrate_one(item: object, repo: object) -> bool:
        integrated.append(7)
        return True

    runner = Runner(
        markings=NoMarks(),
        state=setup.state,
        take=lambda marking, repo: False,
        blocked=lambda repo: None,
        new_run=lambda repo, number: make_run(setup.sink, setup.clock),
        notify=setup.messages.append,
        clock=setup.clock,
        news=lambda item, repo: news.pop(0),
        integrate=integrate_one,
    )
    assert runner.tick([repo]) is None
    assert integrated == []
    found = runner.tick([repo])
    assert found is not None
    assert (found.number, found.title, integrated) == (7, "Sumar el descuento", [7])


def test_a_blocked_repo_is_not_integrated(setup: Setup, tmp_path: Path, history: History) -> None:
    waiting(setup, history)
    config = config_for(tmp_path)
    runner = Runner(
        markings=NoMarks(),
        state=setup.state,
        take=lambda marking, repo: False,
        blocked=lambda repo: "el kill switch está activo",
        new_run=lambda repo, number: make_run(setup.sink, setup.clock),
        notify=setup.messages.append,
        clock=setup.clock,
        news=lambda item, repo: True,
        integrate=lambda item, repo: pytest.fail("no debía integrar"),
    )
    assert runner.tick([config.repo(REPO)]) is None


# --- El cliente de GitHub


def pull_json(state: str = "open", draft: bool = True, merged: bool = False) -> dict[str, object]:
    return {
        "node_id": "PR_1",
        "state": state,
        "draft": draft,
        "merged": merged,
        "head": {"sha": "c0ffee"},
    }


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (pull_json(), PullDetails(PullState.OPEN, "c0ffee", draft=True)),
        (pull_json("closed", draft=False), PullDetails(PullState.CLOSED, "c0ffee", draft=False)),
        (pull_json("closed", merged=True), PullDetails(PullState.MERGED, "c0ffee", draft=True)),
    ],
)
def test_the_pr_details(reply: dict[str, object], expected: PullDetails) -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=reply))
    assert PullClient(api.client(), lambda repo: TOKEN).details(REPO, 12) == expected


def test_reviews_keep_their_order_and_skip_the_incomplete() -> None:
    api = FakeApi()
    reviews = [
        {"id": 1, "user": {"login": "ana"}, "state": "APPROVED", "commit_id": "a"},
        {"id": 2, "user": None, "state": "APPROVED", "commit_id": "b"},
        {"id": 3, "user": {"login": "beto"}, "state": "PENDING"},
        {"id": 4, "user": {"login": "beto"}, "state": "CHANGES_REQUESTED", "commit_id": "c"},
    ]
    api.on("GET", f"{PULLS}/12/reviews", httpx.Response(200, json=reviews))
    found = PullClient(api.client(), lambda repo: TOKEN).reviews(REPO, 12)
    assert found == [
        PullReview(1, "ana", "APPROVED", "a"),
        PullReview(4, "beto", "CHANGES_REQUESTED", "c"),
    ]
    assert api.seen[-1].url.params["per_page"] == "100"


def test_ready_for_review_goes_through_graphql() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json()))
    api.on("POST", "/graphql", httpx.Response(200, json={"data": {}}))
    PullClient(api.client(), lambda repo: TOKEN).ready(REPO, 12)
    sent = json.loads(api.seen[-1].content)
    assert sent["variables"] == {"id": "PR_1"}
    assert "markPullRequestReadyForReview" in sent["query"]


def test_a_pr_that_is_not_a_draft_is_left_alone() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json(draft=False)))
    PullClient(api.client(), lambda repo: TOKEN).ready(REPO, 12)
    assert [request.url.path for request in api.seen] == [f"{PULLS}/12"]


def test_graphql_errors_are_errors() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json()))
    api.on("POST", "/graphql", httpx.Response(200, json={"errors": [{"message": "no"}]}))
    with pytest.raises(FraguaError, match="sacar de borrador el PR #12"):
        PullClient(api.client(), lambda repo: TOKEN).ready(REPO, 12)


@pytest.mark.parametrize(
    ("status", "reply", "expected"),
    [
        (200, {"merged": True}, Merged(Merge.MERGED)),
        (409, {"message": "Head branch was modified"}, Merged(Merge.MOVED)),
        (
            405,
            {"message": "Squash merges are not allowed"},
            Merged(Merge.REFUSED, "Squash merges are not allowed"),
        ),
        (422, {"oops": 1}, Merged(Merge.REFUSED)),
    ],
)
def test_merging(status: int, reply: dict[str, object], expected: Merged) -> None:
    api = FakeApi()
    api.on("PUT", f"{PULLS}/12/merge", httpx.Response(status, json=reply))
    found = PullClient(api.client(), lambda repo: TOKEN).merge(REPO, 12, "c0ffee", "Título (#7)")
    assert found == expected
    assert json.loads(api.seen[-1].content) == {
        "sha": "c0ffee",
        "merge_method": "squash",
        "commit_title": "Título (#7)",
    }


def test_other_merge_errors_are_errors() -> None:
    api = FakeApi()
    api.on("PUT", f"{PULLS}/12/merge", httpx.Response(403, json={}))
    with pytest.raises(FraguaError, match="integrar el PR #12"):
        PullClient(api.client(), lambda repo: TOKEN).merge(REPO, 12, "c0ffee", "Título")


# --- En la CLI


def entry() -> RepoEntry:
    return RepoEntry(name=REPO, stack="python", mode=Mode.NORMAL, allowed_users=("ana",))


def item_with(data: dict[str, object]) -> Item:
    return Item(KEY, "needs-human-approval", 1, data, FakeClock().now)  # pyright: ignore[reportArgumentType]


def test_news_reads_the_pr_and_its_reviews() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json(draft=False)))
    approved = [{"id": 5, "user": {"login": "ana"}, "state": "APPROVED", "commit_id": "c0ffee"}]
    api.on("GET", f"{PULLS}/12/reviews", httpx.Response(200, json=approved))
    pulls = PullClient(api.client(), lambda repo: TOKEN)
    news = cli._news  # pyright: ignore[reportPrivateUsage]
    assert news(pulls, item_with({"pull": 12}), entry())
    assert not news(pulls, item_with({"pull": 12, "approval_seen": 5}), entry())
    # Sin PR guardado no hay nada que mirar, ni se consulta GitHub.
    seen = len(api.seen)
    assert not news(pulls, item_with({}), entry())
    assert len(api.seen) == seen


def test_news_of_a_closed_pr_does_not_read_its_reviews() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json("closed")))
    pulls = PullClient(api.client(), lambda repo: TOKEN)
    assert cli._news(pulls, item_with({"pull": 12}), entry())  # pyright: ignore[reportPrivateUsage]
    assert [request.url.path for request in api.seen] == [f"{PULLS}/12"]


def test_the_approved_commit_is_fetched_from_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote"
    init_repo(remote)
    (remote / "a.txt").write_text("1\n", encoding="utf-8")
    base = commit_all(remote, "base")
    (remote / "a.txt").write_text("2\n", encoding="utf-8")
    approved = commit_all(remote, "aprobado")
    source = tmp_path / "source"
    init_repo(source)
    git(source, "fetch", "-q", str(remote), base)
    urls: list[str] = []

    def url(name: str) -> str:
        urls.append(name)
        return str(remote)

    monkeypatch.setattr(cli, "clone_url", url)

    def token(repo: str) -> str:
        return TOKEN

    fetch = cli._fetcher(cast(TokenCache, token))  # pyright: ignore[reportPrivateUsage]
    job = fake_job(entry())
    fetch(job, source, (base,))
    assert urls == []
    fetch(job, source, (approved, base))
    assert urls == [REPO]
    assert git(source, "cat-file", "-t", approved).strip() == "commit"
    with pytest.raises(FraguaError, match="no se pudieron traer los commits del PR"):
        fetch(job, source, ("0" * 40,))


# --- Con merge queue


def queued_waiting(setup: Setup, history: History, retries: int = 0) -> None:
    """El PR #12 ya está en la merge queue, puesto por Fragua."""
    crashed(setup.state, setup.clock, "needs-human-approval", pull_checkpoint(history, retries))
    setup.clock.advance(LEASE_TTL)
    lease = setup.state.acquire(KEY, "vieja", LEASE_TTL, setup.clock.now)
    assert lease is not None
    data = {"pull": 12, "queued": "pr1", "approved_by": "ana"}
    setup.state.save(lease, "needs-human-approval", data, 1, setup.clock.now)
    setup.state.release(lease)
    setup.writer.head = "pr1"


@pytest.mark.scenario("MRG-001-S1")
def test_with_a_merge_queue_the_pr_goes_into_it(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False)
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.queued == ["pr1"]
    assert not any(call.startswith("integrar") for call in setup.writer.calls)
    assert setup.writer.calls[-2:] == [
        f"comentario: {QUEUED.format(number=12, user='ana')}",
        "in-progress->needs-human-approval",
    ]
    assert not setup.writer.drafts
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["queued"], item.data["approved_by"]) == (
        "needs-human-approval",
        "pr1",
        "ana",
    )
    # Sigue el checkpoint: hace falta si sale de la cola.
    assert setup.state.checkpoint(KEY) is not None


def test_with_a_queue_it_does_not_wait_for_the_base_to_stop(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False)
    heads = iter([history.base, history.ahead])

    def latest(job: Job) -> tuple[Path, str]:
        return history.repo, next(heads)

    worker = replace(Bench(history, history.base).coding(setup.messages), latest=latest)
    integrate(setup, tmp_path, worker)
    assert setup.writer.queued == ["pr1"]


def test_while_in_the_queue_nothing_happens(setup: Setup, tmp_path: Path, history: History) -> None:
    queued_waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=True)
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.queued == []
    assert not any("->" in call for call in setup.writer.calls)


def test_merged_from_the_queue_is_done_by_fragua(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    queued_waiting(setup, history)
    setup.writer.pull = PullState.MERGED
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-3:] == [
        f"comentario: {INTEGRATED_QUEUE.format(number=12)}",
        "needs-human-approval->done",
        f"borrar {BRANCH}",
    ]
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["reason"], item.data["approved_by"]) == ("done", "merged", "ana")
    assert setup.state.checkpoint(KEY) is None


@pytest.mark.scenario("MRG-002-S1")
def test_leaving_the_queue_costs_a_retry_and_tries_again(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    queued_waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False, removed="falló la CI del grupo")
    bench = Bench(history, history.base)
    integrate(setup, tmp_path, bench.coding(setup.messages))
    left = LEFT_QUEUE.format(number=12, reason="falló la CI del grupo")
    assert f"comentario: {left}" in setup.writer.calls
    found = setup.state.checkpoint(KEY)
    assert found is not None
    kept = Saved.model_validate(found.data)
    assert (kept.retries, kept.history) == (1, [f"1. {left}"])
    # Se verificó de nuevo y, con la misma aprobación, volvió a la cola.
    assert setup.writer.queued == ["pr1"]
    item = setup.state.item(KEY)
    assert item is not None
    assert (item.state, item.data["queued"]) == ("needs-human-approval", "pr1")


def test_leaving_the_queue_without_retries_goes_to_a_person(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    queued_waiting(setup, history, retries=2)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False, removed="conflicto")
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    left = LEFT_QUEUE.format(number=12, reason="conflicto") + LEFT_QUEUE_NO_RETRIES
    assert setup.writer.calls[-3:] == [
        f"comentario: {left}",
        "needs-human-approval->in-progress",
        "in-progress->needs-human-decision",
    ]
    assert setup.writer.queued == []


def test_leaving_the_queue_without_approval_waits_for_one(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    queued_waiting(setup, history)
    setup.writer.lane = Queue(enabled=True, queued=False, removed="lo sacó una persona")
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.queued == []
    item = setup.state.item(KEY)
    assert item is not None
    assert item.state == "needs-human-approval"
    # Ya no está en la cola: la próxima novedad es una aprobación.
    assert "queued" not in item.data


def test_github_refusing_the_queue_goes_to_a_person(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False)
    setup.writer.merges = [Merged(Merge.REFUSED, "Resource not accessible by integration")]
    integrate(setup, tmp_path, Bench(history, history.base).coding(setup.messages))
    assert setup.writer.calls[-2:] == [
        "comentario: GitHub no dejó integrar el PR #12: Resource not accessible by "
        "integration. Lo deja para que decida una persona.",
        "in-progress->needs-human-decision",
    ]


def test_news_in_the_queue_is_leaving_it() -> None:
    open_pull = PullDetails(PullState.OPEN, "pr1", draft=False)
    inside = Queue(enabled=True, queued=True)
    assert not has_news(open_pull, [], allowed, None, inside)
    assert has_news(open_pull, [], allowed, None, replace(inside, queued=False))
    assert has_news(replace(open_pull, state=PullState.MERGED), [], allowed, None, inside)


def queue_json(enabled: bool, queued: bool, reasons: list[str | None]) -> dict[str, object]:
    nodes = [{"reason": reason} for reason in reasons]
    pull = {"isMergeQueueEnabled": enabled, "isInMergeQueue": queued}
    timeline = {"timelineItems": {"nodes": nodes}}
    return {"data": {"repository": {"pullRequest": {**pull, **timeline}}}}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (queue_json(False, False, []), Queue(enabled=False, queued=False)),
        (queue_json(True, True, []), Queue(enabled=True, queued=True)),
        (queue_json(True, False, ["CI"]), Queue(enabled=True, queued=False, removed="CI")),
        (queue_json(True, False, [None]), Queue(True, False, "sin motivo")),
    ],
)
def test_reading_the_queue(reply: dict[str, object], expected: Queue) -> None:
    api = FakeApi()
    api.on("POST", "/graphql", httpx.Response(200, json=reply))
    assert PullClient(api.client(), lambda repo: TOKEN).queue(REPO, 12) == expected
    sent = json.loads(api.seen[-1].content)
    assert sent["variables"] == {"owner": "org", "name": "tienda", "number": 12}
    assert "REMOVED_FROM_MERGE_QUEUE_EVENT" in sent["query"]


def test_queue_errors_are_errors() -> None:
    api = FakeApi()
    api.on("POST", "/graphql", httpx.Response(200, json={"errors": [{"message": "no"}]}))
    with pytest.raises(FraguaError, match="leer la merge queue del PR #12"):
        PullClient(api.client(), lambda repo: TOKEN).queue(REPO, 12)


def test_enqueue_asks_for_the_verified_head() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json(draft=False)))
    api.on("POST", "/graphql", httpx.Response(200, json={"data": {}}))
    found = PullClient(api.client(), lambda repo: TOKEN).enqueue(REPO, 12, "c0ffee")
    assert found == Merged(Merge.QUEUED)
    sent = json.loads(api.seen[-1].content)
    assert sent["variables"] == {"id": "PR_1", "head": "c0ffee"}
    assert "enqueuePullRequest" in sent["query"]
    assert "expectedHeadOid" in sent["query"]


@pytest.mark.parametrize(
    ("errors", "message"),
    [
        (
            [{"message": "Resource not accessible by integration"}],
            "Resource not accessible by integration",
        ),
        ([{"message": ""}], "error sin detalle"),
    ],
)
def test_enqueue_refused(errors: list[dict[str, str]], message: str) -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json(draft=False)))
    api.on("POST", "/graphql", httpx.Response(200, json={"errors": errors}))
    found = PullClient(api.client(), lambda repo: TOKEN).enqueue(REPO, 12, "c0ffee")
    assert found == Merged(Merge.REFUSED, message)


def test_news_reads_the_queue_only_when_queued() -> None:
    api = FakeApi()
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull_json(draft=False)))
    api.on("GET", f"{PULLS}/12/reviews", httpx.Response(200, json=[]))
    api.on("POST", "/graphql", httpx.Response(200, json=queue_json(True, True, [])))
    pulls = PullClient(api.client(), lambda repo: TOKEN)
    news = cli._news  # pyright: ignore[reportPrivateUsage]
    assert not news(pulls, item_with({"pull": 12}), entry())
    assert all(request.url.path != "/graphql" for request in api.seen)
    assert not news(pulls, item_with({"pull": 12, "queued": "c0ffee"}), entry())
    api.on("POST", "/graphql", httpx.Response(200, json=queue_json(True, False, ["CI"])))
    assert news(pulls, item_with({"pull": 12, "queued": "c0ffee"}), entry())


def test_the_queue_gets_the_verified_commit_not_the_approved_one(
    setup: Setup, tmp_path: Path, history: History
) -> None:
    waiting(setup, history)
    setup.writer.approvals = numbered(review("ana", "APPROVED"))
    setup.writer.lane = Queue(enabled=True, queued=False)
    # La base avanzó: Fragua sube un commit nuevo con el mismo diff propio.
    worker = replace(Bench(history, history.ahead).coding(setup.messages), same=alike)
    integrate(setup, tmp_path, worker)
    assert setup.writer.queued == ["c0ffee"]
    item = setup.state.item(KEY)
    assert item is not None
    assert item.data["queued"] == "c0ffee"
