import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua.budget.guard import BudgetGuard, WarningLog
from fragua.cli import main as cli
from fragua.coder.agent import NewTests, Status
from fragua.config.loader import FraguaConfig
from fragua.config.models import CoderPolicy, Endpoint
from fragua.errors import FraguaError
from fragua.evals.datasets import GoldenCase, load_dataset
from fragua.evals.measure import (
    CaseLimit,
    CaseResult,
    MeasureBudget,
    SpendLimit,
    Store,
    Subject,
    fingerprint,
    measure,
    pending,
    to_markdown,
    wilson,
    with_files,
    with_measured_repos,
)
from fragua.gitio import git
from fragua.home import Home
from fragua.llm.messages import ModelInterrupted, Reply, ToolCall, UnusableReply, Usage
from fragua.scaffold import create_config, create_example_dataset
from tests.conftest import commit_all
from tests.fakes import FakeClock, MemoryLedger, MemoryTraceSink, RecordingNotifier
from tests.helpers import make_run, replace_in
from tests.test_llm import NoPause, ScriptedProvider, rules
from tests.test_workspace import make_bare

NOW = datetime(2026, 1, 15, tzinfo=UTC)


def result(case: str, repetition: int = 1, **changes: object) -> CaseResult:
    base = CaseResult(
        at=NOW,
        case_id=case,
        title="Un | título",
        repetition=repetition,
        status=Status.SOLVED,
        resolved=True,
        detail="listo",
        verifications=1,
        calls=4,
        input_tokens=1000,
        output_tokens=100,
        cost_usd=Decimal("0.10"),
        seconds=30,
    )
    return base.model_copy(update=changes)


@pytest.fixture
def cases(tmp_path: Path) -> tuple[GoldenCase, ...]:
    create_example_dataset(tmp_path / "ejemplo")
    return load_dataset(tmp_path / "ejemplo").golden


# --- Gasto


@pytest.mark.scenario("EVAL-007-S3")
def test_measurement_and_issue_have_their_own_limits(
    config: FraguaConfig, tmp_path: Path, sink: MemoryTraceSink, clock: FakeClock
) -> None:
    ledger = MemoryLedger()
    guard = BudgetGuard(
        replace(config, routing=rules()),
        ledger,
        WarningLog(tmp_path / "w"),
        RecordingNotifier(),
        NoPause(),
    )
    run = make_run(sink, clock, issue=None)
    # Cada millón de tokens de salida cuesta 20 USD: 50.000 son 1 USD.
    budget = MeasureBudget(guard, Decimal(3), Decimal(2), spent=Decimal(1))
    budget.authorize_model_call(run, "m", 0, 100_000)
    budget.record_model_call(run, "m", 0, 75_000)
    assert (budget.spent, budget.case_spent) == (Decimal("2.5"), Decimal("1.5"))
    assert len(ledger.items) == 1
    with pytest.raises(SpendLimit, match="tope de 3 USD"):
        budget.authorize_model_call(run, "m", 0, 26_000)
    budget.limit = Decimal(10)
    with pytest.raises(CaseLimit, match="2 USD por issue"):
        budget.authorize_model_call(run, "m", 0, 26_000)
    budget.case.clear()
    budget.authorize_model_call(run, "m", 0, 26_000)
    # Los límites de la configuración siguen vigentes (20 USD por día).
    budget.limit = budget.case_limit = Decimal(1000)
    with pytest.raises(FraguaError, match="presupuesto agotado: día"):
        budget.authorize_model_call(run, "m", 0, 1_000_000)


def test_measured_repo_does_not_need_to_be_connected(
    config: FraguaConfig, cases: tuple[GoldenCase, ...]
) -> None:
    repos = [(case.spec.repo, case.spec.stack) for case in cases]
    measured = with_measured_repos(config, repos)
    assert measured.repo("fragua-example/tienda").stack == "python"
    assert len(measured.repos.repos) == len(config.repos.repos) + 1
    assert with_measured_repos(measured, repos) == measured


# --- Qué se mide


def test_each_change_is_another_measurement(config: FraguaConfig) -> None:
    key = fingerprint(config, "d1")
    assert fingerprint(config, "d1") == key
    routing, policies = config.routing, config.policies
    coder = routing.roles["coder"]
    entry = routing.models[coder.model]
    endpoint = Endpoint(url="https://ia.ejemplo.com")

    def with_role(**changes: object) -> FraguaConfig:
        roles = {**routing.roles, "coder": coder.model_copy(update=changes)}
        return replace(config, routing=routing.model_copy(update={"roles": roles}))

    def with_routing(**changes: object) -> FraguaConfig:
        return replace(config, routing=routing.model_copy(update=changes))

    issue = policies.budget.issue.model_copy(update={"limit_usd": Decimal(1)})
    budget = policies.budget.model_copy(update={"issue": issue})
    others = [
        with_role(model="example-reviewer"),
        with_role(effort="low"),
        with_role(max_output_tokens=1),
        with_routing(
            models={**routing.models, coder.model: entry.model_copy(update={"provider": "x"})}
        ),
        with_routing(providers={entry.provider: endpoint}),
        replace(config, policies=policies.model_copy(update={"coder": CoderPolicy(max_retries=0)})),
        replace(config, policies=policies.model_copy(update={"budget": budget})),
    ]
    keys = {fingerprint(other, "d1") for other in others} | {key, fingerprint(config, "d2")}
    assert len(keys) == len(others) + 2
    # Conectar un repo no cambia lo que se mide.
    repos = config.repos.model_copy(update={"repos": ()})
    assert fingerprint(replace(config, repos=repos), "d1") == key


def test_acceptance_files_are_added_to_the_proposal(tmp_path: Path) -> None:
    source = make_bare(tmp_path, {"a.py": "1\n", "test.py": "débil\n"})
    folder = tmp_path / "aceptación"
    (folder / "sub").mkdir(parents=True)
    (folder / "test.py").write_bytes(b"fuerte\r\n")
    (folder / "sub" / ".gitignore").write_text("*", "utf-8")
    (folder / "sub" / "ñ.py").write_text("2", "utf-8")
    before = git(source, "for-each-ref")
    tree = with_files(source, "HEAD", folder)
    names = git(source, "-c", "core.quotepath=off", "ls-tree", "-r", "--name-only", tree)
    assert names.splitlines() == ["a.py", "sub/.gitignore", "sub/ñ.py", "test.py"]
    assert git(source, "cat-file", "-s", f"{tree}:test.py").strip() == str(len("fuerte\r\n"))
    assert git(source, "for-each-ref") == before


# --- Retomar


@pytest.mark.scenario("EVAL-007-S1")
def test_interrupted_measurement_continues_where_it_stopped(
    tmp_path: Path, cases: tuple[GoldenCase, ...]
) -> None:
    store = Store(tmp_path / "medición")
    asked: list[tuple[str, int]] = []
    seen: list[CaseResult] = []

    def run_case(case: GoldenCase, repetition: int) -> tuple[CaseResult, str]:
        asked.append((case.spec.title, repetition))
        if len(asked) == 3:
            raise FraguaError("sin cuota")
        return result(case.id, repetition), "+ñ\r\n"

    two = cases[:2]
    with pytest.raises(FraguaError, match="sin cuota"):
        measure(two, 2, store, run_case, seen.append)
    measure(two, 2, store, run_case, seen.append)
    a, b = (case.spec.title for case in two)
    assert asked == [(a, 1), (b, 1), (a, 2), (a, 2), (b, 2)]
    assert store.results() == tuple(seen)
    assert len(seen) == 4
    assert pending(two, 2, seen) == []
    assert pending(cases[:3], 1, seen) == [(cases[2], 1)]
    saved = tmp_path / "medición" / "cambios" / "fragua-example__tienda__01-2.diff"
    assert saved.read_bytes() == "+ñ\r\n".encode()


@pytest.mark.parametrize("line", ['{"a": ', '{"a": 1}'])
def test_damaged_results_are_not_ignored(tmp_path: Path, line: str) -> None:
    (tmp_path / "resultados.jsonl").write_text(line + "\n", "utf-8")
    with pytest.raises(FraguaError, match=r"resultados\.jsonl:1"):
        Store(tmp_path).results()


# --- Informe


def test_confidence_interval() -> None:
    low, high = wilson(16, 20)
    assert (round(low, 3), round(high, 3)) == (0.584, 0.919)
    assert wilson(0, 20)[0] == pytest.approx(0)
    assert wilson(20, 20)[1] == pytest.approx(1)
    assert round(wilson(20, 20)[0], 3) == 0.839


SUBJECT = Subject("gemini/x", None, "d1", "k1", 2, 2, Decimal("0.5"))


def test_report_separates_wrong_proposals_from_missing_ones() -> None:
    text = to_markdown(
        SUBJECT,
        [
            result("o/a/02", status=Status.NO_CHANGES, resolved=False, detail="no\nentendí"),
            result("o/a/01"),
            result("o/a/01", 2, resolved=False, detail="no pasa"),
        ],
    )
    for expected in (
        "Intentos hechos: 3 de 4",
        "Gasto total: 0.5000 USD",
        "**Resueltos: 1 de 3 (33%).** Con 2 issues",
        "presentadas como listas: 2. De ellas, 1 no resolvían",
        "promedio por intento: 0.1000 USD",
        "por issue resuelto: 0.3000 USD",
        "| o/a/01 | 1 | sí | resuelto | 4 | 0.1000 | 30 | Un \\| título |",
        "- o/a/01, vuelta 2: no pasa\n- o/a/02, vuelta 1: no entendí",
    ):
        assert expected in text
    # El intervalo usa los 2 issues distintos, no los 3 intentos.
    low, high = wilson(2 / 3, 2)
    assert f"entre {low:.0%} y {high:.0%}" in text
    none = to_markdown(SUBJECT, [result("o/a/01", resolved=False)])
    assert "por issue resuelto" not in none
    assert "Tests nuevos" not in none
    checked = to_markdown(
        SUBJECT,
        [
            result("o/a/01", new_tests=NewTests.CATCH),
            result("o/a/02", new_tests=NewTests.CATCH),
            result("o/a/03", new_tests=NewTests.MISS),
            result("o/a/04", new_tests=NewTests.NONE),
        ],
    )
    assert "en 2 fallan sin el resto del cambio, en 1 pasan igual y en 1 no hay" in checked
    assert "Resultado" not in to_markdown(SUBJECT, [])


# --- Comando


def says(text: str, *calls: ToolCall) -> Reply:
    return Reply(text, calls, Usage(1000, 100), "tools" if calls else "done")


def edit(old: str, new: str) -> Reply:
    arguments = {"ruta": "precios.py", "buscar": old, "reemplazar": new}
    return says("", ToolCall("1", "editar", arguments))


type Measure = Callable[..., tuple[int, str]]


@pytest.fixture
def run_measure(home: Home, monkeypatch: pytest.MonkeyPatch) -> Measure:
    create_config(home.config)

    def invoke(provider: ScriptedProvider, *options: str) -> tuple[int, str]:
        monkeypatch.setattr("fragua.llm.providers.ClaudeProvider", lambda: provider)
        outcome = CliRunner().invoke(cli.app, ["evals", "measure", *options])
        return outcome.exit_code, f"{outcome.output}{outcome.exception or ''}"

    return invoke


@pytest.mark.scenario("EVAL-007-S1")
@pytest.mark.scenario("EVAL-007-S2")
def test_measurement_from_start_to_finish(image: str, run_measure: Measure, home: Home) -> None:
    discount = edit("return precio - porcentaje", "return precio - precio * porcentaje / 100")
    quota = ModelInterrupted("se alcanzó el límite de uso")
    options = ("--max-usd", "5", "--cases", "4", "--example", "local")
    code, output = run_measure(
        ScriptedProvider(
            [
                *(discount, says("Era un porcentaje")),
                # Pasa los tests del proyecto, pero no resuelve el issue.
                *(edit("return neto * tasa / 100", "return neto"), says("Listo")),
                *(says("", ToolCall("1", "listar", {"patron": "**"})), quota),
            ]
        ),
        *options,
    )
    assert code == 1
    assert "Intentos: 4, faltan 4." in output
    assert "[1/4] fragua-example/tienda/01: resuelto (resuelto)" in output
    assert "[2/4] fragua-example/tienda/02: no resuelto (resuelto)" in output
    assert "se cortó: se alcanzó el límite de uso" in output
    assert "repetí el mismo comando" in output

    # Una respuesta inservible es del modelo: cuenta como no resuelto y sigue con el próximo.
    provider = ScriptedProvider([UnusableReply("se detuvo", Usage(1000, 100)), says("No entiendo")])
    code, output = run_measure(provider, *options)
    assert code == 0, output
    assert "Intentos: 4, faltan 2." in output
    # Cinco llamadas de la primera parte: también la del intento que se cortó.
    assert "Ya gastado: 0.0300 USD" in output
    assert "**Resueltos: 1 de 4 (25%).**" in output
    assert "presentadas como listas: 2. De ellas, 1 no resolvían" in output
    assert "Gasto total: 0.0420 USD" in output
    assert "no pasa los tests de aceptación: Traceback" in output

    (folder,) = home.measurements.iterdir()
    assert folder.name.startswith("anthropic-claude-opus-5-5-")
    assert (folder / "informe.md").read_text("utf-8") in output
    lines = (folder / "resultados.jsonl").read_text("utf-8").splitlines()
    assert [json.loads(line)["status"] for line in lines] == [
        *("resuelto", "resuelto", "interrumpido", "sin-cambios"),
    ]
    assert [json.loads(line)["calls"] for line in lines] == [2, 2, 1, 1]
    assert [json.loads(line)["new_tests"] for line in lines] == [
        *("sin-tests-nuevos", "sin-tests-nuevos", None, None),
    ]
    assert [json.loads(line)["cost_usd"] for line in lines[:2]] == ["0.012", "0.012"]
    assert len(list((folder / "cambios").iterdir())) == 2
    assert git(home.example_dataset, "status", "--porcelain") == ""

    # Ya está completa: no llama al modelo.
    code, output = run_measure(ScriptedProvider([]), *options)
    assert (code, "faltan 0" in output) == (0, True)


def test_nothing_is_spent_without_a_limit(
    run_measure: Measure, home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def docker(*_: object) -> None:
        raise FraguaError("llegó a Docker")

    monkeypatch.setattr(cli, "check_docker", docker)
    provider = ScriptedProvider([])
    assert "--max-usd" in run_measure(provider)[1]
    # Sin `--dataset`, la tienda de GitHub: el dataset se arma sin bajar nada.
    assert (home.github_example_dataset / "golden_set" / "ryardin__fragua-tienda").is_dir()
    assert not home.example_dataset.exists()
    routing = home.config / "routing_rules.yaml"
    for old, new in (
        ("input_usd_per_mtok: 4\n", "input_usd_per_mtok: 0\n"),
        ("output_usd_per_mtok: 20\n", "output_usd_per_mtok: 0\n"),
    ):
        replace_in(routing, old, new)
    commit_all(home.config)
    assert "llegó a Docker" in run_measure(provider)[1]
    CliRunner().invoke(cli.app, ["mode", "kill", "--reason", "prueba"])
    assert "prueba" in run_measure(provider, "--max-usd", "1")[1]


def test_dataset_must_have_issues_and_be_committed(run_measure: Measure, tmp_path: Path) -> None:
    data = tmp_path / "datos"
    create_example_dataset(data)
    options = ("--dataset", str(data), "--max-usd", "1")
    (data / "nuevo").write_text("x", "utf-8")
    assert "sin commitear" in run_measure(ScriptedProvider([]), *options)[1]
    empty = tmp_path / "vacío"
    empty.mkdir()
    assert "no tiene issues" in run_measure(ScriptedProvider([]), "--dataset", str(empty))[1]
