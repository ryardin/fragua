"""El paquete de decisión: lo que ve una persona en el PR para aprobarlo o rechazarlo."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from fragua.app.checks import CiResult
from fragua.budget.entries import BudgetEntry, JsonlBudgetLedger
from fragua.cli import main as cli
from fragua.coder.agent import Status
from fragua.config.models import Mode
from fragua.controls import TEST_DIFF, Finding, Verdict
from fragua.decision import TITLE, FileStat, Package, render
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.policy import Evidence, classify
from fragua.review import Kind, Remark, Review, Severity
from fragua.state.store import WorkState
from fragua.work import Job, stats
from tests.conftest import commit_all, init_repo
from tests.fakes import FakeClock, MemoryTraceSink
from tests.test_run import REPO, FakeWriter, Setup, config_with, marking
from tests.test_work import coding, proposal_repo, solution


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(
        WorkState(tmp_path / "work.db"), FakeWriter(), MemoryTraceSink(), FakeClock(), [], []
    )


def remark(kind: Kind, path: str = "app.py", text: str = "Puede fallar") -> Remark:
    return Remark(path, 3, Severity.MEDIUM, "lógica", kind, text)


RISKY = Review("Revisado", (remark(Kind.RISK, "pagos.py", "Cobra dos veces"),))
CONTROLS = (Finding(TEST_DIFF, Verdict.PASSED, "No toca tests"),)
EVIDENCE = Evidence(("app.py",), CONTROLS, CiResult.PASSED, RISKY.remarks)
PACKAGE = Package(
    7,
    "Sumar el descuento",
    classify(EVIDENCE),
    (FileStat("app.py", 3, 1), FileStat("logo.png", None, None)),
    CONTROLS,
    "La CI del repo pasó.",
    RISKY,
    Decimal("0.4213"),
)


def section(text: str, heading: str) -> list[str]:
    """Las líneas de una sección, hasta la línea en blanco. `heading` es el comienzo del título."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading)) + 1
    end = lines.index("", start)
    return lines[start:end]


@pytest.mark.scenario("POL-006-S1")
def test_rules_and_signals_are_listed_apart() -> None:
    text = render(PACKAGE)
    assert section(text, "**Reglas que exigen una persona:**") == [
        "- El repo todavía no cumple los requisitos para operar con menos supervisión.",
        "- No se midió la cobertura del cambio.",
    ]
    assert section(text, "**Señales que subieron el nivel:**") == [
        "- El Reviewer marcó un riesgo en `pagos.py`: Cobra dos veces"
    ]


def test_the_package_has_everything_to_decide() -> None:
    text = render(PACKAGE)
    assert text.startswith(f"{TITLE}\n\n**Nivel 2: necesita la aprobación de una persona.**")
    assert "**Por qué:** resuelve el issue #7, «Sumar el descuento»." in text
    assert section(text, "**Qué cambia:** 2 archivos, +3 −1.") == [
        "- `app.py` (+3 −1)",
        "- `logo.png` (binario)",
    ]
    assert section(text, "**Verificación:**") == [
        "- La CI del repo pasó.",
        "- `fragua/test-diff`: pasó. No toca tests.",
    ]
    assert "**Revisión del Reviewer:** sin bloqueos; 1 riesgo." in text
    assert "**QA:** no aplica todavía" in text
    assert "se revierte el commit de integración (`git revert`)" in text
    assert text.endswith("**Costo:** 0.4213 USD en este issue hasta ahora.")


def test_without_signals_it_says_so() -> None:
    level = classify(replace(EVIDENCE, review=()))
    text = render(replace(PACKAGE, level=level, review=Review("Bien")))
    assert section(text, "**Señales que subieron el nivel:**") == ["- Ninguna."]
    assert "**Revisión del Reviewer:** sin bloqueos ni riesgos." in text


@pytest.mark.parametrize(
    ("review", "said"),
    [
        (Review("Mal", (remark(Kind.BLOCK), remark(Kind.BLOCK))), "2 bloqueos sin corregir"),
        (Review("Mal", (remark(Kind.BLOCK),)), "1 bloqueo sin corregir"),
        (Review("Ojo", (remark(Kind.RISK), remark(Kind.RISK))), "sin bloqueos; 2 riesgos"),
        ("se cortó la conexión", "no pudo terminar (se cortó la conexión)"),
        (None, "no hubo; no hay un Reviewer configurado"),
    ],
)
def test_what_the_reviewer_said(review: Review | str | None, said: str) -> None:
    assert f"**Revisión del Reviewer:** {said}." in render(replace(PACKAGE, review=review))


def test_many_files_are_listed_up_to_a_limit() -> None:
    files = tuple(FileStat(f"f{index}.py", 1, 0) for index in range(25))
    text = render(replace(PACKAGE, files=files))
    listed = section(text, "**Qué cambia:** 25 archivos, +25 −0.")
    assert (len(listed), listed[-1]) == (21, "- Y 5 más.")
    assert render(replace(PACKAGE, files=files[:20])).count("(+1 −0)") == 20


def test_without_the_file_list_it_says_where_to_look() -> None:
    text = render(replace(PACKAGE, files=()))
    assert "**Qué cambia:** no se pudo leer la lista de archivos; miralos en el PR." in text


def test_an_unknown_cost_is_not_shown_as_zero() -> None:
    text = render(replace(PACKAGE, cost=None))
    assert text.endswith("**Costo:** no se pudo leer el registro de gastos.")


@pytest.mark.parametrize(
    ("files", "caveat"),
    [
        (("Dockerfile",), "Cambia la infraestructura"),
        ((".github/workflows/ci.yml",), "Cambia la CI o la configuración del repo"),
    ],
)
def test_what_a_revert_does_not_undo(files: tuple[str, ...], caveat: str) -> None:
    level = classify(replace(EVIDENCE, files=files))
    undo = section(render(replace(PACKAGE, level=level)), "**Cómo se deshace:** si después")
    assert [line for line in undo if line.startswith(f"- {caveat}")] != []


def test_new_dependencies_are_a_caveat_too() -> None:
    added = Finding("fragua/new-dependencies", Verdict.RISK, "Agrega `left-pad`")
    level = classify(replace(EVIDENCE, controls=(*CONTROLS, added)))
    text = render(replace(PACKAGE, level=level))
    assert "- Agrega o actualiza dependencias: revertir las saca del lockfile" in text


def test_a_plain_change_has_no_caveats() -> None:
    lines = render(PACKAGE).splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("**Cómo se deshace:**"))
    assert lines[start + 1] == ""


def test_text_from_outside_goes_through_the_cleaner() -> None:
    risky = Review("Ojo", (remark(Kind.RISK, text="avisale a @ana"),))
    # Una regla que nombra un archivo del repo y una señal escrita por el modelo.
    level = classify(replace(EVIDENCE, files=(".github/@ana.yml",), review=risky.remarks))
    found = replace(PACKAGE, title="Pedido de @ana", level=level, review=risky)
    found = replace(found, files=(FileStat("de @ana.py", 1, 0),))
    assert "@" not in render(found, lambda value: value.replace("@", "(at)"))
    failed = replace(found, review="lo cortó @ana")
    assert "@" not in render(failed, lambda value: value.replace("@", "(at)"))


def test_stats_count_lines_and_mark_binaries(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "a.py").write_text("uno\ndos\n", encoding="utf-8")
    (repo / "logo.png").write_bytes(b"\x89PNG\0\0")
    base = commit_all(repo, "base")
    (repo / "a.py").write_text("uno\ntres\ncuatro\n", encoding="utf-8")
    (repo / "logo.png").write_bytes(b"\x89PNG\0\1")
    (repo / "con espacio.txt").write_text("x\n", encoding="utf-8")
    commit_all(repo, "cambio")
    before = git(repo, "rev-parse", f"{base}^{{tree}}").strip()
    after = git(repo, "rev-parse", "HEAD^{tree}").strip()
    assert stats(repo, before, after) == (
        FileStat("a.py", 2, 1),
        FileStat("con espacio.txt", 1, 0),
        FileStat("logo.png", None, None),
    )


# --- En el PR


def test_the_package_is_a_comment_on_the_pr(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))

    def spent(job: Job) -> Decimal:
        assert (job.repo.name, job.issue.number) == (REPO, 7)
        return Decimal("1.5")

    worker = replace(coding(found, setup.messages), spent=spent)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    [body] = setup.writer.pull_comments
    assert body.startswith(TITLE)
    assert "**Por qué:** resuelve el issue #7, «Sumar el descuento»." in body
    assert "**Qué cambia:** 4 archivos" in body
    assert "- La CI del repo pasó." in body
    assert "- No hubo revisión del Reviewer." in body
    assert body.endswith("**Costo:** 1.5000 USD en este issue hasta ahora.")
    assert "El paquete para decidir está en el PR #12" in setup.writer.calls[-2]


def test_an_unreadable_ledger_does_not_stop_the_pr(setup: Setup, tmp_path: Path) -> None:
    repo, base, tree = proposal_repo(tmp_path)
    config = config_with(tmp_path, Mode.NORMAL)
    found = solution(repo, base, tree, Status.SOLVED, ("app.py",))

    def broken(job: Job) -> Decimal:
        raise FraguaError("asiento inválido")

    worker = replace(coding(found, setup.messages), spent=broken)
    assert setup.taker(config, worker=worker)(marking(7), config.repo(REPO))
    [body] = setup.writer.pull_comments
    assert body.endswith("**Costo:** no se pudo leer el registro de gastos.")
    assert "No pude sumar lo gastado en el issue: asiento inválido" in setup.messages


def entry(repo: str, issue: int | None, cost: str, instance: str = "a") -> BudgetEntry:
    return BudgetEntry(
        ts=datetime(2026, 1, 15, tzinfo=UTC),
        kind="model",
        repo=repo,
        issue=issue,
        instance_id=instance,
        run_id="run-1",
        cost_usd=Decimal(cost),
    )


def test_the_cost_adds_every_run_of_that_issue(tmp_path: Path) -> None:
    for instance, items in {
        "a": [entry("org/tienda", 7, "0.10"), entry("org/tienda", 8, "5")],
        "b": [entry("org/tienda", 7, "0.25", "b"), entry("org/otro", 7, "3", "b")],
    }.items():
        ledger = JsonlBudgetLedger(tmp_path, instance)
        for item in items:
            ledger.append(item)
    ledger = JsonlBudgetLedger(tmp_path, "a")
    ledger.append(entry("org/tienda", None, "9"))
    cost = cli._issue_cost  # pyright: ignore[reportPrivateUsage]
    assert cost(ledger, "org/tienda", 7) == Decimal("0.35")
    assert cost(ledger, "org/tienda", 9) == Decimal(0)
