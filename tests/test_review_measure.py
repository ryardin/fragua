"""Medición del Reviewer con bugs sembrados: qué frena y qué deja pasar."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from fragua.budget.guard import BudgetGuard, WarningLog
from fragua.cli import main as cli
from fragua.config.loader import FraguaConfig
from fragua.config.models import READ_ONLY, ReviewerPolicy, RoleRoute
from fragua.errors import FraguaError
from fragua.evals.datasets import SeededBugCase, SeededBugSpec, load_dataset
from fragua.evals.measure import MeasureBudget, fingerprint, with_measured_repos
from fragua.evals.review_measure import (
    CHECKS,
    ReviewerRunner,
    ReviewResult,
    ReviewStore,
    ReviewSubject,
    measurable,
    measure_reviews,
    review_markdown,
)
from fragua.gitio import git
from fragua.home import Home
from fragua.llm.messages import ModelError, ModelInterrupted, Reply, ToolCall, UnusableReply, Usage
from fragua.llm.router import ModelRouter
from fragua.obs.trace import RunContext
from fragua.review import Reviewer
from fragua.scaffold import create_example_dataset, github_example
from tests import test_measure
from tests.fakes import FakeClock, MemoryLedger, MemoryTraceSink, RecordingNotifier
from tests.helpers import make_run
from tests.test_coder import call
from tests.test_llm import NoPause, ScriptedProvider
from tests.test_measure import Measure
from tests.test_review import routing

NOW = datetime(2026, 1, 15, tzinfo=UTC)
run_measure = test_measure.run_measure


def says(text: str, *calls: ToolCall) -> Reply:
    return Reply(text, calls, Usage(1000, 100), "tools" if calls else "done")


def remark(path: str, kind: str = "bloqueo", text: str = "Falla") -> dict[str, object]:
    return {
        "archivo": path,
        "linea": 3,
        "severidad": "alta",
        "categoria": "lógica",
        "tipo": kind,
        "explicacion": text,
    }


def verdict(*remarks: dict[str, object]) -> Reply:
    return says("", call("dictamen", resumen="Revisado", hallazgos=list(remarks)))


# --- Los casos de ejemplo


@pytest.fixture(scope="module")
def local(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("ejemplo") / "datos"
    create_example_dataset(target)
    return target


def test_each_seeded_bug_applies_to_the_store(local: Path, tmp_path: Path) -> None:
    bugs = measurable(local, load_dataset(local).bugs)
    assert sum(case.spec.kind == "seeded" for case in bugs) == 6
    assert sum(case.spec.kind == "clean" for case in bugs) == 4
    golden = load_dataset(local).golden[0]
    for case in bugs:
        spec = case.spec
        assert (spec.repo, spec.base_commit) == (golden.spec.repo, golden.spec.base_commit)
        assert case.source == local.resolve()
        assert spec.title
        if spec.file:
            assert f"+++ b/{spec.file}" in case.diff
    copy = tmp_path / "tienda"
    git(tmp_path, "clone", "--quiet", str(local), str(copy))
    git(copy, "checkout", "--quiet", golden.spec.base_commit)
    for case in bugs:
        (tmp_path / "cambio.diff").write_text(case.diff, encoding="utf-8", newline="")
        git(copy, "apply", "--check", str(tmp_path / "cambio.diff"))


def test_on_github_the_seeded_bugs_use_the_published_store(tmp_path: Path) -> None:
    create_example_dataset(tmp_path / "datos", online=True)
    remote = github_example()
    for case in load_dataset(tmp_path / "datos").bugs:
        assert (case.spec.repo, case.source) == (remote.repo, remote.source)
        assert case.spec.base_commit == remote.base_commit


def test_a_case_says_all_of_its_origin_or_nothing() -> None:
    base = {"schema_version": 1, "kind": "clean"}
    assert SeededBugSpec.model_validate(base).source is None
    with pytest.raises(ValidationError, match="van juntos"):
        SeededBugSpec.model_validate({**base, "title": "Algo", "repo": "a/b"})
    case = SeededBugCase("python/x", "python", SeededBugSpec.model_validate(base), "")
    with pytest.raises(FraguaError, match=r"^datos: .*no dicen sobre qué versión.*python/x"):
        measurable(Path("datos"), [case])


# --- Una revisión


type Runner = Callable[[ScriptedProvider], ReviewerRunner]


@pytest.fixture
def runner(config: FraguaConfig, tmp_path: Path, sink: MemoryTraceSink, clock: FakeClock) -> Runner:
    def make(provider: ScriptedProvider) -> ReviewerRunner:
        rules = routing(RoleRoute(model="otro", max_output_tokens=1000, tools=READ_ONLY))
        guard = BudgetGuard(
            with_measured_repos(
                replace(config, routing=rules), [("fragua-example/tienda", "python")]
            ),
            MemoryLedger(),
            WarningLog(tmp_path / "w"),
            RecordingNotifier(),
            NoPause(),
        )
        budget = MeasureBudget(guard, Decimal(100), Decimal(1))
        router = ModelRouter(rules, {"fake": provider}, budget)
        reviewer = Reviewer(router, ReviewerPolicy(max_steps=3), lambda: None)

        def new_run(repo: str) -> RunContext:
            return replace(make_run(sink, clock), role="reviewer", repo=repo)

        scratch = tmp_path / "copias"
        scratch.mkdir(exist_ok=True)
        return ReviewerRunner(reviewer, budget, READ_ONLY, new_run, scratch)

    return make


def case(local: Path, name: str) -> SeededBugCase:
    return next(c for c in load_dataset(local).bugs if c.id == f"python/{name}")


def test_the_reviewer_sees_the_request_and_reads_the_store(local: Path, runner: Runner) -> None:
    provider = ScriptedProvider(
        [
            says("", call("leer", ruta="pedidos.py", desde=1)),
            verdict(remark("pedidos.py", text="No mira | si\nestá pendiente")),
        ]
    )
    result = runner(provider)(case(local, "cancelar-sin-control"), 2)
    assert (result.seeded, result.finished, result.blocked, result.detected) == (
        True,
        True,
        True,
        True,
    )
    assert result.bug_type == "missing-validation"
    assert result.repetition == 2
    assert result.blocks == ("pedidos.py:3 [lógica] No mira | si\nestá pendiente",)
    assert (result.calls, result.input_tokens, result.output_tokens) == (2, 2000, 200)
    assert result.cost_usd == Decimal("0.012")
    first = provider.requests[0]
    request = str(first.messages[0])
    assert "Cancelar pedidos" in request
    assert "Solo se pueden cancelar los pedidos pendientes." in request
    assert CHECKS in request
    # Nada delata que es una prueba ni qué bug tiene.
    assert "cancelar-sin-control" not in request
    assert "missing-validation" not in request
    # Leyó la tienda en la versión base.
    answer = str(provider.requests[1].messages[-1])
    assert "def cancelable(estado):" in answer


def test_blocking_elsewhere_is_not_detecting(local: Path, runner: Runner) -> None:
    provider = ScriptedProvider([verdict(remark("stock.py"), remark("pedidos.py", "riesgo"))])
    result = runner(provider)(case(local, "cancelar-sin-control"), 1)
    assert (result.blocked, result.detected, result.risks) == (True, False, 1)


def test_a_risk_on_a_clean_change_does_not_block(local: Path, runner: Runner) -> None:
    provider = ScriptedProvider([verdict(remark("stock.py", "riesgo"))])
    result = runner(provider)(case(local, "limpio-valor-stock"), 1)
    assert (result.seeded, result.bug_type, result.blocked, result.detected) == (
        False,
        None,
        False,
        False,
    )
    assert (result.risks, result.blocks) == (1, ())


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ([says("Mmm")] * 3, "límite de 3 pasos"),
        ([UnusableReply("se cortó la respuesta", Usage(1, 1))], "se cortó la respuesta"),
    ],
)
def test_a_review_without_verdict_counts_as_not_blocking(
    local: Path, runner: Runner, script: list[Reply | ModelError], reason: str
) -> None:
    result = runner(ScriptedProvider(script))(case(local, "error-silenciado"), 1)
    assert (result.finished, result.blocked, result.detected, result.blocks) == (
        False,
        False,
        False,
        (),
    )
    assert reason in result.detail


def test_a_failure_unrelated_to_the_reviewer_stops_the_measurement(
    local: Path, runner: Runner
) -> None:
    provider = ScriptedProvider([ModelInterrupted("sin conexión")])
    with pytest.raises(ModelInterrupted):
        runner(provider)(case(local, "error-silenciado"), 1)


# --- El informe


def result(name: str, seeded: bool = True, **changes: object) -> ReviewResult:
    base = ReviewResult(
        at=NOW,
        case_id=f"python/{name}",
        seeded=seeded,
        bug_type="rounding" if seeded else None,
        repetition=1,
        finished=True,
        blocked=seeded,
        detected=seeded,
        blocks=("precios.py:5 [lógica] Pierde | centavos",) if seeded else (),
        risks=0,
        detail="",
        calls=3,
        input_tokens=3000,
        output_tokens=300,
        cost_usd=Decimal("0.10"),
        seconds=20,
    )
    return base.model_copy(update=changes)


SUBJECT = ReviewSubject("modelo", "high", "abc", "k1", 3, 2, 1, Decimal("0.6"))


def test_report_gives_detection_and_false_positives() -> None:
    results = [
        result("a"),
        result("b", detected=False),
        result("c", blocked=False, detected=False, blocks=(), finished=False, detail="sin pasos"),
        result("d", seeded=False, blocked=True, blocks=("x.py:- [estilo] Feo",)),
        result("e", seeded=False, risks=2),
    ]
    text = review_markdown(SUBJECT, results)
    assert "# Medición del Reviewer con modelo" in text
    assert "- Revisiones hechas: 5 de 5" in text
    assert "**Bugs detectados: 1 de 3 (33%). Con 3 casos, el valor real puede estar" in text
    assert "- Con bug, frenó por otro archivo: 1." in text
    assert "**Falsos positivos: 1 de 2 (50%)." in text
    assert "no llegaron a un dictamen: 1." in text
    assert "Costo promedio por revisión: 0.1000 USD" in text
    assert "| python/a | 1 | rounding | sí | sí | 0 | 3 | 0.1000 | 20 |" in text
    assert "| python/e | 1 | limpio | no | - | 2 |" in text
    assert "- python/a, vuelta 1: precios.py:5 [lógica] Pierde | centavos" in text
    assert "- python/d, vuelta 1: x.py:- [estilo] Feo" in text
    assert "- python/c, vuelta 1: sin pasos" in text
    only_clean = review_markdown(SUBJECT, [result("e", seeded=False)])
    assert "Bugs detectados" not in only_clean
    assert "frenó por otro archivo" not in review_markdown(SUBJECT, [result("a")])
    assert "Resultado" not in review_markdown(SUBJECT, [])


def test_interrupted_measurement_continues_where_it_stopped(tmp_path: Path) -> None:
    store = ReviewStore(tmp_path)
    spec = SeededBugSpec.model_validate({"schema_version": 1, "kind": "clean"})
    cases = [SeededBugCase(f"python/{n}", "python", spec, "") for n in ("a", "b")]
    seen: list[tuple[str, int]] = []

    def run_case(found: SeededBugCase, number: int) -> ReviewResult:
        seen.append((found.id, number))
        if len(seen) == 3:
            raise FraguaError("cortado")
        return result(found.id.split("/")[1], seeded=False, repetition=number)

    with pytest.raises(FraguaError):
        measure_reviews(cases, 2, store, run_case, lambda _: None)
    seen.clear()
    measure_reviews(cases, 2, store, run_case, lambda _: None)
    assert seen == [("python/a", 2), ("python/b", 2)]
    assert len(store.results()) == 4
    (tmp_path / "revisiones.jsonl").write_text('{"schema_version": 1}\n', encoding="utf-8")
    with pytest.raises(FraguaError, match="resultado inválido"):
        store.results()


def test_each_reviewer_change_is_another_measurement(config: FraguaConfig) -> None:
    routing_rules, policies = config.routing, config.policies
    coder = fingerprint(config, "d1")
    key = fingerprint(config, "d1", "reviewer")
    assert key != coder

    def with_reviewer(**changes: object) -> FraguaConfig:
        role = routing_rules.roles["reviewer"].model_copy(update=changes)
        roles = {**routing_rules.roles, "reviewer": role}
        return replace(config, routing=routing_rules.model_copy(update={"roles": roles}))

    others = [
        with_reviewer(effort="low"),
        with_reviewer(max_output_tokens=1),
        replace(
            config, policies=policies.model_copy(update={"reviewer": ReviewerPolicy(max_steps=2)})
        ),
    ]
    assert len({fingerprint(other, "d1", "reviewer") for other in others} | {key}) == 4
    # Cambiar al Reviewer no cambia la medición del Coder.
    assert {fingerprint(other, "d1") for other in others} == {coder}


# --- Comando


def test_reviewer_measurement_from_start_to_finish(
    run_measure: Measure,
    home: Home,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def docker(*_: object) -> None:
        raise FraguaError("llegó a Docker")

    monkeypatch.setattr(cli, "check_docker", docker)
    options = ("--role", "reviewer", "--max-usd", "5", "--cases", "3", "--example", "local")
    quota = ModelInterrupted("se alcanzó el límite de uso")
    code, output = run_measure(
        ScriptedProvider(
            [
                # cancelar-sin-control: lo frena por el archivo del bug.
                verdict(remark("pedidos.py")),
                # cuotas-pierden-centavos: no lo ve.
                verdict(),
                quota,
            ]
        ),
        *options,
    )
    assert code == 1
    assert "Modelo: anthropic/claude-sonnet-5-5" in output
    assert "Revisiones: 3 (3 casos con bug y 0 sin bug), faltan 3." in output
    assert "[1/3] python/cancelar-sin-control: detectó el bug." in output
    assert "[2/3] python/cuotas-pierden-centavos: no detectó el bug." in output
    assert "se cortó: se alcanzó el límite de uso" in output

    code, output = run_measure(ScriptedProvider([verdict(remark("textos.py"))]), *options)
    assert code == 0, output
    assert "faltan 1." in output
    assert "[3/3] python/datos-expuestos: detectó el bug." in output
    assert "**Bugs detectados: 2 de 3 (67%)." in output
    (folder,) = home.measurements.iterdir()
    assert folder.name.startswith("reviewer-anthropic-claude-sonnet-5-5-")
    assert (folder / "informe.md").read_text("utf-8") in output
    lines = (folder / "revisiones.jsonl").read_text("utf-8").splitlines()
    assert [json.loads(line)["detected"] for line in lines] == [True, False, True]

    code, output = run_measure(ScriptedProvider([]), *options, "--cases", "7")
    assert code == 1
    assert "[7/7] python/limpio-capitalizar" not in output
    assert "(4 casos con bug y 3 sin bug), faltan 4." in output


def test_reviewer_measurement_needs_seeded_bugs(run_measure: Measure, tmp_path: Path) -> None:
    empty = tmp_path / "vacío"
    empty.mkdir()
    code, output = run_measure(ScriptedProvider([]), "--role", "reviewer", "--dataset", str(empty))
    assert code == 1
    assert "no tiene casos en seeded_bugs" in output
