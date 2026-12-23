"""Código generado: Fragua lo regenera al terminar la propuesta y el control lo comprueba."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest

from fragua import controls
from fragua.codegen import Failed, Regenerated, Stale, generate
from fragua.coder.agent import Attempt, Coder, Outcome, Status, Task
from fragua.coder.draft import CodegenFile, Draft, DraftError
from fragua.coder.propose import Project, check, propose
from fragua.coder.tools import Toolbox
from fragua.coder.verify import Verify
from fragua.config.models import ToolName
from fragua.controls import CODEGEN, Finding, Verdict
from fragua.errors import FraguaError
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult, SandboxError, open_sandbox
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run
from tests.test_controls import trees
from tests.test_workspace import make_bare

SPEC = "schema_version: 1\ncommand: python generar.py\noutputs: ['gen/**', '*.gen.py']\n"
GENERATOR = (
    "from pathlib import Path\n"
    "nombres = Path('nombres.txt').read_text().split()\n"
    "Path('gen').mkdir(exist_ok=True)\n"
    "Path('gen/nombres.py').write_text(f'NOMBRES = {nombres!r}\\n')\n"
)
TEST = (
    "import unittest\nfrom gen.nombres import NOMBRES\n\n\nclass T(unittest.TestCase):\n"
    "    def test_a(self):\n        self.assertIn('ana', NOMBRES)\n"
)
REPO = {
    ".fragua/codegen.yaml": SPEC,
    "generar.py": GENERATOR,
    "nombres.txt": "ana beto\n",
    "gen/__init__.py": "",
    "gen/nombres.py": "NOMBRES = ['ana', 'beto']\n",
    "test_nombres.py": TEST,
}
DECLARED = CodegenFile(
    schema_version=1, command="python generar.py", outputs=("gen/**", "*.gen.py")
)


# Qué es código generado y cómo se reemplaza


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("gen/nombres.py", True),
        ("gen/sub/x.py", True),
        ("modelo.gen.py", True),
        ("src/modelo.gen.py", True),
        ("generar.py", False),
        ("gente/x.py", False),
    ],
)
def test_outputs_are_matched_by_pattern(path: str, expected: bool) -> None:
    assert DECLARED.generates(path) is expected


def draft_of(tmp_path: Path, files: Mapping[str, str] = REPO) -> Draft:
    return Draft(make_bare(tmp_path, files), "HEAD")


def test_fragua_replaces_the_generated_code(tmp_path: Path) -> None:
    draft = draft_of(tmp_path, {**REPO, "gen/viejo.py": "x = 1\n"})
    updated = draft.regenerate(
        {
            "gen/__init__.py": (b"", False),
            "gen/nombres.py": (b"NOMBRES = ['ana']\n", False),
            "gen/nuevo.py": (b"#!/bin/sh\n", True),
        }
    )
    # Cambia lo distinto, borra lo que el generador ya no produce y suma lo nuevo.
    assert updated == ("gen/nombres.py", "gen/nuevo.py", "gen/viejo.py")
    assert draft.read("gen/nombres.py") == "NOMBRES = ['ana']\n"
    assert "gen/viejo.py" not in draft.paths()
    assert "new file mode 100755" in draft.diff()


def test_what_already_matches_changes_nothing(tmp_path: Path) -> None:
    draft = draft_of(tmp_path)
    produced = {
        "gen/__init__.py": (b"", False),
        "gen/nombres.py": (b"NOMBRES = ['ana', 'beto']\n", False),
    }
    assert draft.regenerate(produced) == ()
    assert draft.tree == draft.base


@pytest.mark.parametrize("path", ["generar.py", ".fragua/codegen.yaml", "../gen/x.py"])
def test_only_declared_outputs_can_be_regenerated(tmp_path: Path, path: str) -> None:
    draft = draft_of(tmp_path)
    with pytest.raises(DraftError):
        draft.regenerate({path: (b"x = 1\n", False)})


def test_without_a_declaration_nothing_is_regenerated(tmp_path: Path) -> None:
    draft = draft_of(tmp_path, {"app.py": "x = 1\n"})
    assert draft.codegen is None
    assert draft.regenerate({"gen/x.py": (b"", False)}) == ()


def test_the_coder_is_told_that_fragua_regenerates(tmp_path: Path) -> None:
    draft = draft_of(tmp_path)
    with pytest.raises(DraftError, match=r"cambiá su fuente\. Fragua lo regenera"):
        draft.replace("gen/nombres.py", "beto", "carla")


# Correr el generador


@dataclass
class Box:
    """Un sandbox que responde en orden y anota qué se le pidió leer."""

    results: list[CommandResult]
    files: dict[str, tuple[bytes, bool]] = field(default_factory=dict[str, tuple[bytes, bool]])
    error: str = ""
    commands: list[str] = field(default_factory=list[str])
    exported: list[str] = field(default_factory=list[str])

    def run(
        self, command: str, timeout: float, environment: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.commands.append(command)
        return self.results.pop(0)

    def export(self, paths: list[str], max_bytes: int) -> dict[str, tuple[bytes, bool]]:
        self.exported = list(paths)
        if self.error:
            raise SandboxError(self.error)
        return self.files


def ok(output: str = "") -> CommandResult:
    return CommandResult(0, output, False)


def test_only_the_declared_outputs_are_read() -> None:
    listing = "./gen/nombres.py\0./generar.py\0./modelo.gen.py\0./gen/sub/a.py\0"
    box = Box([ok("generado"), ok(listing)], files={"gen/nombres.py": (b"x", False)})
    produced = generate(box, DECLARED, 60)  # pyright: ignore[reportArgumentType]
    assert produced == {"gen/nombres.py": (b"x", False)}
    assert box.commands[0] == "python generar.py"
    assert box.exported == ["gen/nombres.py", "modelo.gen.py", "gen/sub/a.py"]


@pytest.mark.parametrize(
    ("results", "error", "reason"),
    [
        ([CommandResult(None, "", False)], "", "`python generar.py` no terminó a tiempo"),
        ([CommandResult(2, "boom", False)], "", "`python generar.py` falló (código 2):\nboom"),
        ([ok(), CommandResult(1, "", False)], "", "no se pudieron listar los archivos generados"),
        ([ok(), CommandResult(0, "", True)], "", "no se pudieron listar los archivos generados"),
        ([ok(), ok("./gen/a.py\0")], "muy grande", "no se pudieron leer los archivos generados"),
    ],
)
def test_when_the_generator_fails_the_reason_is_kept(
    results: list[CommandResult], error: str, reason: str
) -> None:
    produced = generate(Box(results, error=error), DECLARED, 60)  # pyright: ignore[reportArgumentType]
    assert isinstance(produced, Failed)
    assert produced.reason.startswith(reason)


# Lo que decide el control


def control(tmp_path: Path, result: object, files: Mapping[str, str] = REPO) -> Finding:
    repo, _, tree = trees(tmp_path, {}, dict(files))
    return controls.codegen(repo, tree, result)  # pyright: ignore[reportArgumentType]


def test_without_generated_code_the_control_does_not_apply(tmp_path: Path) -> None:
    found = control(tmp_path, None, {"app.py": "x = 1\n"})
    assert found == Finding(CODEGEN, Verdict.NOT_APPLICABLE, "El repo no declara código generado")


def test_code_that_matches_its_source_passes(tmp_path: Path) -> None:
    found = control(tmp_path, Regenerated())
    assert found == Finding(CODEGEN, Verdict.PASSED, "El código generado coincide con su fuente")


def test_what_fragua_regenerated_is_listed(tmp_path: Path) -> None:
    found = control(tmp_path, Regenerated(("gen/nombres.py",)))
    assert found == Finding(
        CODEGEN,
        Verdict.PASSED,
        "Fragua regeneró 1 archivo con `python generar.py`",
        ("`gen/nombres.py`",),
    )


@pytest.mark.scenario("VER-003-S1")
@pytest.mark.scenario("VER-003-S2")
def test_generated_code_that_does_not_match_fails(tmp_path: Path) -> None:
    found = control(tmp_path, Stale(("gen/nombres.py", "gen/otro.py")))
    assert found == Finding(
        CODEGEN,
        Verdict.FAILED,
        "El código generado no coincide con su fuente (2 archivos): "
        "se regenera con `python generar.py`",
        ("`gen/nombres.py`", "`gen/otro.py`"),
    )


def test_a_generator_that_fails_fails_the_control(tmp_path: Path) -> None:
    found = control(tmp_path, Failed("`python generar.py` falló"))
    assert found == Finding(
        CODEGEN,
        Verdict.FAILED,
        "No se pudo regenerar el código generado",
        ("`python generar.py` falló",),
    )


def test_unchecked_generated_code_is_visible(tmp_path: Path) -> None:
    found = control(tmp_path, None)
    assert found == Finding(CODEGEN, Verdict.NOT_APPLICABLE, "No se comprobó el código generado")


def test_an_unreadable_declaration_fails(tmp_path: Path) -> None:
    found = control(tmp_path, None, {".fragua/codegen.yaml": "command: [\n"})
    assert found.verdict is Verdict.FAILED
    assert found.title == "No se puede leer qué código es generado"


def test_review_ends_with_the_generated_code(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"app.py": "x = 0\n"}, {"app.py": "x = 1\n"})
    assert [f.name for f in controls.review(repo, base, tree)][-1] == CODEGEN


# Con Docker: el recorrido de verdad


@pytest.fixture
def run() -> RunContext:
    return make_run(MemoryTraceSink(), FakeClock())


@dataclass(frozen=True)
class ChangesTheSource:
    """Un Coder que cambia la fuente del código generado y nada más."""

    source: str = "ana carla\n"

    def solve(
        self, run: RunContext, task: Task, toolbox: Toolbox, baseline: CommandResult, verify: Verify
    ) -> Outcome:
        draft = toolbox.bench.draft
        draft.replace("nombres.txt", "ana beto\n", self.source)
        attempt = Attempt("Listo", draft.tree, verify(draft.tree))
        return Outcome(
            Status.SOLVED, "Listo", draft.diff(), ("nombres.txt",), (attempt,), tree=draft.tree
        )


ALL = tuple(ToolName)
TASK = Task("Cambiar a Carla", "beto por carla", "issue #3", "python -m unittest")


def test_fragua_regenerates_and_verifies_again(image: str, run: RunContext, tmp_path: Path) -> None:
    bare = make_bare(tmp_path, REPO)
    notes: list[str] = []
    coder = cast(Coder, ChangesTheSource())
    outcome = propose(run, coder, Project("python", bare, "HEAD", "r"), TASK, ALL, notes.append)
    assert outcome.status is Status.SOLVED
    assert outcome.codegen == Regenerated(("gen/nombres.py",))
    assert outcome.files == ("gen/nombres.py", "nombres.txt")
    assert "+NOMBRES = ['ana', 'carla']" in outcome.diff
    regenerated = outcome.attempts[-1]
    assert regenerated.summary == "Fragua regeneró el código generado con `python generar.py`"
    assert regenerated.verification.accepted
    assert outcome.tree == regenerated.tree
    assert "Regenerando el código generado…" in notes


def test_regenerated_code_that_breaks_the_tests_is_not_kept(
    image: str, run: RunContext, tmp_path: Path
) -> None:
    bare = make_bare(tmp_path, REPO)
    coder = cast(Coder, ChangesTheSource("beto carla\n"))
    outcome = propose(run, coder, Project("python", bare, "HEAD", "r"), TASK, ALL, lambda _: None)
    # El test pide `ana`: con el código regenerado falla, y la propuesta queda como estaba.
    assert outcome.codegen == Failed("con el código regenerado, los tests no pasan")
    assert outcome.files == ("nombres.txt",)
    assert len(outcome.attempts) == 1


def test_a_resumed_pr_only_compares(image: str, run: RunContext, tmp_path: Path) -> None:
    bare = make_bare(tmp_path, REPO)
    draft = Draft(bare, "HEAD")
    draft.create("nuevo.txt", "x\n")
    project = Project("python", bare, "HEAD", "r")
    assert check(run, project, "python -m unittest", draft.tree, lambda _: None).codegen == (
        Regenerated()
    )
    stale = Draft(bare, "HEAD")
    stale.replace("nombres.txt", "ana beto\n", "ana carla\n")
    verification = check(run, project, "python -m unittest", stale.tree, lambda _: None)
    assert verification.codegen == Stale(("gen/nombres.py",))


def test_files_are_read_from_the_sandbox_with_a_limit(image: str, tmp_path: Path) -> None:
    repo, _, tree = trees(tmp_path, {}, {"a.txt": "hola\n", "b.sh": "#!/bin/sh\n"})
    with open_sandbox(image) as sandbox:
        sandbox.load(repo, tree)
        assert (
            sandbox.run("chmod +x b.sh && ln -s a.txt enlace && mkdir carpeta", 30).exit_code == 0
        )
        found = sandbox.export(["a.txt", "b.sh", "enlace", "carpeta"], 1_000_000)
        # Solo archivos comunes: ni enlaces ni carpetas.
        assert found == {"a.txt": (b"hola\n", False), "b.sh": (b"#!/bin/sh\n", True)}
        assert sandbox.export([], 10) == {}
        with pytest.raises(FraguaError, match="ocupan demasiado"):
            sandbox.export(["a.txt"], 100)
