import base64
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from fragua import stacks
from fragua.app.credentials import save as save_credentials
from fragua.app.pulls import FileChange, PullClient
from fragua.cli import main as cli
from fragua.coder.agent import Attempt, NewTests, Outcome, Status
from fragua.coder.verify import Verification
from fragua.config.models import Mode
from fragua.errors import FraguaError
from fragua.github import GitHubError, Issue
from fragua.gitio import git
from fragua.home import Home
from fragua.proposals import Proposal
from fragua.run import FAILED, LEASE_TTL, Job, renewing
from fragua.state.store import Key, LeaseLost, WorkState
from fragua.work import (
    DATA_CHANGE,
    NOT_SOLVED,
    OPENED,
    Coding,
    Solution,
    branch_for,
    for_github,
    quiet_mentions,
    slug,
    tree_changes,
)
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi, credentials
from tests.test_run import (
    ISSUES,
    NORMAL,
    REPO,
    FakeWriter,
    Setup,
    config_with,
    configured,
    marking,
    model_ready,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    run_api,
)


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    state = WorkState(tmp_path / "work.db")
    return Setup(state, FakeWriter(), MemoryTraceSink(), FakeClock(), [], [])


# Nombres y textos


def test_branch_names_are_readable_and_safe() -> None:
    assert (
        branch_for(7, "Sumar el descuento ñandú a la compra")
        == "agent/7-sumar-el-descuento-nandu-a-la-compra"
    )
    assert slug("¡¡¡") == "issue"
    assert slug("x" * 60) == "x" * 40
    assert slug("a" * 39 + " b") == "a" * 39
    assert slug("../../etc; rm -rf ~") == "etc-rm-rf"


def test_text_from_the_model_mentions_nobody() -> None:
    assert (
        quiet_mentions("avisale a @ana y a @org/equipo")
        == "avisale a @\u200bana y a @\u200borg/equipo"
    )
    # Correos, código y una arroba suelta quedan como están.
    assert (
        quiet_mentions("ana@example.com, `@decorador`, a @ b")
        == "ana@example.com, `@decorador`, a @ b"
    )


def test_long_reports_are_cut_to_fit_github() -> None:
    body = for_github("x" * 70_000, "\nCloses #7\n")
    assert len(body) <= 60_000
    assert body.endswith("\nCloses #7\n")
    assert "propuesta local" in body


# Cambios de la propuesta


def proposal_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Copia con una versión base y un árbol propuesto: cambia, agrega, borra y hace ejecutable."""
    repo = tmp_path / "repo"
    init_repo(repo)
    # El modo ejecutable sale del índice, igual en Windows y en Linux.
    git(repo, "config", "core.filemode", "false")
    (repo / "app.py").write_bytes(b"print(1)\n")
    (repo / "viejo.py").write_bytes(b"x = 1\n")
    (repo / "run.sh").write_bytes(b"echo\n")
    base = commit_all(repo, "base")
    (repo / "app.py").write_bytes(b"print(2)\r\n")
    (repo / "nuevo" / "b.py").parent.mkdir()
    (repo / "nuevo" / "b.py").write_bytes(b"y = 2\n")
    (repo / "viejo.py").unlink()
    git(repo, "update-index", "--chmod=+x", "run.sh")
    commit_all(repo, "propuesta")
    tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
    return repo, base, tree


def test_changes_carry_exact_content_and_modes(tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    base_tree = git(repo, "rev-parse", f"{base}^{{tree}}").strip()
    changes = {change.path: change for change in tree_changes(repo, base_tree, tree)}
    assert changes == {
        "app.py": FileChange("app.py", "100644", b"print(2)\r\n"),
        "nuevo/b.py": FileChange("nuevo/b.py", "100644", b"y = 2\n"),
        "viejo.py": FileChange("viejo.py", "100644", None),
        "run.sh": FileChange("run.sh", "100755", b"echo\n"),
    }


def test_data_changes_are_recognized_by_the_profiles() -> None:
    found = stacks.changes_data(
        (
            "app/models.py",
            "app/migrations/0002_precio.py",
            "db/schema.sql",
            "prisma/schema.prisma",
            "tests/fixtures/clientes.json",
            "src/seeds/usuarios.ts",
            "src/migrator.py",
        )
    )
    assert found == (
        "app/migrations/0002_precio.py",
        "db/schema.sql",
        "prisma/schema.prisma",
        "tests/fixtures/clientes.json",
        "src/seeds/usuarios.ts",
    )


# El trabajo del Coder sobre un issue tomado

PASSED = Verification("passed", "1 passed")


def solution(
    repo: Path, base: str, tree: str, status: Status, files: tuple[str, ...], summary: str = "Listo"
) -> Solution:
    attempts = (Attempt(summary, tree, PASSED),) if status is Status.SOLVED else ()
    outcome = Outcome(
        status, summary, "diff --git a/app.py\n", files, attempts, None, NewTests.CATCH
    )
    issue = Issue(7, "Sumar  el\tdescuento", "cuerpo", closed=False)
    proposal = Proposal(REPO, issue, base, outcome, Decimal("0.12"), 30)
    return Solution(proposal, repo, "main")


def coding(found: Solution, messages: list[str]) -> Coding:
    def solve(job: Job) -> Solution:
        assert job.issue.number == 7
        return found

    return Coding(solve, messages.append)


@pytest.mark.scenario("COD-001-S1")
def test_a_solved_issue_becomes_a_draft_pr(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",), "Arreglado, avisale a @ana")
    config = config_with(tmp_path, Mode.NORMAL)
    worker = coding(found, setup.messages)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls == [
        "labels",
        "ready-for-dev->in-progress",
        "commit en agent/7-sumar-el-descuento: Sumar el descuento (#7)",
        "PR agent/7-sumar-el-descuento -> main: Sumar el descuento",
        f"comentario: {OPENED.format(number=12)}",
        "in-progress->needs-human-approval",
    ]
    assert {change.path for change in setup.writer.pushed[0]} == {
        "app.py",
        "nuevo/b.py",
        "viejo.py",
        "run.sh",
    }
    body = setup.writer.bodies[0]
    assert body.endswith("\nCloses #7\n")
    assert "Propuesta lista para revisar" in body
    assert "@\u200bana" in body
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.state == "needs-human-approval"
    assert item.data == {"branch": "agent/7-sumar-el-descuento", "commit": "c0ffee", "pull": 12}
    kinds = [e.data["kind"] for e in setup.sink.events if e.event == "effect_executed"]
    assert kinds == ["label", "label", "push", "pull_request", "comment", "label"]
    assert setup.messages[-1] == "Abrí el PR https://github.com/org/tienda/pull/12"


@pytest.mark.parametrize("status", [Status.EXHAUSTED, Status.NO_CHANGES, Status.INTERRUPTED])
def test_an_unsolved_issue_goes_to_a_person_with_the_report(
    setup: Setup, tmp_path: Path, status: Status
) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    worker = coding(solution(repo, base, tree, status, ()), setup.messages)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[2].startswith(f"comentario: {NOT_SOLVED}")
    assert setup.writer.calls[3:] == ["in-progress->needs-human-decision"]
    assert setup.writer.pushed == []
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.state, item.data) == ("needs-human-decision", {"reason": status.value})


def test_a_proposal_that_changes_data_gets_no_pr(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    files = ("app.py", "app/migrations/0002_precio.py")
    config = config_with(tmp_path, Mode.NORMAL)
    worker = coding(solution(repo, base, tree, Status.SOLVED, files), setup.messages)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    comment = DATA_CHANGE.format(files="`app/migrations/0002_precio.py`", repo=REPO)
    assert setup.writer.calls[2:] == [
        f"comentario: {comment}",
        "in-progress->needs-human-decision",
    ]
    assert setup.writer.pushed == []
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data == {"reason": "data_change"}


@pytest.mark.scenario("SBX-002-S1")
def test_a_failure_while_working_leaves_the_issue_to_a_person(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)

    def broken(job: Job) -> Solution:
        raise FraguaError("Docker no responde en C:\\Users\\ana\\secreto")

    assert setup.taker(config, worker=Coding(broken, setup.messages.append))(
        marking(7), config.repo(REPO)
    )
    assert setup.writer.calls[2:] == [f"comentario: {FAILED}", "in-progress->needs-human-decision"]
    # El detalle, con rutas de la máquina, queda solo en la terminal.
    assert "secreto" in setup.messages[-1]
    assert all("secreto" not in call for call in setup.writer.calls)
    assert setup.tokens == ["emitido", "revocado"]
    assert setup.state.acquire(Key.of(REPO, 7), "otra", timedelta(minutes=1), setup.clock.now)


# Lease durante un trabajo largo


def test_the_lease_is_renewed_while_working(tmp_path: Path) -> None:
    state = WorkState(tmp_path / "work.db")
    clock = FakeClock()
    sink = MemoryTraceSink()
    lease = state.acquire(Key.of(REPO, 7), "esta", LEASE_TTL, clock.now)
    assert lease is not None
    run = make_run(sink, clock, repo=REPO, issue=7)
    with renewing(state, lease, run, clock, 0.01):
        # Pasa más tiempo que el lease; la renovación lo mantiene vigente.
        for _ in range(3):
            clock.advance(LEASE_TTL - timedelta(minutes=1))
            renewed = threading.Event()
            deadline = 200
            while deadline and not renewed.is_set():
                try:
                    state.check(lease, clock.now + timedelta(minutes=2))
                    renewed.set()
                except LeaseLost:
                    renewed.wait(0.01)
                    deadline -= 1
            assert renewed.is_set()
    state.check(lease, clock.now)


@dataclass(frozen=True)
class Slow:
    """Un trabajo que dura más que el lease, como el de un Coder."""

    setup: Setup

    def work(self, job: Job) -> None:
        for _ in range(3):
            self.setup.clock.advance(LEASE_TTL - timedelta(minutes=1))
            threading.Event().wait(0.2)
        job.issue.comment("terminé")


def test_a_long_job_keeps_its_issue(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)
    taker = setup.taker(config, worker=Slow(setup), renew_every=0.01)
    assert taker(marking(7), config.repo(REPO))
    assert setup.writer.calls[-1] == "comentario: terminé"


def test_renewal_stops_when_another_run_took_the_issue(tmp_path: Path) -> None:
    state = WorkState(tmp_path / "work.db")
    clock = FakeClock()
    sink = MemoryTraceSink()
    lease = state.acquire(Key.of(REPO, 7), "esta", LEASE_TTL, clock.now)
    assert lease is not None
    clock.advance(LEASE_TTL + timedelta(seconds=1))
    assert state.acquire(Key.of(REPO, 7), "otra", LEASE_TTL, clock.now)
    with renewing(state, lease, make_run(sink, clock, repo=REPO, issue=7), clock, 0.01):
        for _ in range(200):
            if any(event.event == "lease_lost" for event in sink.events):
                break
            threading.Event().wait(0.01)
    assert [event.event for event in sink.events].count("lease_lost") == 1


# Rama, commit y PR en GitHub

GIT = "/repos/org/tienda/git"
PULLS = "/repos/org/tienda/pulls"


def created(sha: str) -> httpx.Response:
    return httpx.Response(201, json={"sha": sha})


def git_api() -> FakeApi:
    api = FakeApi()
    blobs = iter(f"blob{n}" for n in range(10))
    api.on("POST", f"{GIT}/blobs", lambda request: created(next(blobs)))
    api.on("POST", f"{GIT}/trees", created("tree1"))
    api.on("POST", f"{GIT}/commits", created("commit1"))
    api.on("POST", f"{GIT}/refs", httpx.Response(201, json={}))
    api.on("GET", PULLS, httpx.Response(200, json=[]))
    api.on(
        "POST",
        PULLS,
        httpx.Response(
            201,
            json={"number": 12, "html_url": "https://github.com/org/tienda/pull/12", "draft": True},
        ),
    )
    return api


def body_of(api: FakeApi, method: str, path: str, index: int = 0) -> dict[str, object]:
    found = [r for r in api.seen if r.method == method and r.url.path == path]
    return json.loads(found[index].content)


@pytest.mark.scenario("COD-001-S1")
def test_the_commit_is_built_with_the_git_api_so_github_signs_it() -> None:
    api = git_api()
    client = PullClient(api.client(), lambda repo: TOKEN)
    changes = (
        FileChange("app.py", "100644", b"print(2)\r\n"),
        FileChange("run.sh", "100755", b"\x00binario"),
        FileChange("viejo.py", "100644", None),
    )
    sha = client.push(REPO, "agent/7-x", "base1", "basetree", "Arreglo (#7)", changes)
    assert sha == "commit1"
    blobs = [json.loads(r.content) for r in api.seen if r.url.path == f"{GIT}/blobs"]
    assert [base64.b64decode(str(b["content"])) for b in blobs] == [b"print(2)\r\n", b"\x00binario"]
    assert body_of(api, "POST", f"{GIT}/trees") == {
        "base_tree": "basetree",
        "tree": [
            {"path": "app.py", "mode": "100644", "type": "blob", "sha": "blob0"},
            {"path": "run.sh", "mode": "100755", "type": "blob", "sha": "blob1"},
            {"path": "viejo.py", "mode": "100644", "type": "blob", "sha": None},
        ],
    }
    # Sin autor ni firmante: así GitHub firma el commit de la App.
    assert body_of(api, "POST", f"{GIT}/commits") == {
        "message": "Arreglo (#7)",
        "tree": "tree1",
        "parents": ["base1"],
    }
    assert body_of(api, "POST", f"{GIT}/refs") == {"ref": "refs/heads/agent/7-x", "sha": "commit1"}
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in api.seen)


def test_an_existing_branch_is_moved_to_the_new_commit() -> None:
    api = git_api()
    api.on("POST", f"{GIT}/refs", httpx.Response(422, json={"message": "Reference already exists"}))
    api.on("PATCH", f"{GIT}/refs/heads/agent/7-x", httpx.Response(200, json={}))
    PullClient(api.client(), lambda repo: TOKEN).push(REPO, "agent/7-x", "b", "t", "m", ())
    assert body_of(api, "PATCH", f"{GIT}/refs/heads/agent/7-x") == {"sha": "commit1", "force": True}


def test_the_pr_is_a_draft_linked_to_the_issue() -> None:
    api = git_api()
    pull = PullClient(api.client(), lambda repo: TOKEN).open_draft(
        REPO, "agent/7-x", "main", "Arreglo", "informe\nCloses #7\n"
    )
    assert (pull.number, pull.draft, pull.reused) == (12, True, False)
    assert api.seen[0].url.params["head"] == "org:agent/7-x"
    assert body_of(api, "POST", PULLS) == {
        "title": "Arreglo",
        "head": "agent/7-x",
        "base": "main",
        "body": "informe\nCloses #7\n",
        "draft": True,
    }


def test_an_open_pr_for_the_branch_is_reused() -> None:
    api = git_api()
    existing = {"number": 9, "html_url": "https://github.com/org/tienda/pull/9", "draft": True}
    api.on("GET", PULLS, httpx.Response(200, json=[existing]))
    api.on("PATCH", f"{PULLS}/9", httpx.Response(200, json=existing))
    pull = PullClient(api.client(), lambda repo: TOKEN).open_draft(
        REPO, "agent/7-x", "main", "Arreglo", "nuevo informe"
    )
    assert (pull.number, pull.reused) == (9, True)
    assert "POST /repos/org/tienda/pulls" not in api.calls()
    assert body_of(api, "PATCH", f"{PULLS}/9") == {"title": "Arreglo", "body": "nuevo informe"}


def test_without_drafts_the_pr_opens_as_a_normal_one() -> None:
    api = git_api()
    replies = iter(
        [
            httpx.Response(
                422, json={"message": "Draft pull requests are not supported in this repository."}
            ),
            httpx.Response(201, json={"number": 12, "html_url": "u", "draft": False}),
        ]
    )
    api.on("POST", PULLS, lambda request: next(replies))
    pull = PullClient(api.client(), lambda repo: TOKEN).open_draft(REPO, "b", "main", "t", "x")
    assert not pull.draft
    assert "draft" not in body_of(api, "POST", PULLS, 1)


def test_other_pr_errors_are_reported() -> None:
    api = git_api()
    api.on("POST", PULLS, httpx.Response(422, json={"message": "No commits between main and b"}))
    with pytest.raises(GitHubError, match="abrir el PR de b: GitHub respondió 422"):
        PullClient(api.client(), lambda repo: TOKEN).open_draft(REPO, "b", "main", "t", "x")


# CLI


def test_run_opens_a_draft_pr_for_a_marked_issue(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured(home, NORMAL)
    save_credentials(home.secrets, credentials())
    repo, base, tree = proposal_repo(tmp_path)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    api = run_api()
    for (method, path), reply in git_api().routes.items():
        api.on(method, path, reply)
    api.on("DELETE", f"{ISSUES}/7/labels/in-progress", httpx.Response(200, json=[]))
    monkeypatch.setattr(cli, "_http", api.client)

    def solver(*args: object) -> Callable[[Job], Solution]:
        return lambda job: found

    monkeypatch.setattr(cli, "_solver", solver)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Abrí el PR https://github.com/org/tienda/pull/12" in result.output
    calls = api.calls()
    assert calls.count(f"POST {GIT}/commits") == 1
    assert calls.count(f"POST {PULLS}") == 1
    labels = [json.loads(r.content) for r in api.seen if r.url.path == f"{ISSUES}/7/labels"]
    assert labels == [{"labels": ["in-progress"]}, {"labels": ["needs-human-approval"]}]
    assert calls.count("DELETE /installation/token") == calls.count(
        "POST /app/installations/7/access_tokens"
    )
    assert TOKEN not in result.output
