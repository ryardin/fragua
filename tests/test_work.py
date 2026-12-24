import base64
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from fragua import stacks
from fragua.app.checks import Check, CheckClient, CheckState, CiResult, CiRun, CiWait, excerpt
from fragua.app.credentials import save as save_credentials
from fragua.app.pulls import FileChange, PullClient
from fragua.app.tokens import TokenCache
from fragua.cli import main as cli
from fragua.coder.agent import Attempt, NewTests, Outcome, Previous, Status, Task
from fragua.coder.propose import Project
from fragua.coder.verify import Verification
from fragua.config.loader import load_pinned
from fragua.config.models import Mode, RepoEntry
from fragua.decision import TITLE
from fragua.errors import FraguaError
from fragua.github import GitHubError, Issue
from fragua.gitio import git
from fragua.home import Home
from fragua.modes.kill_switch import KillSwitch
from fragua.proposals import Proposal
from fragua.review import Review
from fragua.run import FAILED, LEASE_TTL, Job, renewing
from fragua.state.store import Checkpoint, Key, LeaseLost, WorkState
from fragua.work import (
    CI_FAILED,
    CI_FLAKY,
    CI_NONE,
    CI_PASSED,
    CI_TIMEOUT,
    DATA_CHANGE,
    FIX,
    LEVEL,
    NO_BUDGET,
    NO_BUDGET_START,
    NOT_FIXED,
    NOT_SOLVED,
    OPENED,
    RERUN,
    REVIEW,
    Coding,
    NoBudget,
    Retry,
    Solution,
    branch_for,
    for_github,
    quiet_mentions,
    slug,
    tree_changes,
)
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, FakeSwitchSource, MemoryTraceSink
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
    docker_clean,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    marking,
    model_ready,  # noqa: F401  # pyright: ignore[reportUnusedImport] - fixture automática
    run_api,
)


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    state = WorkState(tmp_path / "work.db")
    return Setup(state, FakeWriter(), MemoryTraceSink(), FakeClock(), [], [])


# Nombres y textos


HUMAN = LEVEL.format(title="Nivel 2: necesita la aprobación de una persona", number=12)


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


def no_log(repo: str, check: Check) -> str:
    return ""


GREEN = CiRun(CiResult.PASSED, (Check("tests", CheckState.PASSED, "u"),))


@dataclass
class Fixes:
    """Lo que devuelve el Coder en cada corrección, y con qué la pidieron."""

    results: list[Solution | Exception] = field(default_factory=list[Solution | Exception])
    asked: list[Retry] = field(default_factory=list[Retry])


def coding(
    found: Solution,
    messages: list[str],
    *ci: CiRun,
    fixes: Fixes | None = None,
    max_retries: int = 2,
) -> Coding:
    fixes = fixes or Fixes()

    def solve(job: Job, retry: Retry | None) -> Solution:
        assert job.issue.number == 7
        if retry is None:
            return found
        fixes.asked.append(retry)
        result = fixes.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def read_log(repo: str, check: Check) -> str:
        return f"log de {check.name}"

    results = iter(ci or (GREEN,))
    return Coding(solve, lambda repo, sha: next(results), read_log, messages.append, max_retries)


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
        f"comentario: {OPENED.format(number=12)} {CI_PASSED} {HUMAN} {REVIEW}",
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
    assert item.data == {
        "branch": "agent/7-sumar-el-descuento",
        "commit": "c0ffee",
        "pull": 12,
        "ci": "pasó",
        "flaky": False,
        "retries": 0,
        "risk": {
            "level": 2,
            "blocked": False,
            "gates": ["not-ready", "coverage-unmeasured", "not-reviewed"],
            "signals": [],
        },
    }
    kinds = [e.data["kind"] for e in setup.sink.events if e.event == "effect_executed"]
    assert kinds == [
        "label",
        "label",
        "push",
        "pull_request",
        "check",
        "comment",
        "comment",
        "pull_request",
        "label",
    ]
    assert setup.writer.checks == [("c0ffee", "fragua/risk-level", "neutral")]
    assert [body.splitlines()[0] for body in setup.writer.pull_comments] == [TITLE]
    assert "Abrí el PR https://github.com/org/tienda/pull/12" in setup.messages[-2]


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

    def broken(job: Job, retry: Retry | None) -> Solution:
        raise FraguaError("Docker no responde en C:\\Users\\ana\\secreto")

    assert setup.taker(
        config,
        worker=Coding(broken, lambda repo, sha: GREEN, no_log, setup.messages.append),
    )(marking(7), config.repo(REPO))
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

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        self.work(job)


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


# La CI del repo

COMMITS = "/repos/org/tienda/commits"


def run_json(
    run_id: int,
    name: str,
    conclusion: str | None,
    app: str = "github-actions",
    output: dict[str, str] | None = None,
) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "html_url": f"https://github.com/org/tienda/runs/{run_id}",
        "app": {"slug": app},
        "output": output or {},
    }


def runs(*items: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"total_count": len(items), "check_runs": list(items)})


def test_checks_include_runs_and_statuses_but_not_fraguas_own() -> None:
    api = FakeApi()
    api.on(
        "GET",
        f"{COMMITS}/abc/check-runs",
        runs(
            run_json(1, "tests", "success"),
            run_json(2, "lint", "failure"),
            run_json(3, "deploy-preview", None, app="vercel"),
            run_json(4, "otra", "action_required", app="otra", output={"summary": "Falta @ana"}),
            run_json(5, "fragua/verify", "failure", app="fragua"),
            run_json(6, "docs", "skipped"),
        ),
    )
    api.on(
        "GET",
        f"{COMMITS}/abc/status",
        httpx.Response(
            200,
            json={
                "statuses": [
                    {"context": "ci/jenkins", "state": "error", "target_url": "https://j"},
                    {"context": "ci/viejo", "state": "pending"},
                ]
            },
        ),
    )
    found = CheckClient(api.client(), lambda repo: TOKEN).checks(REPO, "abc")
    assert [(c.name, c.state, c.job) for c in found] == [
        ("tests", CheckState.PASSED, 1),
        ("lint", CheckState.FAILED, 2),
        ("deploy-preview", CheckState.PENDING, None),
        ("otra", CheckState.FAILED, None),
        ("docs", CheckState.PASSED, 6),
        ("ci/jenkins", CheckState.FAILED, None),
        ("ci/viejo", CheckState.PENDING, None),
    ]
    assert found[3].summary == "Falta @ana"
    assert found[5].url == "https://j"


ACTIONS_LOG = """\
2026-12-22T10:00:00.0000000Z ##[group]Run actions/checkout@v4
2026-12-22T10:00:01.0000000Z bajando el código
2026-12-22T10:00:02.0000000Z ##[endgroup]
2026-12-22T10:00:03.0000000Z ##[group]Run pytest -q
2026-12-22T10:00:04.0000000Z \x1b[31mFAILED tests/test_a.py::test_suma\x1b[0m
2026-12-22T10:00:05.0000000Z TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789
2026-12-22T10:00:06.0000000Z ##[error]Process completed with exit code 1.
2026-12-22T10:00:07.0000000Z ##[group]Run post-checkout
2026-12-22T10:00:08.0000000Z limpiando
"""


def test_the_excerpt_keeps_the_failed_step_without_secrets() -> None:
    text = excerpt(ACTIONS_LOG)
    assert text.startswith("Paso: Run pytest -q\n")
    assert "FAILED tests/test_a.py::test_suma" in text
    assert "##[error]Process completed with exit code 1." in text
    for absent in ("ghp_", "bajando", "limpiando", "2026-12-22T", "\x1b["):
        assert absent not in text
    long = "##[group]Run x\n" + "\n".join(f"línea {n}" for n in range(1000))
    lines = excerpt(long).splitlines()
    assert lines[-1] == "línea 999"
    assert len(lines) <= 151


def test_the_log_of_an_actions_job_does_not_send_the_token_elsewhere() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": "https://logs.example.net/job/2?sig=x"})
        return httpx.Response(200, content=ACTIONS_LOG.encode())

    client = httpx.Client(transport=httpx.MockTransport(handle))
    check = Check("lint", CheckState.FAILED, "u", job=2)
    text = CheckClient(client, lambda repo: TOKEN).log(REPO, check)
    assert "FAILED tests/test_a.py::test_suma" in text
    assert seen[0].url.path == "/repos/org/tienda/actions/jobs/2/logs"
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in seen[1].headers


def test_the_log_of_another_ci_is_what_it_reports() -> None:
    check = Check(
        "otra", CheckState.FAILED, "u", summary="falló el paso 3, clave sk-abcdefghijklmnopqrst"
    )
    text = CheckClient(FakeApi().client(), lambda repo: TOKEN).log(REPO, check)
    assert text == "falló el paso 3, clave [REDACTED:api_key]"


@dataclass
class Timeline:
    """Respuestas de la CI una tras otra; el tiempo avanza con cada espera."""

    answers: list[tuple[Check, ...]]
    now: float = 0
    waits: list[float] = field(default_factory=list[float])

    def checks(self, repo: str, sha: str) -> tuple[Check, ...]:
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def sleep(self, seconds: float) -> None:
        # Si la espera no termina, el test falla en vez de colgarse.
        assert len(self.waits) < 1000, "la espera no termina"
        self.waits.append(seconds)
        self.now += seconds

    def wait(self, **options: float) -> CiWait:
        return CiWait(self.checks, sleep=self.sleep, monotonic=lambda: self.now, **options)


PENDING = Check("tests", CheckState.PENDING, "u")
OK = Check("tests", CheckState.PASSED, "u")
BAD = Check("lint", CheckState.FAILED, "u")


def test_waiting_ends_when_every_check_finished() -> None:
    timeline = Timeline([(), (PENDING,), (PENDING, OK), (OK, BAD)])
    result = timeline.wait(every=20)(REPO, "abc")
    assert result.result is CiResult.FAILED
    assert result.failed == (BAD,)
    assert timeline.waits == [20, 20, 20]
    assert Timeline([(OK,)]).wait()(REPO, "abc").result is CiResult.PASSED


def test_a_repo_without_ci_is_noticed_after_a_while() -> None:
    timeline = Timeline([()])
    assert timeline.wait(every=20, grace=60)(REPO, "abc").result is CiResult.NONE
    assert timeline.now == 60


def test_waiting_has_a_limit() -> None:
    timeline = Timeline([(PENDING,)])
    result = timeline.wait(every=20, timeout=100)(REPO, "abc")
    assert result.result is CiResult.TIMEOUT
    assert timeline.now == 100


def test_the_ci_options_are_in_seconds_and_minutes() -> None:
    wait = cli._ci_wait(CheckClient(FakeApi().client(), lambda repo: TOKEN), 20, 60)  # pyright: ignore[reportPrivateUsage]
    assert (wait.every, wait.timeout) == (20, 3600)


def red(*checks: Check) -> CiRun:
    return CiRun(CiResult.FAILED, checks or (BAD,))


def solved(
    setup: Setup, tmp_path: Path, *ci: CiRun, fixes: Fixes | None = None, max_retries: int = 2
) -> tuple[Path, str]:
    """Corre el trabajo con una propuesta aceptada; devuelve la copia y el árbol propuesto."""
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    worker = coding(found, setup.messages, *ci, fixes=fixes, max_retries=max_retries)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    return repo, tree


def corrected(tmp_path: Path, changes: dict[str, bytes] | None = None) -> Solution:
    """Una corrección del Coder sobre la propuesta de `proposal_repo`."""
    repo = tmp_path / "repo"
    changes = changes or {"app.py": b"print(3)\n"}
    for path, content in changes.items():
        (repo / path).write_bytes(content)
    commit_all(repo, "corrección")
    tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
    base = git(repo, "rev-list", "--max-parents=0", "HEAD").strip()
    return solution(repo, base, tree, Status.SOLVED, tuple(changes), "Faltaba el caso de @beto")


def test_a_check_that_fails_once_is_run_again_without_changes(setup: Setup, tmp_path: Path) -> None:
    solved(setup, tmp_path, red(), GREEN)
    assert setup.writer.calls[2:] == [
        "commit en agent/7-sumar-el-descuento: Sumar el descuento (#7)",
        "PR agent/7-sumar-el-descuento -> main: Sumar el descuento",
        f"commit en agent/7-sumar-el-descuento: {RERUN}",
        f"comentario: {OPENED.format(number=12)} {CI_FLAKY} {HUMAN} {REVIEW}",
        "in-progress->needs-human-approval",
    ]
    assert setup.writer.pushed[1] == ()
    flaky = [e.data for e in setup.sink.events if e.event == "ci_flaky"]
    assert flaky == [{"checks": ["lint"]}]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.data["ci"], item.data["flaky"]) == ("pasó", True)


def test_without_corrections_a_failing_ci_goes_to_a_person(setup: Setup, tmp_path: Path) -> None:
    lint = Check("lint de @ana", CheckState.FAILED, "https://github.com/org/tienda/runs/2")
    solved(setup, tmp_path, red(), red(lint, OK), max_retries=0)
    assert setup.writer.calls[-2:] == [
        f"comentario: {OPENED.format(number=12)} {CI_FAILED}\n\n"
        "- lint de @\u200bana: https://github.com/org/tienda/runs/2",
        "in-progress->needs-human-decision",
    ]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.state, item.data["reason"]) == ("needs-human-decision", "ci_failed")


@pytest.mark.scenario("COD-003-S1")
def test_a_failing_ci_is_corrected_by_the_coder_with_its_log(setup: Setup, tmp_path: Path) -> None:
    fixes = Fixes()
    lint = Check("lint", CheckState.FAILED, "https://github.com/org/tienda/runs/2")
    repo, tree = proposal_repo_and_fix(tmp_path, fixes)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(
        repo, git(repo, "rev-parse", "HEAD~2").strip(), tree, Status.SOLVED, ("app.py",)
    )
    worker = coding(found, setup.messages, red(lint), red(lint), GREEN, fixes=fixes)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    calls = setup.writer.calls
    assert calls[2:] == [
        "commit en agent/7-sumar-el-descuento: Sumar el descuento (#7)",
        "PR agent/7-sumar-el-descuento -> main: Sumar el descuento",
        f"commit en agent/7-sumar-el-descuento: {RERUN}",
        f"commit en agent/7-sumar-el-descuento: {FIX.format(number=7)}",
        "PR agent/7-sumar-el-descuento -> main: Sumar el descuento",
        f"comentario: {OPENED.format(number=12)} {CI_PASSED} {HUMAN} {REVIEW}\n\nCorrecciones:\n"
        "1. Falló lint. El Coder lo corrigió: Faltaba el caso de @\u200bbeto",
        "in-progress->needs-human-approval",
    ]
    # El Coder sigue desde lo que está en el PR, con el log de lo que falló.
    assert fixes.asked == [
        Retry(found.proposal.commit, tree, Previous.CI, "Check `lint`:\nlog de lint")
    ]
    # La corrección sube solo lo que cambió respecto de la propuesta anterior.
    assert [c.path for c in setup.writer.pushed[2]] == ["app.py"]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.state, item.data["retries"], item.data["flaky"]) == (
        "needs-human-approval",
        1,
        False,
    )
    retries = [e.data for e in setup.sink.events if e.event == "pr_retry"]
    assert retries == [{"retry": 1, "previous": "ci", "checks": "lint"}]


@pytest.mark.scenario("COD-003-S2")
def test_when_corrections_run_out_the_issue_goes_to_a_person_with_the_history(
    setup: Setup, tmp_path: Path
) -> None:
    fixes = Fixes()
    repo, tree = proposal_repo_and_fix(tmp_path, fixes)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(
        repo, git(repo, "rev-parse", "HEAD~2").strip(), tree, Status.SOLVED, ("app.py",)
    )
    worker = coding(found, setup.messages, red(), red(), red(), fixes=fixes, max_retries=1)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    # Después de una corrección no se repite la CI sin cambios: falló por el código.
    assert [c for c in setup.writer.calls if RERUN in c] == [
        f"commit en agent/7-sumar-el-descuento: {RERUN}"
    ]
    assert setup.writer.calls[-2:] == [
        f"comentario: {OPENED.format(number=12)} {CI_FAILED}\n\n- lint: u\n\nCorrecciones:\n"
        "1. Falló lint. El Coder lo corrigió: Faltaba el caso de @\u200bbeto",
        "in-progress->needs-human-decision",
    ]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert (item.data["reason"], item.data["retries"]) == ("ci_failed", 1)


@pytest.mark.parametrize(
    ("result", "text", "reason"),
    [
        ("sin-cambios", NOT_FIXED, "not_fixed"),
        ("mismo-árbol", NOT_FIXED, "not_fixed"),
        ("sin-presupuesto", NO_BUDGET, "no_budget"),
    ],
)
def test_a_correction_that_does_not_happen_goes_to_a_person(
    setup: Setup, tmp_path: Path, result: str, text: str, reason: str
) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    same = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    outcome: Solution | Exception = {
        "sin-cambios": solution(repo, base, tree, Status.NO_CHANGES, ()),
        "mismo-árbol": same,
        "sin-presupuesto": NoBudget("no queda"),
    }[result]
    config = config_with(tmp_path, Mode.NORMAL)
    worker = coding(same, setup.messages, red(), red(), fixes=Fixes([outcome]))
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[-2].startswith(f"comentario: {OPENED.format(number=12)} {text}")
    assert setup.writer.calls[-1] == "in-progress->needs-human-decision"
    assert not any(FIX.format(number=7) in call for call in setup.writer.calls)
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["reason"] == reason


def test_a_correction_that_changes_data_is_not_pushed(setup: Setup, tmp_path: Path) -> None:
    fixes = Fixes()
    repo, base, tree = proposal_repo(tmp_path)
    fixes.results.append(corrected(tmp_path, {"db.sql": b"DROP TABLE x;\n"}))
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    worker = coding(found, setup.messages, red(), red(), fixes=fixes)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[-2] == (
        f"comentario: {DATA_CHANGE.format(files='`db.sql`', repo=REPO)}"
    )
    assert not any(FIX.format(number=7) in call for call in setup.writer.calls)


def test_no_budget_for_the_issue_is_not_an_error(setup: Setup, tmp_path: Path) -> None:
    config = config_with(tmp_path, Mode.NORMAL)

    def none_left(job: Job, retry: Retry | None) -> Solution:
        raise NoBudget("no queda presupuesto")

    worker = Coding(none_left, lambda repo, sha: GREEN, no_log, setup.messages.append)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[2:] == [
        f"comentario: {NO_BUDGET_START}",
        "in-progress->needs-human-decision",
    ]
    assert "work_failed" not in [event.event for event in setup.sink.events]


def test_a_second_correction_continues_from_the_first(setup: Setup, tmp_path: Path) -> None:
    fixes = Fixes()
    repo, tree = proposal_repo_and_fix(tmp_path, fixes)
    first = fixes.results[0]
    assert isinstance(first, Solution)
    fixes.results.append(corrected(tmp_path, {"app.py": b"print(4)\n"}))
    config = config_with(tmp_path, Mode.NORMAL)
    base = git(repo, "rev-parse", "HEAD~3").strip()
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    lint = Check("lint", CheckState.FAILED, "u")
    failing = red(lint, OK)
    worker = coding(found, setup.messages, failing, failing, failing, GREEN, fixes=fixes)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    first_tree = first.proposal.outcome.attempts[-1].tree
    assert [retry.tree for retry in fixes.asked] == [tree, first_tree]
    # Solo se leen los logs de los checks que fallaron.
    assert all(retry.evidence == "Check `lint`:\nlog de lint" for retry in fixes.asked)
    assert all(retry.base == base for retry in fixes.asked)
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"


def proposal_repo_and_fix(tmp_path: Path, fixes: Fixes) -> tuple[Path, str]:
    repo, _, tree = proposal_repo(tmp_path)
    fixes.results.append(corrected(tmp_path))
    return repo, tree


def test_ci_that_never_finishes_goes_to_a_person(setup: Setup, tmp_path: Path) -> None:
    solved(setup, tmp_path, CiRun(CiResult.TIMEOUT, (PENDING,)))
    assert setup.writer.calls[-2:] == [
        f"comentario: {OPENED.format(number=12)} {CI_TIMEOUT}",
        "in-progress->needs-human-decision",
    ]
    assert len(setup.writer.pushed) == 1


def test_without_ci_the_pr_still_goes_to_review(setup: Setup, tmp_path: Path) -> None:
    solved(setup, tmp_path, CiRun(CiResult.NONE, ()))
    assert setup.writer.calls[-2:] == [
        f"comentario: {OPENED.format(number=12)} {CI_NONE} {HUMAN} {REVIEW}",
        "in-progress->needs-human-approval",
    ]


def test_an_empty_commit_reuses_the_tree() -> None:
    api = git_api()
    sha = PullClient(api.client(), lambda repo: TOKEN).push(
        REPO, "agent/7-x", "c1", "t1", RERUN, ()
    )
    assert sha == "commit1"
    assert f"POST {GIT}/trees" not in api.calls()
    assert body_of(api, "POST", f"{GIT}/commits") == {
        "message": RERUN,
        "tree": "t1",
        "parents": ["c1"],
    }


# CLI


def test_run_uses_the_configured_number_of_corrections(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured(home, NORMAL)
    policies = home.config / "global_policies.yaml"
    text = policies.read_text(encoding="utf-8").replace("max_pr_retries: 2", "max_pr_retries: 0")
    policies.write_text(text, encoding="utf-8")
    commit_all(home.config, "sin correcciones")
    save_credentials(home.secrets, credentials())
    repo, base, tree = proposal_repo(tmp_path)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    api = run_api()
    for (method, path), reply in git_api().routes.items():
        api.on(method, path, reply)
    api.on("DELETE", f"{ISSUES}/7/labels/in-progress", httpx.Response(200, json=[]))
    api.on("GET", f"{COMMITS}/commit1/check-runs", runs(run_json(1, "tests", "failure")))
    api.on("GET", f"{COMMITS}/commit1/status", httpx.Response(200, json={"statuses": []}))
    api.on("GET", "/repos/org/tienda/actions/jobs/1/logs", httpx.Response(200, content=b"x"))
    monkeypatch.setattr(cli, "_http", api.client)
    asked: list[Retry | None] = []

    def solver(*args: object) -> Callable[[Job, Retry | None], Solution]:
        def solve(job: Job, retry: Retry | None) -> Solution:
            asked.append(retry)
            return found

        return solve

    monkeypatch.setattr(cli, "_solver", solver)
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert asked == [None]
    comment = [r for r in api.seen if r.url.path == f"{ISSUES}/7/comments"][-1]
    assert CI_FAILED in json.loads(comment.content)["body"]


def connected_repo(home: Home) -> RepoEntry:
    configured(
        home,
        f"  - {{ name: {REPO}, stack: python, mode: normal, allowed_users: [ana], "
        "test_command: pytest }\n",
    )
    home.source_of(REPO).mkdir(parents=True)
    return load_pinned(home.config).config.repo(REPO)


def fake_job(repo: RepoEntry) -> Job:
    return cast(Job, SimpleNamespace(repo=repo, issue=SimpleNamespace(number=7)))


def solver_for(home: Home, api: FakeApi) -> Callable[[Job, Retry | None], Solution]:
    switch = KillSwitch([FakeSwitchSource()])

    def token(repo: str) -> str:
        return TOKEN

    tokens = cast(TokenCache, token)
    return cli._solver(api.client(), tokens, home.config, switch, home.state, "central", 15)  # pyright: ignore[reportPrivateUsage]


def test_a_correction_starts_the_coder_from_the_proposal_in_the_pr(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = connected_repo(home)
    api = FakeApi()
    api.on(
        "GET",
        "/repos/org/tienda/issues/7",
        httpx.Response(200, json={"title": "t", "body": "b", "state": "open", "comments": 0}),
    )
    seen: list[tuple[str, str, str | None]] = []

    def propose(*args: object, **options: object) -> Outcome:
        project, task = cast(Project, args[2]), cast(Task, args[3])
        start = cast(str | None, args[6] if len(args) > 6 else None)
        seen.append((project.commit, task.evidence, start))
        return Outcome(Status.NO_CHANGES, "nada", "", (), ())

    def nothing(*args: object) -> None:
        return None

    def base_commit(*args: object) -> str:
        return "base1"

    monkeypatch.setattr(cli, "_prepare_docker", nothing)
    monkeypatch.setattr(cli, "update_source", base_commit)
    monkeypatch.setattr(cli, "propose", propose)
    solve = solver_for(home, api)
    solve(fake_job(entry), None)
    found = solve(fake_job(entry), Retry("base0", "arbol1", Previous.CI, "FAILED x"))
    # La corrección sigue sobre la versión de la base de la propuesta, aunque haya otra.
    assert seen == [("base1", "", None), ("base0", "FAILED x", "arbol1")]
    assert found.base_branch == "main"
    # Cada corrección queda guardada como propuesta local, como las de `try`.
    assert len(list(home.proposals.rglob("propuesta.json"))) == 2


def test_no_budget_for_the_issue_is_reported_as_such(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = connected_repo(home)
    empty = SimpleNamespace(levels=[SimpleNamespace(remaining=Decimal(0))])

    def exhausted(*args: object) -> SimpleNamespace:
        return empty

    monkeypatch.setattr(cli, "evaluate", exhausted)
    with pytest.raises(NoBudget, match="no queda presupuesto"):
        solver_for(home, FakeApi())(fake_job(entry), None)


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
    api.on("GET", f"{COMMITS}/commit1/check-runs", runs(run_json(1, "tests", "success")))
    api.on("GET", f"{COMMITS}/commit1/status", httpx.Response(200, json={"statuses": []}))
    monkeypatch.setattr(cli, "_http", api.client)

    def solver(*args: object) -> Callable[[Job, Retry | None], Solution]:
        return lambda job, retry: found

    monkeypatch.setattr(cli, "_solver", solver)

    def inspector(*args: object) -> Callable[..., Review]:
        return lambda *args: Review("Sin problemas")

    monkeypatch.setattr(cli, "_inspector", inspector)
    api.on("POST", f"{PULLS}/12/reviews", httpx.Response(200, json={}))
    api.on("POST", "/repos/org/tienda/check-runs", httpx.Response(201, json={"id": 1}))
    api.on("POST", f"{ISSUES}/12/comments", httpx.Response(201, json={"id": 2}))
    pull = {"node_id": "PR_1", "state": "open", "draft": True, "head": {"sha": "commit1"}}
    api.on("GET", f"{PULLS}/12", httpx.Response(200, json=pull))
    api.on("POST", "/graphql", httpx.Response(200, json={"data": {}}))
    result = CliRunner().invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, f"{result.output}{result.exception}"
    assert "Modelo: anthropic/modelo. Reviewer: anthropic/modelo" in result.output
    assert "Abrí el PR https://github.com/org/tienda/pull/12" in result.output
    review = json.loads(next(r for r in api.seen if r.url.path == f"{PULLS}/12/reviews").content)
    assert (review["event"], review["commit_id"]) == ("COMMENT", "commit1")
    assert "Sin problemas" in review["body"]
    calls = api.calls()
    assert calls.count(f"POST {GIT}/commits") == 1
    assert calls.count(f"POST {PULLS}") == 1
    labels = [json.loads(r.content) for r in api.seen if r.url.path == f"{ISSUES}/7/labels"]
    assert labels == [{"labels": ["in-progress"]}, {"labels": ["needs-human-approval"]}]
    decision = json.loads(
        next(r for r in api.seen if r.url.path == f"{ISSUES}/12/comments").content
    )
    assert decision["body"].startswith(TITLE)
    assert "**Costo:** 0.0000 USD en este issue hasta ahora." in decision["body"]
    ready = json.loads(next(r for r in api.seen if r.url.path == "/graphql").content)
    assert ready["variables"] == {"id": "PR_1"}
    assert "markPullRequestReadyForReview" in ready["query"]
    assert calls.count("DELETE /installation/token") == calls.count(
        "POST /app/installations/7/access_tokens"
    )
    assert TOKEN not in result.output
    assert "La CI del repo pasó" in result.output
    check = json.loads(
        next(r for r in api.seen if r.url.path == "/repos/org/tienda/check-runs").content
    )
    assert (check["name"], check["head_sha"], check["conclusion"]) == (
        "fragua/risk-level",
        "commit1",
        "neutral",
    )
    assert "Regla: El repo todavía no cumple" in check["output"]["summary"]
