"""Controles de Fragua: tests relajados y dependencias sin fijar, y cómo se publican en el PR."""

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from fragua import controls, stacks
from fragua.app.pulls import PullClient
from fragua.coder.agent import Previous, Status
from fragua.config.models import Mode
from fragua.connect import BareRepoFiles
from fragua.controls import DEPENDENCIES, TEST_DIFF, Finding, Verdict
from fragua.gitio import git
from fragua.policy import RISK_LEVEL
from fragua.proposals import render
from fragua.stacks import node, python
from fragua.state.store import Key, WorkState
from fragua.work import (
    CI_PASSED,
    CONTROLS_FAILED,
    CONTROLS_NO_BUDGET,
    CONTROLS_NOT_FIXED,
    FIX_CONTROLS,
    OPENED,
    RERUN,
    REVIEW,
    NoBudget,
    Retry,
    Solution,
)
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.test_app import TOKEN, FakeApi
from tests.test_run import REPO, FakeWriter, Setup, config_with, marking
from tests.test_work import (
    GREEN,
    HUMAN,
    Fixes,
    body_of,
    coding,
    corrected,
    proposal_repo,
    red,
    solution,
)

BRANCH = "agent/7-sumar-el-descuento"


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    state = WorkState(tmp_path / "work.db")
    return Setup(state, FakeWriter(), MemoryTraceSink(), FakeClock(), [], [])


def trees(
    tmp_path: Path, before: dict[str, str], after: dict[str, str | None]
) -> tuple[Path, str, str]:
    """Una copia con dos árboles: `before` y el mismo con los cambios de `after` (None borra)."""
    repo = tmp_path / "controles"
    init_repo(repo)
    for path, text in before.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8", newline="\n")
    (repo / ".keep").write_text("", encoding="utf-8")
    commit_all(repo, "base")
    base = git(repo, "rev-parse", "HEAD^{tree}").strip()
    for path, text in after.items():
        if text is None:
            (repo / path).unlink()
            continue
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8", newline="\n")
    commit_all(repo, "propuesta")
    return repo, base, git(repo, "rev-parse", "HEAD^{tree}").strip()


# Qué es una comprobación, según cada lenguaje


@pytest.mark.parametrize(
    ("path", "line", "expected"),
    [
        ("tests/test_a.py", "    assert total == 10", True),
        ("tests/test_a.py", "        self.assertEqual(total, 10)", True),
        ("tests/test_a.py", "    with pytest.raises(ValueError):", True),
        ("tests/test_a.py", "    mock.assert_called_once_with(1)", True),
        ("tests/test_a.py", "    total = compute()", False),
        ("tests/test_a.py", "    # assert que no hace falta", False),
        ("test/a.test.js", "  expect(total).toBe(10);", True),
        ("test/a.test.js", "  assert.strictEqual(total, 10);", True),
        ("test/a.test.js", "  t.deepEqual(total, [1]);", True),
        ("test/a.test.js", "  total.should.equal(10);", True),
        ("test/a.test.js", "  const total = compute();", False),
        ("docs/notas.md", "assert total == 10", False),
    ],
)
def test_assertions_are_recognized_by_the_profiles(path: str, line: str, expected: bool) -> None:
    assert stacks.is_assertion(path, line) is expected


# Tests existentes que cambian


@pytest.mark.scenario("VER-004-S1")
def test_a_relaxed_assertion_in_an_existing_test_is_a_risk(tmp_path: Path) -> None:
    test = "def test_total():\n    total = compute()\n    assert total == 10\n"
    relaxed = "def test_total():\n    total = compute()\n    assert total\n"
    repo, base, tree = trees(tmp_path, {"tests/test_a.py": test}, {"tests/test_a.py": relaxed})
    found = controls.test_diff(repo, base, tree)
    assert found.verdict is Verdict.RISK
    assert found.title == (
        "Cambia o borra 1 comprobación de tests que ya existían "
        "(test-assertions-changed): revisá que no se hayan relajado"
    )
    assert found.details == ("`tests/test_a.py`: `assert total == 10`",)


@pytest.mark.scenario("VER-004-S2")
def test_only_new_tests_are_not_a_risk(tmp_path: Path) -> None:
    test = "def test_total():\n    assert compute() == 10\n"
    more = test + "\n\ndef test_otro():\n    assert compute(2) == 20\n"
    repo, base, tree = trees(
        tmp_path,
        {"tests/test_a.py": test},
        {"tests/test_a.py": more, "tests/test_b.py": "def test_b():\n    assert False\n"},
    )
    found = controls.test_diff(repo, base, tree)
    assert found == Finding(
        TEST_DIFF, Verdict.PASSED, "No cambia comprobaciones de tests existentes"
    )


def test_moving_or_reindenting_an_assertion_is_not_a_risk(tmp_path: Path) -> None:
    test = "def test_total():\n    assert compute() == 10\n"
    moved = "class TestTotal:\n    def test_total(self):\n        assert compute() == 10\n"
    repo, base, tree = trees(tmp_path, {"tests/test_a.py": test}, {"tests/test_a.py": moved})
    assert controls.test_diff(repo, base, tree).verdict is Verdict.PASSED


def test_deleting_an_existing_test_file_is_a_risk(tmp_path: Path) -> None:
    files = {"tests/test_a.py": "def test_a():\n    assert compute() == 10\n", "app.py": "x = 1\n"}
    repo, base, tree = trees(tmp_path, files, {"tests/test_a.py": None, "app.py": "assert x\n"})
    found = controls.test_diff(repo, base, tree)
    assert found.verdict is Verdict.RISK
    # Lo que no es un test no cuenta, aunque tenga un `assert`.
    assert found.details == ("`tests/test_a.py`: `assert compute() == 10`",)


def test_many_changed_assertions_are_summarized(tmp_path: Path) -> None:
    lines = "".join(f"    assert f({n}) == {n}\n" for n in range(25))
    repo, base, tree = trees(
        tmp_path, {"tests/test_a.py": f"def test_a():\n{lines}"}, {"tests/test_a.py": "x = 1\n"}
    )
    found = controls.test_diff(repo, base, tree)
    assert "25 comprobaciones" in found.title
    assert len(found.details) == 21
    assert found.details[-1] == "y 5 más"


# Dependencias


def test_python_dependencies_are_read_from_every_manifest(tmp_path: Path) -> None:
    pyproject = """\
[project]
dependencies = ["Requests[socks]>=2 ; python_version > '3'", "attrs==23.1.0"]
[project.optional-dependencies]
dev = ["pytest==8.0.0"]
[dependency-groups]
lint = ["ruff~=0.5", {include-group = "dev"}]
[tool.poetry.dependencies]
python = "^3.13"
Flask = "2.3.3"
local = {path = "../local"}
repo = {git = "https://github.com/org/repo", rev = "0123456789abcdef0123456789abcdef01234567"}
[tool.poetry.group.test.dependencies]
hypothesis = {version = "^6"}
"""
    requirements = (
        "# comentario\n-r base.txt\n--index-url https://x\n"
        "numpy==1.26.4 \\\n    --hash=sha256:abc\nsix  # sin versión\n"
    )
    setup_cfg = "[options]\ninstall_requires =\n    click>=8\n"
    repo, _, tree = trees(
        tmp_path,
        {},
        {"pyproject.toml": pyproject, "requirements.txt": requirements, "setup.cfg": setup_cfg},
    )
    files = BareRepoFiles(repo, tree)
    assert python.PROFILE.dependencies is not None
    assert python.PROFILE.dependencies(files, files.paths()) == {
        "requests": ">=2",
        "attrs": "==23.1.0",
        "pytest": "==8.0.0",
        "ruff": "~=0.5",
        "flask": "2.3.3",
        "local": "@ file:../local",
        "repo": "@ git+https://github.com/org/repo@0123456789abcdef0123456789abcdef01234567",
        "hypothesis": "^6",
        "numpy": "==1.26.4",
        "six": "",
        "click": ">=8",
    }


@pytest.mark.parametrize(
    ("version", "pinned"),
    [
        ("==2.31.0", True),
        ("===2.31.0", True),
        ("2.31.0", True),
        ("==2.31.0 | ==2.31.0rc1", True),
        ("@ git+https://github.com/o/r@0123456789abcdef0123456789abcdef01234567", True),
        ("@ https://x/p.whl#sha256=" + "a" * 64, True),
        ("@ file:../local", True),
        (">=2", False),
        ("~=2.31", False),
        ("==2.*", False),
        ("^6", False),
        ("", False),
        ("@ git+https://github.com/o/r@main", False),
        ("==2.31.0 | >=2", False),
    ],
)
def test_python_versions_must_be_exact(version: str, pinned: bool) -> None:
    assert python.PROFILE.pinned(version) is pinned


def test_node_dependencies_are_read_from_every_package_json(tmp_path: Path) -> None:
    root = '{"dependencies": {"left-pad": "1.3.0"}, "devDependencies": {"jest": "^29.0.0"}}'
    inner = '{"optionalDependencies": {"left-pad": "1.3.1"}, "peerDependencies": {"react": "*"}}'
    repo, _, tree = trees(
        tmp_path,
        {},
        {
            "package.json": root,
            "packages/a/package.json": inner,
            "node_modules/x/package.json": '{"dependencies": {"ignorado": "1.0.0"}}',
        },
    )
    files = BareRepoFiles(repo, tree)
    assert node.PROFILE.dependencies is not None
    assert node.PROFILE.dependencies(files, files.paths()) == {
        "left-pad": "1.3.0 | 1.3.1",
        "jest": "^29.0.0",
    }


@pytest.mark.parametrize(
    ("version", "pinned"),
    [
        ("1.2.3", True),
        ("v1.2.3", True),
        ("1.2.3-beta.1", True),
        ("npm:other@1.2.3", True),
        ("file:../local", True),
        ("workspace:*", True),
        ("github:o/r#0123456789abcdef0123456789abcdef01234567", True),
        ("^1.2.3", False),
        ("~1.2", False),
        ("1.x", False),
        ("latest", False),
        ("*", False),
        (">=1.0.0", False),
        ("npm:other@^1.2.3", False),
        ("github:o/r#main", False),
    ],
)
def test_node_versions_must_be_exact(version: str, pinned: bool) -> None:
    assert node.PROFILE.pinned(version) is pinned


@pytest.mark.scenario("SUP-001-S1")
def test_a_new_dependency_with_a_range_fails(tmp_path: Path) -> None:
    repo, base, tree = trees(
        tmp_path,
        {"requirements.txt": "requests==2.31.0\n"},
        {"requirements.txt": "requests==2.31.0\nhttpx>=0.27\n"},
    )
    found = controls.dependencies(repo, base, tree)
    assert found.verdict is Verdict.FAILED
    assert found.title == "Las dependencias no quedan fijadas: 1 problema"
    assert found.details == ("`httpx` pide `>=0.27`: tiene que ser una versión exacta",)


def test_every_problem_is_counted(tmp_path: Path) -> None:
    repo, base, tree = trees(
        tmp_path, {"requirements.txt": "\n"}, {"requirements.txt": "httpx>=0.27\nrich\n"}
    )
    found = controls.dependencies(repo, base, tree)
    assert found.title == "Las dependencias no quedan fijadas: 2 problemas"
    assert found.details == (
        "`httpx` pide `>=0.27`: tiene que ser una versión exacta",
        "`rich` pide `sin versión`: tiene que ser una versión exacta",
    )


def test_exact_new_dependencies_pass(tmp_path: Path) -> None:
    repo, base, tree = trees(
        tmp_path,
        {"requirements.txt": "requests==2.31.0\n"},
        {"requirements.txt": "requests==2.32.0\nhttpx==0.27.0\n"},
    )
    found = controls.dependencies(repo, base, tree)
    assert found == Finding(
        DEPENDENCIES, Verdict.PASSED, "Dependencias fijadas: `httpx`, `requests`"
    )


def test_without_dependency_changes_it_passes(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"requirements.txt": "requests>=2\n"}, {"app.py": "x = 1\n"})
    found = controls.dependencies(repo, base, tree)
    assert found == Finding(DEPENDENCIES, Verdict.PASSED, "No agrega ni cambia dependencias")


@pytest.mark.parametrize("lock_changes", [False, True])
def test_with_a_lockfile_it_has_to_change_too(tmp_path: Path, lock_changes: bool) -> None:
    package = '{"dependencies": {"left-pad": "1.3.0"}}'
    added = '{"dependencies": {"left-pad": "1.3.0", "is-odd": "3.0.1"}}'
    after: dict[str, str | None] = {"package.json": added}
    if lock_changes:
        after["package-lock.json"] = '{"lockfileVersion": 3, "packages": {"is-odd": {}}}'
    repo, base, tree = trees(
        tmp_path, {"package.json": package, "package-lock.json": '{"lockfileVersion": 3}'}, after
    )
    found = controls.dependencies(repo, base, tree)
    if lock_changes:
        assert found.verdict is Verdict.PASSED
    else:
        assert found.verdict is Verdict.FAILED
        assert found.details == ("cambian dependencias y no se actualizó `package-lock.json`",)


def test_a_broken_manifest_is_reported(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"package.json": "{}"}, {"package.json": "{ roto"})
    broken = controls.dependencies(repo, base, tree)
    assert broken.verdict is Verdict.FAILED
    assert "package.json no se puede leer" in broken.title
    # Si ya estaba roto antes, el control no aplica: no es culpa de la propuesta.
    fixed = controls.dependencies(repo, tree, base)
    assert fixed.verdict is Verdict.NOT_APPLICABLE


def test_review_runs_every_control(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"app.py": "x = 1\n"}, {"app.py": "x = 2\n"})
    assert [item.name for item in controls.review(repo, base, tree)] == [
        TEST_DIFF,
        DEPENDENCIES,
        controls.NEW_DEPENDENCIES,
        controls.COVERAGE,
        controls.CODEGEN,
    ]


def test_controls_are_described_for_people_and_the_coder() -> None:
    risky = Finding(TEST_DIFF, Verdict.RISK, "Cambia 1 comprobación", ("`a.py`: `assert x`",))
    passed = Finding(DEPENDENCIES, Verdict.PASSED, "No agrega ni cambia dependencias")
    assert controls.describe(risky) == (
        "- `fragua/test-diff`: riesgo. Cambia 1 comprobación.\n  - `a.py`: `assert x`"
    )
    assert controls.evidence([risky, passed]) == (
        f"{controls.describe(risky)}\n{controls.describe(passed)}"
    )
    assert controls.failed([risky, passed]) == ()
    assert controls.CONCLUSIONS[Verdict.FAILED] == "failure"


def test_the_report_lists_the_controls(tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    risky = Finding(TEST_DIFF, Verdict.RISK, "Cambia 1 comprobación", ("`a.py`: `assert x`",))
    report = render(replace(found.proposal, controls=(risky,)))
    assert f"## Controles\n\n{controls.describe(risky)}" in report
    assert "## Controles" not in render(found.proposal)


# En el PR


def test_a_check_is_published_on_the_commit() -> None:
    api = FakeApi()
    api.on("POST", "/repos/org/tienda/check-runs", httpx.Response(201, json={"id": 1}))
    PullClient(api.client(), lambda repo: TOKEN).check_run(
        REPO, "c0ffee", TEST_DIFF, "neutral", "t" * 300, "resumen"
    )
    body = body_of(api, "POST", "/repos/org/tienda/check-runs")
    assert body == {
        "name": TEST_DIFF,
        "head_sha": "c0ffee",
        "status": "completed",
        "conclusion": "neutral",
        "output": {"title": "t" * 255, "summary": "resumen"},
    }


def test_a_failed_check_publication_is_an_error() -> None:
    with pytest.raises(Exception, match="publicar el check"):
        PullClient(FakeApi().client(), lambda repo: TOKEN).check_run(
            REPO, "c0ffee", TEST_DIFF, "neutral", "t", "s"
        )


RISKY = Finding(TEST_DIFF, Verdict.RISK, "Cambia 1 comprobación de @ana", ("`a.py`: `assert x`",))
UNPINNED = Finding(
    DEPENDENCIES, Verdict.FAILED, "Las dependencias no quedan fijadas", ("`x` pide `>=1`",)
)
CLEAN = Finding(DEPENDENCIES, Verdict.PASSED, "No agrega ni cambia dependencias")


def with_controls(found: Solution, *findings: Finding) -> Solution:
    return replace(found, proposal=replace(found.proposal, controls=findings))


def run_with(
    setup: Setup,
    tmp_path: Path,
    findings: tuple[Finding, ...],
    *ci: object,
    fixes: Fixes | None = None,
    max_retries: int = 2,
) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = with_controls(solution(repo, base, tree, Status.SOLVED, ("app.py",)), *findings)
    worker = coding(found, setup.messages, *ci, fixes=fixes, max_retries=max_retries)  # pyright: ignore[reportArgumentType]
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))


def test_the_controls_are_published_on_each_commit_of_the_pr(setup: Setup, tmp_path: Path) -> None:
    run_with(setup, tmp_path, (RISKY, CLEAN), red(), GREEN)
    assert setup.writer.calls[4] == f"commit en {BRANCH}: {RERUN}"
    assert setup.writer.checks == [
        ("c0ffee", TEST_DIFF, "neutral"),
        ("c0ffee", DEPENDENCIES, "success"),
        ("c0ffee2", TEST_DIFF, "neutral"),
        ("c0ffee2", DEPENDENCIES, "success"),
        ("c0ffee2", RISK_LEVEL, "neutral"),
    ]
    # Un riesgo no frena: el PR queda para que lo revise una persona.
    assert setup.writer.calls[-1] == "in-progress->needs-human-approval"
    assert "## Controles" in setup.writer.bodies[0]
    kinds = [e.data["kind"] for e in setup.sink.events if e.event == "effect_executed"]
    assert kinds.count("check") == 5


def test_a_failed_control_is_corrected_by_the_coder(setup: Setup, tmp_path: Path) -> None:
    fixes = Fixes()
    repo, base, tree = proposal_repo(tmp_path)
    fixed = corrected(tmp_path)
    fixes.results.append(with_controls(fixed, RISKY, CLEAN))
    config = config_with(tmp_path, Mode.NORMAL)
    found = with_controls(solution(repo, base, tree, Status.SOLVED, ("app.py",)), RISKY, UNPINNED)
    waited: list[str] = []

    def wait_ci(repo: str, sha: str) -> object:
        waited.append(sha)
        return GREEN

    worker = replace(coding(found, setup.messages, GREEN, fixes=fixes), wait_ci=wait_ci)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    # No espera la CI de un commit que ya se sabe que hay que corregir.
    assert waited == ["c0ffee2"]
    [retry] = fixes.asked
    assert retry == Retry(base, tree, Previous.CONTROLS, controls.evidence([UNPINNED]))
    calls = setup.writer.calls
    assert calls[4] == f"commit en {BRANCH}: {FIX_CONTROLS.format(number=7)}"
    assert calls[-2] == (
        f"comentario: {OPENED.format(number=12)} {CI_PASSED} {HUMAN} {REVIEW}\n\nCorrecciones:\n"
        "1. Falló `fragua/dependencies`. El Coder lo corrigió: Faltaba el caso de @\u200bbeto"
    )
    assert setup.writer.checks[-2:] == [
        ("c0ffee2", DEPENDENCIES, "success"),
        ("c0ffee2", RISK_LEVEL, "neutral"),
    ]
    retries = [e.data for e in setup.sink.events if e.event == "pr_retry"]
    assert retries == [{"retry": 1, "previous": "controls"}]


def test_without_corrections_a_failed_control_goes_to_a_person(
    setup: Setup, tmp_path: Path
) -> None:
    run_with(setup, tmp_path, (UNPINNED,), max_retries=0)
    assert setup.writer.calls[-2] == (
        f"comentario: {OPENED.format(number=12)} {CONTROLS_FAILED}\n\n"
        f"{controls.evidence([UNPINNED])}"
    )
    assert setup.writer.calls[-1] == "in-progress->needs-human-decision"
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["reason"] == "controls_failed"
    assert "fallan controles de Fragua" in setup.messages[-1]


@pytest.mark.parametrize(
    ("result", "text", "reason"),
    [("same", CONTROLS_NOT_FIXED, "not_fixed"), ("budget", CONTROLS_NO_BUDGET, "no_budget")],
)
def test_a_control_the_coder_cannot_fix_goes_to_a_person(
    setup: Setup, tmp_path: Path, result: str, text: str, reason: str
) -> None:
    fixes = Fixes()
    repo, base, tree = proposal_repo(tmp_path)
    same = solution(repo, base, tree, Status.SOLVED, ("app.py",))
    fixes.results.append(NoBudget("sin plata") if result == "budget" else same)
    config = config_with(tmp_path, Mode.NORMAL)
    found = with_controls(solution(repo, base, tree, Status.SOLVED, ("app.py",)), UNPINNED)
    worker = coding(found, setup.messages, fixes=fixes)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    assert setup.writer.calls[-2].startswith(f"comentario: {OPENED.format(number=12)} {text}")
    item = setup.state.item(Key.of(REPO, 7))
    assert item is not None
    assert item.data["reason"] == reason
