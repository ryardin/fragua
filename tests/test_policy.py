"""Nivel de riesgo: una función fija sobre la evidencia del PR."""

from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fragua.app.checks import CiResult
from fragua.coder.agent import Status
from fragua.config.models import Mode
from fragua.controls import (
    CODEGEN,
    COVERAGE,
    DEPENDENCIES,
    NEW_DEPENDENCIES,
    TEST_DIFF,
    Finding,
    Verdict,
)
from fragua.gitio import git
from fragua.policy import (
    RISK_LEVEL,
    Classification,
    Evidence,
    Level,
    Sensitive,
    as_finding,
    classify,
    sensitive,
)
from fragua.review import Kind, Remark, Severity
from fragua.state.store import Key, WorkState
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.test_run import REPO, FakeWriter, Setup, config_with, marking
from tests.test_work import coding, solution


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(
        WorkState(tmp_path / "work.db"), FakeWriter(), MemoryTraceSink(), FakeClock(), [], []
    )


PASSED = Finding(COVERAGE, Verdict.PASSED, "Cubre todo")
CLEAN = Evidence(("app.py",), (PASSED,), CiResult.PASSED, (), ready=True)


def remark(kind: Kind, path: str = "app.py", text: str = "Puede fallar") -> Remark:
    return Remark(path, 3, Severity.MEDIUM, "lógica", kind, text)


def rules(result: Classification) -> list[str]:
    return [reason.rule for reason in result.gates]


def test_with_everything_in_order_the_reviewer_is_enough() -> None:
    result = classify(CLEAN)
    assert (result.level, result.blocked, result.gates, result.signals) == (
        Level.REVIEWED,
        False,
        (),
        (),
    )
    assert as_finding(result) == Finding(RISK_LEVEL, Verdict.PASSED, "Nivel 1", ())


@pytest.mark.scenario("RDY-001-S1")
def test_a_repo_that_is_not_ready_always_needs_a_person() -> None:
    result = classify(replace(CLEAN, ready=False))
    assert (result.level, rules(result)) == (Level.HUMAN, ["not-ready"])
    finding = as_finding(result)
    assert finding.verdict is Verdict.RISK
    assert finding.title == "Nivel 2: necesita la aprobación de una persona"
    assert finding.details == (
        "Regla: El repo todavía no cumple los requisitos para operar con menos supervisión.",
    )


@pytest.mark.scenario("POL-002-S1")
def test_the_same_evidence_gives_the_same_level() -> None:
    evidence = replace(CLEAN, review=(remark(Kind.RISK),), files=("a.py", ".github/x.yml"))
    assert classify(evidence) == classify(evidence) == classify(replace(evidence))


@pytest.mark.scenario("POL-003-S1")
@pytest.mark.parametrize(
    ("change", "rule", "text"),
    [
        (
            {"controls": (PASSED, Finding(DEPENDENCIES, Verdict.FAILED, "x"))},
            "control-failed",
            "Falló `fragua/dependencies`.",
        ),
        ({"ci": CiResult.FAILED}, "ci-failed", "Falló la CI del repo."),
        ({"ci": CiResult.TIMEOUT}, "ci-unfinished", "La CI del repo no terminó."),
        (
            {"review": (remark(Kind.BLOCK), remark(Kind.BLOCK))},
            "review-blocked",
            "El Reviewer bloquea el PR (2 sin corregir).",
        ),
    ],
)
def test_a_failed_obligation_blocks_whatever_the_signals_say(
    change: dict[str, object], rule: str, text: str
) -> None:
    result = classify(replace(CLEAN, **change))  # type: ignore[arg-type]
    assert (result.level, result.blocked) == (Level.HUMAN, True)
    assert result.gates[0].rule == rule
    assert result.gates[0].text == text
    finding = as_finding(result)
    assert (finding.verdict, finding.title) == (Verdict.FAILED, "Nivel 2: bloqueado")


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({"files": (".github/workflows/ci.yml",)}, "contract"),
        ({"files": ("sub/.gitlab-ci.yml",)}, "contract"),
        ({"files": (".fragua/codegen.yaml",)}, "contract"),
        ({"files": ("CODEOWNERS",)}, "contract"),
        ({"files": ("Dockerfile.dev",)}, "infrastructure"),
        ({"files": ("compose.yaml",)}, "infrastructure"),
        ({"files": ("main.tf",)}, "infrastructure"),
        ({"files": ("deploy/app.yaml",)}, "infrastructure"),
        ({"controls": (PASSED, Finding(TEST_DIFF, Verdict.RISK, "x"))}, "assertions"),
        ({"controls": (PASSED, Finding(NEW_DEPENDENCIES, Verdict.RISK, "x"))}, "new-dependencies"),
        ({"controls": (PASSED, Finding(DEPENDENCIES, Verdict.RISK, "x"))}, "dependencies"),
        ({"controls": (PASSED, Finding(CODEGEN, Verdict.PASSED, "x"))}, "codegen"),
        ({"controls": ()}, "coverage-unmeasured"),
        ({"controls": (Finding(COVERAGE, Verdict.NOT_APPLICABLE, "x"),)}, "coverage-unmeasured"),
        ({"ci": CiResult.NONE}, "no-ci"),
        ({"review": None}, "not-reviewed"),
        ({"sensitive": Sensitive(error="no se pudo leer")}, "sensitive-unreadable"),
    ],
)
def test_rules_that_need_a_person(change: dict[str, object], rule: str) -> None:
    result = classify(replace(CLEAN, **change))  # type: ignore[arg-type]
    assert (result.level, result.blocked, rules(result)) == (Level.HUMAN, False, [rule])


def test_coverage_under_the_minimum_blocks_and_says_why() -> None:
    result = classify(replace(CLEAN, controls=(Finding(COVERAGE, Verdict.FAILED, "x"),)))
    assert (result.blocked, rules(result)) == (True, ["control-failed", "coverage"])


def test_files_that_only_look_like_infrastructure_do_not_count() -> None:
    files = ("docs/deploy.md", "src/infra_utils.py", "github.py", "tests/Dockerfile_test.py")
    assert classify(replace(CLEAN, files=files)).level is Level.REVIEWED
    unused = (PASSED, Finding(CODEGEN, Verdict.NOT_APPLICABLE, "x"))
    assert classify(replace(CLEAN, controls=unused)).level is Level.REVIEWED


def test_many_files_are_listed_up_to_a_limit() -> None:
    files = tuple(f".github/w{n}.yml" for n in range(12))
    (reason,) = classify(replace(CLEAN, files=files)).gates
    assert reason.text.endswith("`.github/w9.yml` y 2 más.")


@pytest.mark.scenario("POL-004-S1")
def test_a_reviewer_risk_raises_the_level_and_says_why() -> None:
    result = classify(replace(CLEAN, review=(remark(Kind.RISK, "pagos.py", "Cobra dos veces"),)))
    assert (result.level, result.blocked, result.gates) == (Level.HUMAN, False, ())
    assert [reason.text for reason in result.signals] == [
        "El Reviewer marcó un riesgo en `pagos.py`: Cobra dos veces"
    ]
    assert as_finding(result).details == (
        "Señal: El Reviewer marcó un riesgo en `pagos.py`: Cobra dos veces",
    )


@pytest.mark.scenario("POL-004-S2")
def test_a_lower_declared_level_is_ignored() -> None:
    raised = replace(CLEAN, ready=False, declared=Level.REVIEWED)
    assert classify(raised).level is Level.HUMAN
    assert classify(replace(CLEAN, declared=Level.HUMAN)).level is Level.HUMAN


@pytest.mark.scenario("POL-001-S1")
def test_an_agent_cannot_declare_a_protected_change_as_level_zero() -> None:
    evidence = replace(
        CLEAN,
        files=("pagos/cobro.py",),
        sensitive=Sensitive(("pagos/**",)),
        declared=Level.AUTOMATIC,
    )
    result = classify(evidence)
    assert rules(result) == ["sensitive"]
    assert result.gates[0].text == "Toca zonas declaradas como sensibles: `pagos/cobro.py`."
    finding = as_finding(result)
    assert (finding.name, finding.title) == (
        RISK_LEVEL,
        "Nivel 2: necesita la aprobación de una persona",
    )


def test_sensitive_paths_are_patterns() -> None:
    declared = sensitive("schema_version: 1\npaths: ['pagos/**', 'src/auth/*.py']\n")
    assert declared == Sensitive(("pagos/**", "src/auth/*.py"))

    def level(path: str) -> Level:
        return classify(replace(CLEAN, files=(path,), sensitive=declared)).level

    assert level("pagos/a/b.py") is Level.HUMAN
    assert level("src/auth/login.py") is Level.HUMAN
    assert level("src/auth/sub/login.py") is Level.REVIEWED
    assert level("otros/pagos/a.py") is Level.REVIEWED
    assert sensitive(None) == Sensitive()


@pytest.mark.parametrize(
    "text", ["paths: [a]\n", "schema_version: 1\npaths: []\n", "schema_version: 1\npaths: [\n", ""]
)
def test_an_unreadable_sensitive_file_raises_the_level(text: str) -> None:
    declared = sensitive(text)
    assert declared.paths == ()
    assert declared.error
    assert declared.error.startswith(".fragua/sensitive.yaml no se pudo leer:")


# --- Agregar evidencia de riesgo nunca baja el nivel

_FILES = st.sampled_from(["app.py", ".github/ci.yml", "Dockerfile", "pagos/x.py", "docs/a.md"])
_CONTROL = st.builds(
    Finding,
    st.sampled_from([TEST_DIFF, DEPENDENCIES, NEW_DEPENDENCIES, CODEGEN, COVERAGE]),
    st.sampled_from(list(Verdict)),
    st.just("x"),
)
_REMARK = st.builds(remark, st.sampled_from(list(Kind)), _FILES)
_EVIDENCE = st.builds(
    Evidence,
    st.tuples(_FILES) | st.just(()),
    st.lists(_CONTROL, max_size=3).map(tuple),
    st.sampled_from(list(CiResult)),
    st.none() | st.lists(_REMARK, max_size=2).map(tuple),
    st.sampled_from([Sensitive(), Sensitive(("pagos/**",)), Sensitive(error="x")]),
    st.booleans(),
    st.none() | st.sampled_from(list(Level)),
)
_WORSE = st.one_of(
    _FILES.map(lambda path: ("files", path)),
    _CONTROL.filter(lambda item: item.verdict is not Verdict.PASSED).map(
        lambda item: ("control", item)
    ),
    _REMARK.map(lambda item: ("remark", item)),
    st.sampled_from([CiResult.FAILED, CiResult.TIMEOUT]).map(lambda ci: ("ci", ci)),
    st.just(("not-ready", None)),
    st.sampled_from(list(Level)).map(lambda level: ("declared", level)),
)


_RANK = {Verdict.PASSED: 0, Verdict.NOT_APPLICABLE: 0, Verdict.RISK: 1, Verdict.FAILED: 2}


def worse(evidence: Evidence, change: tuple[str, object]) -> Evidence:
    kind, value = change
    match kind:
        case "files":
            return replace(evidence, files=(*evidence.files, str(value)))
        case "control":
            assert isinstance(value, Finding)
            # Un control solo empeora hacia `falló`: pasar de `falló` a `riesgo` sería mejorar.
            before = [item for item in evidence.controls if item.name == value.name]
            if any(_RANK[item.verdict] >= _RANK[value.verdict] for item in before):
                return evidence
            kept = tuple(item for item in evidence.controls if item.name != value.name)
            return replace(evidence, controls=(*kept, value))
        case "remark":
            assert isinstance(value, Remark)
            return replace(evidence, review=(*(evidence.review or ()), value))
        case "ci":
            assert isinstance(value, CiResult)
            return replace(evidence, ci=value)
        case "not-ready":
            return replace(evidence, ready=False)
        case _:
            assert isinstance(value, Level)
            return replace(evidence, declared=value)


@given(_EVIDENCE, st.lists(_WORSE, min_size=1, max_size=4))
def test_adding_risk_evidence_never_lowers_the_level(
    evidence: Evidence, changes: list[tuple[str, object]]
) -> None:
    before = classify(evidence)
    after = evidence
    for change in changes:
        after = worse(after, change)
    result = classify(after)
    assert result.level >= before.level
    assert result.blocked or not before.blocked


# --- En el PR


def test_sensitive_paths_come_from_the_base_not_from_the_proposal(
    setup: Setup, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / ".fragua").mkdir()
    (repo / ".fragua" / "sensitive.yaml").write_text(
        "schema_version: 1\npaths: ['pagos/**']\n", encoding="utf-8"
    )
    (repo / "pagos").mkdir()
    (repo / "pagos" / "cobro.py").write_text("x = 1\n", encoding="utf-8")
    base = commit_all(repo, "base")
    (repo / "pagos" / "cobro.py").write_text("x = 2\n", encoding="utf-8")
    # La propuesta intenta sacarse de la lista.
    (repo / ".fragua" / "sensitive.yaml").write_text(
        "schema_version: 1\npaths: ['otra/**']\n", encoding="utf-8"
    )
    commit_all(repo, "propuesta")
    tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("pagos/cobro.py",))
    assert setup.taker(config, worker=coding(found, setup.messages))(marking(7), config.repo(REPO))
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["risk"] == {
        "level": 2,
        "blocked": False,
        "gates": ["not-ready", "contract", "sensitive", "coverage-unmeasured", "not-reviewed"],
        "signals": [],
    }
    assert setup.writer.checks[-1] == ("c0ffee", RISK_LEVEL, "neutral")


def test_a_failed_control_does_not_get_worse_by_becoming_a_risk() -> None:
    failed = Evidence((), (Finding(TEST_DIFF, Verdict.FAILED, "x"),), CiResult.PASSED, None)
    risk = ("control", Finding(TEST_DIFF, Verdict.RISK, "x"))
    assert worse(failed, risk) == failed
    assert classify(worse(failed, risk)).blocked
