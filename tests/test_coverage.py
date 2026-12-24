"""Cobertura de las líneas cambiadas: qué se mide, cómo se lee y qué decide el control."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from fragua import controls, osv
from fragua.cli import main as cli
from fragua.codegen import Regenerated
from fragua.coder.verify import Verification
from fragua.config.loader import load_pinned
from fragua.config.models import ControlsPolicy, RepoEntry
from fragua.controls import COVERAGE, Finding, Verdict
from fragua.coverage import (
    FileLines,
    Measured,
    Unmeasured,
    changed_lines,
    measure,
    parse,
    unsupported,
)
from fragua.home import Home
from fragua.sandbox import CommandResult
from tests.test_controls import trees
from tests.test_work import connected_repo, fake_job

APP = "def suma(a, b):\n    return a + b\n\n\ndef resta(a, b):\n    return a - b\n"


# Qué líneas cambian


def test_only_changed_lines_of_code_count(tmp_path: Path) -> None:
    before = {"app.py": "a = 1\nb = 2\nc = 3\n", "viejo.py": "x = 1\n", "README.md": "hola\n"}
    after: dict[str, str | None] = {
        "app.py": "a = 1\nb = 20\nc = 3\nd = 4\n",
        "nuevo.py": "y = 1\ny = 2\n",
        "viejo.py": None,
        "README.md": "chau\n",
        "tests/test_app.py": "def test_a():\n    assert True\n",
        "solo_borra.py": "",
    }
    repo, base, tree = trees(tmp_path, {**before, "solo_borra.py": "z = 1\n"}, after)
    # Los tests, los borrados, lo que no es código y lo que solo pierde líneas no se miden.
    assert changed_lines(repo, base, tree) == {
        "app.py": frozenset({2, 4}),
        "nuevo.py": frozenset({1, 2}),
    }


# Cómo se lee lo medido


def test_the_report_is_read_line_by_line() -> None:
    text = '{"app.py": {"statements": [1, 2, 5], "missing": [2, 9]}, "x.py": 3}'
    # Una línea sin cubrir que no es código no cuenta; lo que no es un archivo, tampoco.
    assert parse(text) == Measured({"app.py": FileLines(frozenset({1, 2, 5}), frozenset({2}))})


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("null", "los tests no corrieron código del repo"),
        ("no es json", "no se pudo leer el resultado de la medición"),
        ("[1, 2]", "no se pudo leer el resultado de la medición"),
    ],
)
def test_a_report_without_data_is_not_a_measurement(text: str, reason: str) -> None:
    assert parse(text) == Unmeasured(reason)


def test_odd_values_in_the_report_are_ignored() -> None:
    text = '{"a.py": {"statements": [1, "2", 3], "missing": "todo"}, "b.py": {}}'
    assert parse(text) == Measured(
        {
            "a.py": FileLines(frozenset({1, 3}), frozenset()),
            "b.py": FileLines(frozenset(), frozenset()),
        }
    )


@dataclass
class Box:
    """Un sandbox que anota cada comando y responde lo que se le indique, en orden."""

    results: list[CommandResult]
    log: list[tuple[str, Mapping[str, str] | None]] = field(
        default_factory=list[tuple[str, Mapping[str, str] | None]]
    )

    def run(
        self, command: str, timeout: float, environment: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.log.append((command, environment))
        return self.results.pop(0)


def ok(output: str = "") -> CommandResult:
    return CommandResult(0, output, False)


def test_the_tests_run_measuring_and_the_profile_reads_the_result(measurable: str) -> None:
    report = '{"app.py": {"statements": [1, 2], "missing": [2]}}'
    box = Box([ok(), CommandResult(1, "1 failed", False), ok(f"aviso\n{report}\n")])
    measured = measure(box, measurable, "python -m pytest", 60, ("app.py", "lib/x.py"))  # pyright: ignore[reportArgumentType]
    # Aunque fallen tests que ya fallaban, lo que corrió se cuenta.
    assert measured == Measured({"app.py": FileLines(frozenset({1, 2}), frozenset({2}))})
    # El perfil dice cómo preparar, con qué variables correr los tests y cómo leer el resultado.
    assert box.log == [
        ("preparar-medicion", None),
        ("python -m pytest", {"MEDIR": "1"}),
        ("informe app.py lib/x.py", None),
    ]


@pytest.mark.parametrize(
    ("results", "reason"),
    [
        ([CommandResult(1, "", False)], "no se pudo preparar la medición"),
        ([ok(), CommandResult(None, "", False)], "los tests no terminaron a tiempo"),
        ([ok(), ok(), CommandResult(1, "Traceback", False)], "no se pudo leer el resultado"),
        ([ok(), ok(), ok("")], "no se pudo leer el resultado"),
    ],
)
def test_when_measuring_fails_the_reason_is_kept(
    results: list[CommandResult], reason: str, measurable: str
) -> None:
    measured = measure(Box(results), measurable, "pytest", 60, ("app.py",))  # pyright: ignore[reportArgumentType]
    assert isinstance(measured, Unmeasured)
    assert measured.supported
    assert measured.reason.startswith(reason)


@pytest.mark.parametrize("stack", ["python", "node"])
def test_no_profile_measures_yet_and_it_says_so(stack: str) -> None:
    pending = Unmeasured(f"Todavía no se mide la cobertura en {stack}", supported=False)
    assert unsupported(stack) == pending
    box = Box([])
    assert measure(box, stack, "tests", 60, ("app.py",)) == pending  # pyright: ignore[reportArgumentType]
    assert box.log == []


def test_a_profile_that_measures_is_supported(measurable: str) -> None:
    assert unsupported(measurable) is None


# Lo que decide el control


def lines(statements: set[int], missing: set[int]) -> FileLines:
    return FileLines(frozenset(statements), frozenset(missing))


def control(
    tmp_path: Path, measured: object, minimum: int = 80, extra: Mapping[str, str] | None = None
) -> Finding:
    before = {"app.py": "x = 0\n", "tests/test_app.py": "def test_a():\n    assert True\n"}
    repo, base, tree = trees(tmp_path, before, {"app.py": APP, **(extra or {})})
    return controls.coverage(repo, base, tree, measured, minimum)  # pyright: ignore[reportArgumentType]


@pytest.mark.scenario("VER-002-S1")
def test_new_logic_without_tests_fails_and_names_the_lines(tmp_path: Path) -> None:
    measured = Measured({"app.py": lines({1, 2, 5, 6}, {5, 6})})
    found = control(tmp_path, measured)
    assert found == Finding(
        COVERAGE,
        Verdict.FAILED,
        "Los tests corren solo 2 de 4 líneas cambiadas (50 %); el mínimo es 80 %. "
        "Faltan tests para las líneas sin cubrir",
        ("`app.py`: líneas 5 a 6 sin cubrir",),
    )


def test_covered_changes_pass(tmp_path: Path) -> None:
    measured = Measured({"app.py": lines({1, 2, 5, 6}, set())})
    found = control(tmp_path, measured)
    assert found == Finding(
        COVERAGE, Verdict.PASSED, "Los tests corren 4 de 4 líneas cambiadas (100 %)"
    )


@pytest.mark.parametrize(("minimum", "verdict"), [(75, Verdict.PASSED), (76, Verdict.FAILED)])
def test_the_minimum_is_inclusive(tmp_path: Path, minimum: int, verdict: Verdict) -> None:
    measured = Measured({"app.py": lines({1, 2, 5, 6}, {6})})
    found = control(tmp_path, measured, minimum)
    assert found.verdict is verdict
    assert found.details == ("`app.py`: línea 6 sin cubrir",)


def test_uncovered_lines_are_grouped(tmp_path: Path) -> None:
    measured = Measured({"app.py": lines({1, 2, 3, 4, 5, 6}, {1, 3, 4, 6})})
    found = control(tmp_path, measured, 0)
    assert found.details == ("`app.py`: líneas 1, 3 a 4, 6 sin cubrir",)
    assert found.title == "Los tests corren 2 de 6 líneas cambiadas (33 %)"


def test_lines_that_are_not_code_do_not_count(tmp_path: Path) -> None:
    # Líneas vacías o comentarios: el perfil no las cuenta como código.
    measured = Measured({"app.py": lines(set(), set())})
    found = control(tmp_path, measured)
    assert found == Finding(
        COVERAGE, Verdict.PASSED, "Las líneas cambiadas no son código que se ejecute"
    )


def test_a_file_that_could_not_be_analyzed_is_left_out(tmp_path: Path) -> None:
    measured = Measured({"app.py": lines({1, 2}, set())})
    found = control(tmp_path, measured, extra={"otro.py": "def (\n"})
    assert found.title == "Los tests corren 2 de 2 líneas cambiadas (100 %)"


def test_one_changed_line_is_named_in_singular(tmp_path: Path) -> None:
    repo, base, tree = trees(
        tmp_path,
        {"app.py": "x = 0\n", "tests/test_a.py": "def test_a():\n    assert True\n"},
        {"app.py": "x = 1\n"},
    )
    found = controls.coverage(repo, base, tree, Measured({"app.py": lines({1}, set())}), 80)
    assert found.title == "Los tests corren 1 de 1 línea cambiada (100 %)"


def test_without_code_changes_there_is_nothing_to_measure(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"README.md": "a\n"}, {"README.md": "b\n"})
    assert controls.coverage(repo, base, tree, None, 80) == Finding(
        COVERAGE, Verdict.PASSED, "No cambia líneas de código"
    )


def test_a_repo_without_tests_is_not_measured(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"app.py": "x = 0\n"}, {"app.py": APP})
    assert controls.coverage(repo, base, tree, None, 80) == Finding(
        COVERAGE, Verdict.NOT_APPLICABLE, "El repo no tiene tests"
    )


@pytest.mark.parametrize(
    ("measured", "title"),
    [
        (Unmeasured("los tests no terminaron a tiempo"), "los tests no terminaron a tiempo"),
        (None, "no se midió"),
    ],
)
def test_what_could_not_be_measured_is_visible(
    tmp_path: Path, measured: Unmeasured | None, title: str
) -> None:
    found = control(tmp_path, measured)
    assert found == Finding(COVERAGE, Verdict.NOT_APPLICABLE, f"No se pudo medir: {title}")


def test_a_profile_that_cannot_measure_is_not_applicable(tmp_path: Path) -> None:
    pending = Unmeasured("Todavía no se mide la cobertura en python", supported=False)
    assert control(tmp_path, pending) == Finding(
        COVERAGE, Verdict.NOT_APPLICABLE, "Todavía no se mide la cobertura en python"
    )


def test_review_includes_coverage_with_its_minimum(tmp_path: Path) -> None:
    before = {"app.py": "x = 0\n", "tests/test_app.py": "def test_a():\n    assert True\n"}
    repo, base, tree = trees(tmp_path, before, {"app.py": APP})
    measured = Measured({"app.py": lines({1, 2, 5, 6}, {6})})
    # 3 de 4 líneas: pasa con un mínimo de 70, no con el de 80 que se toma por defecto.
    assert controls.review(repo, base, tree, measured, 70)[3].verdict is Verdict.PASSED
    assert controls.review(repo, base, tree, measured)[3].verdict is Verdict.FAILED


# El mínimo, en la configuración


def test_the_minimum_comes_from_the_repo_or_the_global_policy() -> None:
    assert ControlsPolicy().min_diff_coverage == 80
    own = RepoEntry.model_validate({"name": "o/r", "stack": "python", "min_diff_coverage": 60})
    assert own.min_diff_coverage == 60
    with pytest.raises(ValueError, match="less than or equal to 100"):
        RepoEntry.model_validate({"name": "o/r", "stack": "python", "min_diff_coverage": 101})


def test_run_reviews_with_the_minimum_of_the_issue_repo(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = connected_repo(home)
    seen: list[tuple[object, int, object, object]] = []

    def review(
        source: Path,
        base: str,
        tree: str,
        measured: object,
        minimum: int,
        generated: object,
        lookup: object,
    ) -> tuple[Finding, ...]:
        seen.append((measured, minimum, generated, lookup))
        return ()

    monkeypatch.setattr(cli, "review", review)
    reviewer = cli._controls(home.config)  # pyright: ignore[reportPrivateUsage]
    measured, generated = Measured({}), Regenerated()
    verified = Verification("passed", "", measured, generated)
    assert reviewer(fake_job(entry), Path("copia"), "base", "arbol", verified) == ()
    config = load_pinned(home.config).config
    assert config.min_diff_coverage(entry.name) == 80
    assert seen == [(measured, 80, generated, osv.lookup)]


def test_a_repo_can_ask_for_its_own_minimum(home: Home) -> None:
    entry = connected_repo(home)
    config = load_pinned(home.config).config
    own = entry.model_copy(update={"min_diff_coverage": 95})
    changed = replace(config, repos=config.repos.model_copy(update={"repos": (own,)}))
    assert changed.min_diff_coverage(entry.name) == 95
