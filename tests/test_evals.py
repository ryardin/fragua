import dataclasses
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from fragua.cli.main import app
from fragua.config.loader import DirectoryTree, load_tree
from fragua.config.yamlio import ConfigError
from fragua.errors import FraguaError
from fragua.evals.agents import (
    Answer,
    Ask,
    BriefDraft,
    Claim,
    EvalAgents,
    Finding,
    IssueTask,
    ReferenceAgent,
    Review,
    load_agents,
)
from fragua.evals.bugs import run_bug_case
from fragua.evals.datasets import Dataset, DatasetError, load_dataset
from fragua.evals.gate import compare, require_gate, save_gate
from fragua.evals.golden import HostCommandRunner, run_golden_case
from fragua.evals.intake import run_intake_case
from fragua.evals.report import EvalReport, Kpi, KpiStats, aggregate, compute_kpis, run_evals
from fragua.gitio import git
from tests.conftest import TEMPLATE, commit_all, init_repo
from tests.fakes import FakeClock
from tests.helpers import SHA, replace_in

MARGINS = load_tree(DirectoryTree(TEMPLATE)).policies.evals.margins
VERIFY = "import calc; assert calc.add(0, 0) == 0"
ACCEPTANCE = "import calc\n\nassert calc.add(2, 3) == 5\n"


def write_yaml(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


@pytest.fixture
def dataset_dir(tmp_path: Path) -> Path:
    """Dataset mínimo con un repo real: `add` resta, y el arreglo la hace sumar."""
    root = tmp_path / "fragua-evals"
    init_repo(root)
    source = tmp_path / "calc"
    init_repo(source)
    (source / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    base = commit_all(source, "base")
    (source / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    commit_all(source, "arreglo")

    golden = root / "golden_set" / "org__calc" / "7"
    write_yaml(
        golden / "case.yaml",
        {
            "schema_version": 1,
            "repo": "org/calc",
            "issue": 7,
            "title": "add no suma",
            "body": "add(2, 3) devuelve -1",
            "source": "../calc",
            "base_commit": base,
            "verify": [sys.executable, "-c", VERIFY],
            "acceptance": [sys.executable, "acceptance_calc.py"],
        },
    )
    diff = git(source, "diff", "HEAD~1", "HEAD")
    (golden / "reference.diff").write_text(diff, encoding="utf-8", newline="")
    (golden / "acceptance").mkdir()
    (golden / "acceptance" / "acceptance_calc.py").write_text(ACCEPTANCE, encoding="utf-8")

    write_yaml(
        root / "intake_set" / "cotizador" / "case.yaml",
        {
            "schema_version": 1,
            "request": "Necesitamos cotizar desde el celular",
            "script": [
                {"matches": ["quién cotiza", "usuarios"], "answer": "Los vendedores"},
                {"matches": ["sin conexión"], "answer": "Sí, en el depósito no hay señal"},
            ],
            "reference_scope": [
                {"id": "M1", "text": "Cotizar desde el celular", "matches": ["celular"]},
                {"id": "M2", "text": "Funcionar sin conexión", "matches": ["sin conexión"]},
            ],
        },
    )
    bugs = root / "seeded_bugs" / "python"
    write_yaml(
        bugs / "sql" / "case.yaml",
        {"schema_version": 1, "kind": "seeded", "bug_type": "sql-injection", "file": "db.py"},
    )
    write_yaml(bugs / "limpio" / "case.yaml", {"schema_version": 1, "kind": "clean"})
    for name in ("sql", "limpio"):
        (bugs / name / "change.diff").write_text("diff\n", encoding="utf-8")
    commit_all(root)
    return root


@pytest.fixture
def dataset(dataset_dir: Path) -> Dataset:
    return load_dataset(dataset_dir)


@dataclass
class FixedSolver:
    diff: str
    seen: IssueTask | None = None
    had_history: bool = True

    def solve(self, task: IssueTask) -> str:
        self.seen = task
        self.had_history = "arreglo" in _log(task.workspace)
        return self.diff


def _log(workspace: Path) -> str:
    try:
        return git(workspace, "log", "--all", "--format=%s")
    except FraguaError:
        return ""


@pytest.mark.scenario("EVAL-001-S1")
def test_golden_case_reports_verify_and_acceptance(dataset: Dataset) -> None:
    case = dataset.golden[0]
    runner = HostCommandRunner(timeout_seconds=60)

    solver = FixedSolver(case.reference_diff)
    good = run_golden_case(case, solver, runner)
    assert (good.applied, good.verify_passed, good.acceptance_passed) == (True, True, True)
    assert good.resolved
    assert solver.seen is not None
    assert solver.seen.title == "add no suma"
    assert not solver.seen.workspace.exists()
    assert not solver.had_history

    wrong = run_golden_case(
        case, FixedSolver(case.reference_diff.replace("a + b", "a * b")), runner
    )
    assert (wrong.verify_passed, wrong.acceptance_passed, wrong.resolved) == (True, False, False)
    assert "AssertionError" in wrong.detail

    broken = run_golden_case(case, FixedSolver(case.reference_diff.replace("a + b", "a +")), runner)
    assert (broken.applied, broken.verify_passed, broken.resolved) == (True, False, False)

    for useless in ("", "no es un diff"):
        result = run_golden_case(case, FixedSolver(useless), runner)
        assert (result.applied, result.resolved) == (False, False)


def test_host_runner_hides_the_operator_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "valor")
    check = "import os, sys; sys.exit('GITHUB_TOKEN' in os.environ)"
    runner = HostCommandRunner(timeout_seconds=0.5)
    assert HostCommandRunner().run([sys.executable, "-c", check], tmp_path).passed
    assert not runner.run(["comando-que-no-existe"], tmp_path).passed
    slow = runner.run([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)
    assert "timeout" in slow.output


@dataclass
class ScriptedInterviewer:
    rounds: Sequence[Sequence[str]]
    brief: BriefDraft
    answers: list[Answer]

    def interview(self, case_id: str, request: str, ask: Ask) -> BriefDraft:
        for questions in self.rounds:
            self.answers.extend(ask(questions))
        return self.brief


@pytest.mark.scenario("EVAL-002-S1")
def test_question_outside_the_script(dataset: Dataset) -> None:
    agent = ScriptedInterviewer(
        [["¿QUIEN COTIZA hoy?", "¿Cuál es el presupuesto?"]], BriefDraft((), ()), []
    )
    result = run_intake_case(dataset.intake[0], agent)
    assert [answer.text for answer in agent.answers] == ["Los vendedores", "no sé"]
    assert result.unknown_questions == ("¿Cuál es el presupuesto?",)


@pytest.mark.scenario("EVAL-002-S2")
def test_brief_is_measured(dataset: Dataset) -> None:
    brief = BriefDraft(
        scope=("Cotizar en el celular", "Panel de métricas"),
        claims=(
            Claim("Cotizan los vendedores", "Q-1"),
            Claim("Hay 500 USD", "Q-2"),  # la respuesta fue "no sé"
            Claim("Es urgente", None),
            Claim("Se usa Android", "A-1"),
            Claim("Se pidió celular", "request"),
        ),
        assumptions=("A-1",),
    )
    agent = ScriptedInterviewer([["¿Quién cotiza?"], ["¿Presupuesto?"]], brief, [])
    result = run_intake_case(dataset.intake[0], agent)
    assert result.rounds == 2
    assert result.scope_equivalence == pytest.approx(0.5)
    assert result.unsupported_claims == ("Hay 500 USD", "Es urgente")


@dataclass
class FixedReviewer:
    answer: Review

    def review(self, case_id: str, diff: str) -> Review:
        return self.answer


@pytest.mark.scenario("EVAL-003-S1")
def test_detection_needs_block_file_and_type(dataset: Dataset) -> None:
    clean, seeded = dataset.bugs
    exact = (Finding("db.py", "sql-injection"),)
    assert run_bug_case(seeded, FixedReviewer(Review("block", exact))).detected
    for review in (
        Review("approve", exact),
        Review("block"),
        Review("block", (Finding("otro.py", "sql-injection"),)),
    ):
        assert not run_bug_case(seeded, FixedReviewer(review)).detected
    results = [run_bug_case(c, FixedReviewer(Review("block", exact))) for c in (clean, seeded)]
    kpis = compute_kpis([], [], results)
    assert kpis == {Kpi.REVIEWER_DETECTION: 1, Kpi.REVIEWER_FALSE_POSITIVE: 1}


def test_median_and_spread() -> None:
    stats = aggregate([{Kpi.INTAKE_ROUNDS: value} for value in (1.0, 5.0, 3.0)])
    assert stats[Kpi.INTAKE_ROUNDS].median == 3
    assert (stats[Kpi.INTAKE_ROUNDS].minimum, stats[Kpi.INTAKE_ROUNDS].maximum) == (1, 5)
    assert list(stats) == [Kpi.INTAKE_ROUNDS]


@pytest.mark.scenario("EVAL-004-S1")
def test_run_command_writes_both_reports(
    config_repo: Path, dataset_dir: Path, tmp_path: Path
) -> None:
    reports = tmp_path / "reports"
    args = [
        *("evals", "run", "--config-repo", str(config_repo), "--config-ref", "v1.4.0"),
        *("--dataset", str(dataset_dir), "--repeat", "3", "--reports", str(reports)),
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    sha = git(config_repo, "rev-parse", "v1.4.0^{commit}").strip()
    report = EvalReport.model_validate_json((reports / f"{sha}.json").read_bytes())
    assert (report.config_sha, report.repeat, len(report.runs)) == (sha, 3, 3)
    assert set(report.kpis) == set(Kpi)
    assert report.kpis[Kpi.GOLDEN_RESOLUTION].median == 1
    assert "| golden_resolution_rate | 1.000 |" in (reports / f"{sha}.md").read_text("utf-8")
    assert report.dataset_gaps  # un solo issue: no alcanza para habilitar el gate

    (dataset_dir / "nuevo.txt").write_text("x", encoding="utf-8")
    assert "commitear" in str(CliRunner().invoke(app, args).exception)


def make_report(sha: str = SHA, **changes: object) -> EvalReport:
    perfect = {kpi: KpiStats(median=1, minimum=1, maximum=1, stdev=0) for kpi in Kpi}
    report = EvalReport(
        at=FakeClock()(),
        config_ref="v1.4.0",
        config_sha=sha,
        dataset_version="d1",
        agents="propios",
        repeat=3,
        dataset_gaps=(),
        kpis=perfect,
        runs=(),
    )
    return report.model_copy(update=changes)


def with_median(kpi: Kpi, median: float) -> EvalReport:
    kpis = {**make_report().kpis, kpi: KpiStats(median=median, minimum=0, maximum=9, stdev=0)}
    return make_report(kpis=kpis)


@pytest.mark.parametrize(
    ("kpi", "median", "passes"),
    [
        (Kpi.GOLDEN_RESOLUTION, 0.95, True),
        (Kpi.GOLDEN_RESOLUTION, 0.94, False),
        (Kpi.INTAKE_ROUNDS, 0.0, True),
        (Kpi.INTAKE_ROUNDS, 1.5, True),
        (Kpi.INTAKE_ROUNDS, 1.6, False),
        (Kpi.INTAKE_UNSUPPORTED, 1.01, False),
    ],
)
def test_margins_follow_the_direction_of_each_kpi(kpi: Kpi, median: float, passes: bool) -> None:
    problems = compare(make_report(), with_median(kpi, median), MARGINS)
    assert [problem.subject for problem in problems] == ([] if passes else [kpi])


def test_incomplete_or_incomparable_reports_do_not_pass() -> None:
    base = make_report()
    missing = {k: v for k, v in base.kpis.items() if k is not Kpi.REVIEWER_DETECTION}
    variants: tuple[dict[str, object], ...] = (
        {"kpis": missing},
        {"dataset_gaps": ("faltan issues",)},
        {"dataset_version": "d2"},
        {"agents": "reference"},
    )
    for changes in variants:
        assert len(compare(base, base.model_copy(update=changes), MARGINS)) == 1
    assert compare(None, base, MARGINS) == ()
    assert compare(None, make_report(dataset_gaps=("x",)), MARGINS)


def write_report(folder: Path, report: EvalReport) -> None:
    folder.mkdir(exist_ok=True)
    path = folder / f"{report.config_sha}.json"
    path.write_text(report.model_dump_json(), encoding="utf-8")


@pytest.mark.scenario("EVAL-005-S1")
@pytest.mark.scenario("EVAL-006-S1")
def test_gate_command_blocks_regressions_and_untested_tags(
    config_repo: Path, tmp_path: Path
) -> None:
    baseline = git(config_repo, "rev-parse", "v1.4.0^{commit}").strip()
    policies = config_repo / "global_policies.yaml"
    text = policies.read_text("utf-8")
    # El candidato intenta aflojar su propio margen: no tiene que servirle.
    policies.write_text(
        text.replace("golden_resolution_rate: 0.05", "golden_resolution_rate: 1"), "utf-8"
    )
    candidate = commit_all(config_repo)
    reports = tmp_path / "reports"
    runner = CliRunner()
    gate = ["evals", "gate", "--config-repo", str(config_repo), "--reports", str(reports)]
    check = ["evals", "check-gate", candidate, "--reports", str(reports)]

    write_report(reports, make_report(baseline))
    write_report(reports, make_report(candidate))
    assert "no se publica" in str(runner.invoke(app, check).exception)
    assert "baseline" in str(runner.invoke(app, [*gate, "--candidate", candidate]).exception)

    full_gate = [*gate, "--candidate", candidate, "--baseline", "v1.4.0"]
    assert runner.invoke(app, full_gate).exit_code == 0
    assert runner.invoke(app, check).exit_code == 0

    worse = with_median(Kpi.GOLDEN_RESOLUTION, 0.5).model_copy(update={"config_sha": candidate})
    write_report(reports, worse)
    result = runner.invoke(app, full_gate)
    assert result.exit_code == 1
    assert "golden_resolution_rate" in result.output
    assert runner.invoke(app, check).exit_code != 0


def test_gate_record_is_bound_to_its_sha(tmp_path: Path) -> None:
    path = save_gate(tmp_path, SHA, None, FakeClock())
    assert require_gate(tmp_path, SHA).candidate_sha == SHA
    other = "b" * 40
    path.rename(tmp_path / f"{other}.gate.json")
    with pytest.raises(FraguaError, match="no corresponde"):
        require_gate(tmp_path, other)


def test_dataset_errors_are_explicit(dataset_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(DatasetError, match="no existe"):
        load_dataset(tmp_path / "nada")
    case = dataset_dir / "seeded_bugs" / "python" / "limpio" / "case.yaml"
    write_yaml(case, {"schema_version": 1, "kind": "clean", "file": "x.py"})
    with pytest.raises(ConfigError, match="bug_type"):
        load_dataset(dataset_dir)
    case.unlink()
    with pytest.raises(DatasetError, match=r"case\.yaml"):
        load_dataset(dataset_dir)


def test_gaps_follow_the_golden_set_size(dataset: Dataset) -> None:
    assert len(dataset.gaps()) == 1
    assert replace(dataset, golden=dataset.golden * 20).gaps() == ()
    assert len(replace(dataset, golden=dataset.golden * 31).gaps()) == 1
    assert len(Dataset((), (), ()).gaps()) == 4


def custom_agents(dataset: Dataset) -> EvalAgents:
    agent = ReferenceAgent(dataset)
    return EvalAgents(agent, agent, agent)


def test_agents_can_be_plugged_in(dataset: Dataset) -> None:
    assert load_agents("tests.test_evals:custom_agents", dataset)
    for name in ("otro", "no_existe:x", "tests.test_evals:SHA", "builtins:repr"):
        with pytest.raises(FraguaError):
            load_agents(name, dataset)


def test_repeat_must_be_positive(dataset: Dataset) -> None:
    with pytest.raises(FraguaError, match="repeat"):
        run_evals(
            dataset,
            custom_agents(dataset),
            HostCommandRunner(),
            agents_name="x",
            dataset_version="d",
            config_ref="r",
            config_sha=SHA,
            repeat=0,
            clock=FakeClock(),
        )


@pytest.mark.parametrize(
    ("source", "remote"),
    [
        ("https://github.com/org/calc", True),
        ("https://github.com/org/calc.js", True),
        ("https://github.com/org/calc/../otro", False),
        ("https://gitlab.com/org/calc", False),
        ("http://github.com/org/calc", False),
        ("../calc", False),
    ],
)
def test_golden_source_is_a_github_repo_or_a_folder(
    dataset_dir: Path, source: str, remote: bool
) -> None:
    case = dataset_dir / "golden_set" / "org__calc" / "7" / "case.yaml"
    replace_in(case, "source: ../calc", f"source: {source}")
    (found,) = load_dataset(dataset_dir).golden
    if remote:
        assert found.source == source
    else:
        assert found.source == (dataset_dir / source).resolve()


def test_golden_case_clones_from_an_address(dataset: Dataset) -> None:
    # Como un repo de GitHub: el origen es una dirección, no una carpeta.
    case = dataset.golden[0]
    assert isinstance(case.source, Path)
    remote = dataclasses.replace(case, source=case.source.as_uri())
    solver = FixedSolver(case.reference_diff)
    result = run_golden_case(remote, solver, HostCommandRunner(timeout_seconds=60))
    assert result.resolved
