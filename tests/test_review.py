"""El Reviewer: otro modelo revisa el PR sin ver el trabajo del Coder."""

import json
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from fragua.app.pulls import LineComment, PullClient
from fragua.app.tokens import TokenCache
from fragua.budget.entries import JsonlBudgetLedger
from fragua.budget.guard import BudgetGuard, WarningLog
from fragua.cli import main as cli
from fragua.coder.agent import Previous, Status
from fragua.config.loader import FraguaConfig
from fragua.config.models import (
    READ_ONLY,
    Mode,
    ModelEntry,
    ReviewerPolicy,
    RoleRoute,
    RoutingRulesFile,
    ToolName,
)
from fragua.errors import Cancelled, FraguaError
from fragua.gitio import git
from fragua.home import Home
from fragua.llm.messages import Reply, ToolResults, UserMessage
from fragua.llm.router import ModelRouter
from fragua.llm.untrusted import Untrusted
from fragua.modes.kill_switch import KillSwitch
from fragua.obs.trace import RunContext
from fragua.review import (
    Change,
    Kind,
    Remark,
    Review,
    Reviewer,
    ReviewLimit,
    Severity,
    commentable,
    evidence,
    publication,
    read_only,
    signals,
)
from fragua.run import Job
from fragua.state.store import Key, WorkState
from fragua.work import (
    BLOCKS,
    CI_PASSED,
    FIX_REVIEW,
    NOT_REVIEWED,
    OPENED,
    REVIEW,
    REVIEW_BLOCKED,
    REVIEWED,
    REVIEWED_RISKS,
    Coding,
)
from tests.conftest import INSPECTOR
from tests.fakes import (
    FakeClock,
    FakeSwitchSource,
    MemoryLedger,
    MemoryTraceSink,
    RecordingNotifier,
)
from tests.helpers import make_run
from tests.test_app import TOKEN, FakeApi
from tests.test_coder import FILES, call, says
from tests.test_llm import NoPause, ScriptedProvider
from tests.test_run import REPO, FakeWriter, Setup, config_with, marking
from tests.test_work import (
    GREEN,
    HUMAN,
    PULLS,
    Fixes,
    coding,
    connected_repo,
    fake_job,
    proposal_repo,
    proposal_repo_and_fix,
    solution,
)
from tests.test_workspace import make_bare

# La configuración


def routing(reviewer: RoleRoute) -> RoutingRulesFile:
    entry = ModelEntry(
        provider="fake", input_usd_per_mtok=Decimal(4), output_usd_per_mtok=Decimal(20)
    )
    return RoutingRulesFile(
        schema_version=1,
        models={"m": entry, "otro": entry},
        roles={"coder": RoleRoute(model="m"), "reviewer": reviewer},
    )


@pytest.mark.scenario("RTR-002-S1")
def test_the_reviewer_cannot_use_the_coders_model(config_dir: Path) -> None:
    with pytest.raises(ValueError, match="el mismo modelo que el Coder"):
        routing(RoleRoute(model="m"))
    assert routing(RoleRoute(model="m", adversarial=True))
    assert routing(RoleRoute(model="otro"))
    path = config_dir / "routing_rules.yaml"
    path.write_text(
        path.read_text("utf-8").replace("model: example-reviewer", "model: example-coder"),
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli.app, ["config", "validate", str(config_dir)])
    assert result.exit_code != 0
    assert "el mismo modelo que el Coder" in str(result.exception)


def test_the_reviewer_can_only_read() -> None:
    with pytest.raises(ValueError, match="solo puede leer: sacá editar, ejecutar"):
        routing(RoleRoute(model="otro", tools=(ToolName.READ, ToolName.EDIT, ToolName.EXECUTE)))
    assert routing(RoleRoute(model="otro", tools=READ_ONLY))


# El agente


DIFF = """\
diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,3 @@
 def suma(a, b):
-    return a - b
+    return a + b
+
diff --git a/viejo.py b/viejo.py
--- a/viejo.py
+++ /dev/null
@@ -1 +0,0 @@
-y = 2
"""
CHANGE = Change("Sumar mal", "La suma resta", "issue #7", DIFF, "fragua/test-diff: pasó. Nada")
BLOCK: dict[str, object] = {
    "archivo": "app.py",
    "linea": 2,
    "severidad": "alta",
    "categoria": "lógica",
    "tipo": "bloqueo",
    "explicacion": "Falta el caso negativo",
}
RISK: dict[str, object] = {
    **BLOCK,
    "linea": 40,
    "severidad": "baja",
    "tipo": "riesgo",
    "explicacion": "Lento",
}


def verdict(*remarks: dict[str, object], summary: str = "Revisado") -> Reply:
    return says("", call("dictamen", resumen=summary, hallazgos=list(remarks)))


type MakeReviewer = Callable[..., Reviewer]


@pytest.fixture
def reviewing(sink: MemoryTraceSink, clock: FakeClock) -> RunContext:
    return replace(make_run(sink, clock), role="reviewer")


@pytest.fixture
def make_reviewer(config: FraguaConfig, tmp_path: Path) -> MakeReviewer:
    def make(
        provider: ScriptedProvider, steps: int = 30, allowed: Callable[[], None] = lambda: None
    ) -> Reviewer:
        rules = routing(RoleRoute(model="otro", max_output_tokens=1000, tools=READ_ONLY))
        guard = BudgetGuard(
            replace(config, routing=rules),
            MemoryLedger(),
            WarningLog(tmp_path / "w"),
            RecordingNotifier(),
            NoPause(),
        )
        router = ModelRouter(rules, {"fake": provider}, guard)
        return Reviewer(router, ReviewerPolicy(max_steps=steps), allowed)

    return make


@pytest.fixture
def base(tmp_path: Path) -> Path:
    return make_bare(tmp_path, FILES)


@pytest.mark.scenario("REV-001-S1")
@pytest.mark.scenario("REV-003-S1")
def test_the_reviewer_sees_the_change_and_reads_the_base(
    make_reviewer: MakeReviewer, reviewing: RunContext, base: Path, sink: MemoryTraceSink
) -> None:
    provider = ScriptedProvider(
        [
            says(
                "",
                call("leer", ruta="app.py", desde=1),
                call("buscar", expresion="suma", archivos="**"),
            ),
            verdict(BLOCK, RISK, summary="Casi"),
        ]
    )
    toolbox = read_only(base, "HEAD", READ_ONLY)
    found = make_reviewer(provider).review(reviewing, CHANGE, toolbox)
    assert found == Review(
        "Casi",
        (
            Remark("app.py", 2, Severity.HIGH, "lógica", Kind.BLOCK, "Falta el caso negativo"),
            Remark("app.py", 40, Severity.LOW, "lógica", Kind.RISK, "Lento"),
        ),
    )
    first = provider.requests[0]
    assert [tool.name for tool in first.tools] == ["leer", "listar", "buscar", "dictamen"]
    request = first.messages[0]
    assert isinstance(request, UserMessage)
    seen = [part.text for part in request.parts if isinstance(part, Untrusted)]
    # El pedido, el diff y los controles; nada del Coder.
    assert seen == ["Sumar mal\n\nLa suma resta", DIFF, "fragua/test-diff: pasó. Nada"]
    read = provider.requests[1].messages[-1]
    assert isinstance(read, ToolResults)
    # Lee la versión base: la de antes del cambio.
    assert "return a - b" in read.results[0].output.text
    assert "app.py:1:def suma" in read.results[1].output.text
    finished = [e.data for e in sink.events if e.event == "review_finished"]
    assert finished == [{"blocks": 1, "risks": 1}]


def test_the_reviewer_cannot_write_even_if_asked(
    make_reviewer: MakeReviewer, reviewing: RunContext, base: Path
) -> None:
    provider = ScriptedProvider(
        [says("", call("editar", ruta="app.py", buscar="-", reemplazar="+")), verdict()]
    )
    toolbox = read_only(base, "HEAD", (*READ_ONLY, ToolName.EDIT, ToolName.EXECUTE))
    assert [tool.name for tool in toolbox.tools()] == ["leer", "listar", "buscar"]
    assert make_reviewer(provider).review(reviewing, CHANGE, toolbox) == Review("Revisado")
    denied = provider.requests[1].messages[-1]
    assert isinstance(denied, ToolResults)
    assert denied.results[0].failed
    assert "no está permitida" in denied.results[0].output.text


def test_a_wrong_or_missing_verdict_is_asked_again(
    make_reviewer: MakeReviewer, reviewing: RunContext, base: Path
) -> None:
    wrong = {**BLOCK, "tipo": "quizás"}
    provider = ScriptedProvider(
        [
            says("Me parece bien"),
            says(
                "", call("dictamen", resumen="x", hallazgos=[wrong]), call("listar", patron="*.py")
            ),
            verdict(BLOCK),
        ]
    )
    found = make_reviewer(provider).review(reviewing, CHANGE, read_only(base, "HEAD", READ_ONLY))
    assert [remark.kind for remark in found.remarks] == [Kind.BLOCK]
    reminder = provider.requests[1].messages[-1]
    assert isinstance(reminder, UserMessage)
    assert reminder.parts == ("Terminá llamando a `dictamen`.",)
    answers = provider.requests[2].messages[-1]
    assert isinstance(answers, ToolResults)
    assert answers.results[0].failed
    assert "dictamen inválido" in answers.results[0].output.text
    assert answers.results[1].output.text == "app.py\nmodelo.gen.py"


def test_the_review_has_a_step_limit_and_can_be_stopped(
    make_reviewer: MakeReviewer, reviewing: RunContext, base: Path
) -> None:
    toolbox = read_only(base, "HEAD", READ_ONLY)
    with pytest.raises(ReviewLimit, match="2 pasos"):
        make_reviewer(ScriptedProvider([says("a"), says("b")]), steps=2).review(
            reviewing, CHANGE, toolbox
        )

    def stopped() -> None:
        raise Cancelled("detenida")

    with pytest.raises(Cancelled):
        make_reviewer(ScriptedProvider([]), allowed=stopped).review(reviewing, CHANGE, toolbox)


# Cómo se publica


def test_only_lines_shown_in_the_diff_can_be_commented() -> None:
    assert commentable(DIFF) == {"app.py": frozenset({1, 2, 3})}


def remark(kind: Kind, line: int | None, path: str = "app.py", text: str = "Ojo @ana") -> Remark:
    return Remark(path, line, Severity.MEDIUM, "seguridad", kind, text)


def test_the_review_goes_by_line_and_the_rest_in_its_body() -> None:
    review = Review(
        "Resumen\x1b[31m",
        (remark(Kind.BLOCK, 2), remark(Kind.RISK, 9), remark(Kind.RISK, None, "otro.py")),
    )
    body, comments = publication(review, DIFF, lambda text: text.replace("\x1b[31m", ""))
    assert comments == (LineComment("app.py", 2, "**Bloqueo** · media · seguridad\n\nOjo @ana"),)
    assert body == (
        "Revisión del Reviewer de Fragua (otro modelo, sin ver el trabajo del Coder): encontró "
        "1 bloqueo y 2 riesgos.\n\nResumen\n\nFuera de las líneas del cambio:\n"
        "- `app.py:9` **Riesgo** · media · seguridad: Ojo @ana\n"
        "- `otro.py` **Riesgo** · media · seguridad: Ojo @ana"
    )


@pytest.mark.parametrize(
    ("remarks", "said"),
    [
        ((), "no encontró bloqueos ni riesgos"),
        ((remark(Kind.RISK, 2),), "no encontró bloqueos; marcó 1 riesgo"),
        ((remark(Kind.BLOCK, 2), remark(Kind.BLOCK, 3)), "encontró 2 bloqueos"),
    ],
)
def test_the_review_says_what_it_found(remarks: tuple[Remark, ...], said: str) -> None:
    body, _ = publication(Review("", remarks), DIFF, str)
    assert body == (
        f"Revisión del Reviewer de Fragua (otro modelo, sin ver el trabajo del Coder): {said}."
    )


def test_long_lists_are_cut() -> None:
    many = tuple(remark(Kind.RISK, None, f"f{n}.py") for n in range(23))
    body, _ = publication(Review("", many), DIFF, str)
    assert "`f19.py`" in body
    assert "`f20.py`" not in body
    assert body.endswith("Y 3 más.")


@pytest.mark.scenario("REV-004-S1")
def test_blocks_go_to_the_coder_and_risks_to_whoever_decides() -> None:
    review = Review("Dos cosas", (remark(Kind.BLOCK, 2, text="Resta"), remark(Kind.RISK, None)))
    assert evidence(review) == "Dos cosas\n- `app.py:2` [media, seguridad]: Resta"
    assert signals(review) == [
        {
            "path": "app.py",
            "line": None,
            "severity": "media",
            "category": "seguridad",
            "text": "Ojo @ana",
        }
    ]


def test_the_review_is_published_as_a_comment_never_an_approval() -> None:
    api = FakeApi()
    path = f"{PULLS}/12/reviews"
    api.on("POST", path, httpx.Response(200, json={}))
    client = PullClient(api.client(), lambda repo: TOKEN)
    client.review(REPO, 12, "c0ffee", "cuerpo", [LineComment("app.py", 2, "ojo")])
    sent = json.loads(api.seen[-1].content)
    assert sent == {
        "commit_id": "c0ffee",
        "event": "COMMENT",
        "body": "cuerpo",
        "comments": [{"path": "app.py", "line": 2, "side": "RIGHT", "body": "ojo"}],
    }


def test_if_github_rejects_a_line_the_comments_go_in_the_body() -> None:
    api = FakeApi()
    path = f"{PULLS}/12/reviews"
    replies = iter([httpx.Response(422, json={}), httpx.Response(200, json={})])
    api.on("POST", path, lambda request: next(replies))
    client = PullClient(api.client(), lambda repo: TOKEN)
    client.review(REPO, 12, "c0ffee", "cuerpo", [LineComment("app.py", 2, "ojo")])
    sent = json.loads(api.seen[-1].content)
    assert sent == {"commit_id": "c0ffee", "event": "COMMENT", "body": "cuerpo\n\n`app.py:2` ojo"}
    api.on("POST", path, httpx.Response(500, json={}))
    with pytest.raises(FraguaError, match="publicar la revisión del PR #12"):
        client.review(REPO, 12, "c0ffee", "cuerpo", [])


# En el PR


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(
        WorkState(tmp_path / "work.db"), FakeWriter(), MemoryTraceSink(), FakeClock(), [], []
    )


def with_review(
    worker: Coding, *reviews: Review | Exception, seen: list[tuple[str, str]] | None = None
) -> Coding:
    pending = list(reviews)

    def inspect(job: Job, source: Path, base: str, diff: str, checks: str) -> Review:
        if seen is not None:
            seen.append((diff, checks))
        result = pending.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return replace(worker, reviewer=inspect)


APPROVED = Review("Bien", (remark(Kind.RISK, None, text="Revisar @ana"),))
BLOCKED = Review("Mal", (remark(Kind.BLOCK, 1, text="Resta"),))


def test_with_the_ci_green_the_reviewer_reviews_the_pr(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    seen: list[tuple[str, str]] = []
    worker = with_review(coding(found, setup.messages), APPROVED, seen=seen)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    note = f"{CI_PASSED} {REVIEWED_RISKS.format(risks='1 riesgo')}"
    assert setup.writer.calls[-3:] == [
        "revisión del PR #12 en c0ffee",
        f"comentario: {OPENED.format(number=12)} {note} {HUMAN} {REVIEW}",
        "in-progress->needs-human-approval",
    ]
    diff, checks = seen[0]
    assert "+y = 2" in diff
    assert checks == "CI del repo: pasó"
    body = setup.writer.published[0][1]
    assert "@\u200bana" in body
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["review"] == {"risks": signals(APPROVED)}
    assert "La CI pasó. Revisa el Reviewer…" in setup.messages


def test_a_block_is_corrected_by_the_coder(setup: Setup, tmp_path: Path) -> None:
    fixes = Fixes()
    repo, tree = proposal_repo_and_fix(tmp_path, fixes)
    config = config_with(tmp_path, Mode.NORMAL)

    found = solution(
        repo, git(repo, "rev-parse", "HEAD~2").strip(), tree, Status.SOLVED, ("app.py",)
    )
    worker = with_review(
        coding(found, setup.messages, GREEN, GREEN, fixes=fixes), BLOCKED, Review("Ahora sí")
    )
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert [retry.previous for retry in fixes.asked] == [Previous.REVIEW]
    assert fixes.asked[0].evidence == "Mal\n- `app.py:1` [media, seguridad]: Resta"
    calls = setup.writer.calls
    assert f"commit en agent/7-sumar-el-descuento: {FIX_REVIEW.format(number=7)}" in calls
    assert calls.count("revisión del PR #12 en c0ffee") == 1
    assert calls[-2] == (
        f"comentario: {OPENED.format(number=12)} {CI_PASSED} {REVIEWED} {HUMAN} {REVIEW}\n\n"
        "Correcciones:\n1. El Reviewer bloqueó el PR (1 bloqueo). El Coder lo corrigió: "
        "Faltaba el caso de @\u200bbeto"
    )
    assert calls[-1] == "in-progress->needs-human-approval"


def test_without_corrections_a_block_goes_to_a_person(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    worker = with_review(coding(found, setup.messages, max_retries=0), BLOCKED)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[-2:] == [
        f"comentario: {OPENED.format(number=12)} {REVIEW_BLOCKED}",
        "in-progress->needs-human-decision",
    ]
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["reason"] == "review_blocked"
    assert setup.messages[-1].endswith(f"{BLOCKS}; queda para una persona.")


def test_if_the_reviewer_fails_the_pr_says_so(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    worker = with_review(coding(found, setup.messages), FraguaError("sin modelo"))
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    note = f"{CI_PASSED} {NOT_REVIEWED} {HUMAN}"
    assert setup.writer.calls[-2] == f"comentario: {OPENED.format(number=12)} {note} {REVIEW}"
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["review"] == {"error": "sin modelo"}
    assert "El Reviewer no pudo revisar: sin modelo" in setup.messages


def test_stopping_during_the_review_pauses_the_work(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    worker = with_review(coding(found, setup.messages), Cancelled("lo detuviste"))
    with pytest.raises(KeyboardInterrupt):
        setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.state == "paused"
    assert not any("revisión" in call for call in setup.writer.calls)


# En la CLI


def test_run_reviews_with_the_configured_reviewer(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = connected_repo(home)
    repo, base, _ = proposal_repo(tmp_path)
    api = FakeApi()
    api.on(
        "GET",
        "/repos/org/tienda/issues/7",
        httpx.Response(200, json={"title": "Sumar", "body": "b", "state": "open", "comments": 0}),
    )
    provider = ScriptedProvider([verdict(BLOCK)])
    seen: list[str] = []

    def providers(rules: RoutingRulesFile) -> dict[str, ScriptedProvider]:
        seen.append(rules.roles["reviewer"].model)
        return {"anthropic": provider}

    monkeypatch.setattr(cli, "build_providers", providers)
    switch = KillSwitch([FakeSwitchSource()])

    def token(repo: str) -> str:
        return TOKEN

    inspect = INSPECTOR(
        api.client(), cast(TokenCache, token), home.config, switch, home.state, "central"
    )
    found = inspect(fake_job(entry), repo, base, DIFF, "CI del repo: pasó")
    assert found.blocks[0].text == "Falta el caso negativo"
    assert seen == ["claude-sonnet-5-5"]
    request = provider.requests[0]
    assert request.model == "claude-sonnet-5-5"
    assert [tool.name for tool in request.tools] == ["leer", "listar", "buscar", "dictamen"]
    spent = JsonlBudgetLedger(home.state / "ledger", "central").entries()
    assert [(e.run_id.split("-")[0], e.issue) for e in spent] == [("review", 7)]
