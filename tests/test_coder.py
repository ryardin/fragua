from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import pytest

from fragua.budget.guard import BudgetGuard, WarningLog
from fragua.coder import propose as propose_module
from fragua.coder.agent import Attempt, Coder, NewTests, Outcome, Previous, Status, Task
from fragua.coder.draft import Draft, DraftError
from fragua.coder.propose import (  # pyright: ignore[reportPrivateUsage]
    Project,
    _without_fix,  # pyright: ignore[reportPrivateUsage]
    check,
    propose,
)
from fragua.coder.tools import MAX_OUTPUT, Toolbox, Workbench
from fragua.coder.verify import Verification, failures, judge
from fragua.config.loader import DirectoryTree, FraguaConfig, load_tree
from fragua.config.models import READ_ONLY, CoderPolicy, ToolName
from fragua.coverage import Unmeasured
from fragua.errors import Cancelled, FraguaError
from fragua.gitio import git
from fragua.llm.messages import (
    ModelError,
    ModelInterrupted,
    Reply,
    ToolCall,
    ToolResult,
    ToolResults,
    Usage,
    UserMessage,
)
from fragua.llm.router import ModelRouter
from fragua.llm.untrusted import Untrusted
from fragua.obs.trace import RunContext
from fragua.sandbox import CommandResult
from fragua.scaffold import TEMPLATES
from tests.conftest import init_repo
from tests.fakes import FakeClock, MemoryLedger, MemoryTraceSink, RecordingNotifier
from tests.helpers import make_run
from tests.test_llm import NoPause, ScriptedProvider, rules
from tests.test_workspace import make_bare

ALL = tuple(ToolName)
CODEGEN = """\
schema_version: 1
command: make api
outputs: ["src/api/**", "*.gen.py"]
"""
FILES = {
    "app.py": "def suma(a, b):\n    return a - b\n",
    "src/api/cliente.py": "generado = 1\n",
    "modelo.gen.py": "generado = 2\n",
    ".fragua/codegen.yaml": CODEGEN,
    ".github/workflows/ci.yml": "on: push\n",
    "docs/guía larga.md": "hola\n",
}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return make_bare(tmp_path, FILES)


@pytest.fixture
def plain(tmp_path: Path) -> Path:
    """La misma copia, sin código generado declarado: no hay nada que regenerar."""
    return make_bare(tmp_path, {k: v for k, v in FILES.items() if k != ".fragua/codegen.yaml"})


@pytest.fixture
def draft(source: Path) -> Draft:
    return Draft(source, "HEAD")


# --- Propuesta


def test_changes_become_an_applicable_diff(
    draft: Draft, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft.replace("app.py", "a - b", "a + b")
    draft.create("nuevo/ñandú.py", "x = 1\n")
    draft.delete("docs/guía larga.md")
    # Preferencias comunes del usuario que cambian el formato de los diffs.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "diff.noprefix")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "color.ui")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "always")
    diff = draft.diff()
    clone = tmp_path / "clon"
    git(tmp_path, "clone", "-q", "-c", "core.autocrlf=false", str(source), str(clone))
    (tmp_path / "p.diff").write_text(diff, encoding="utf-8", newline="")
    git(clone, "apply", str(tmp_path / "p.diff"))
    assert (clone / "app.py").read_text(encoding="utf-8") == "def suma(a, b):\n    return a + b\n"
    assert (clone / "nuevo/ñandú.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (clone / "docs/guía larga.md").exists()


def test_source_branch_is_never_modified(draft: Draft, source: Path) -> None:
    before = git(source, "for-each-ref")
    draft.replace("app.py", "a - b", "a + b")
    assert git(source, "for-each-ref") == before
    assert Draft(source, "HEAD").read("app.py") == FILES["app.py"]


@pytest.mark.parametrize(
    "path",
    [
        "../fuera.py",
        "/etc/x",
        "C:/x.py",
        "a\\b.py",
        "a//b",
        "./a.py",
        ".git/config",
        "sub/.GIT/hooks/x",
        "",
        "a\nb",
    ],
)
def test_paths_outside_the_repo_are_rejected(draft: Draft, path: str) -> None:
    with pytest.raises(DraftError, match="ruta inválida"):
        draft.create(path, "x")
    with pytest.raises(DraftError, match="ruta inválida"):
        draft.read(path)
    assert draft.tree == draft.base


@pytest.mark.scenario("COD-002-S1")
@pytest.mark.parametrize("path", ["src/api/cliente.py", "modelo.gen.py"])
def test_generated_file_is_not_edited(draft: Draft, path: str) -> None:
    with pytest.raises(DraftError, match=r"código generado: cambiá su fuente.*`make api`"):
        draft.replace(path, "generado", "otro")
    with pytest.raises(DraftError, match="código generado"):
        draft.delete(path)
    with pytest.raises(DraftError, match="código generado"):
        draft.create("src/api/otro.py", "x")
    assert draft.diff() == ""


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", ".GitHub/Workflows/otro.yml", ".fragua/codegen.yaml"]
)
def test_ci_and_fragua_configuration_are_not_modified(draft: Draft, path: str) -> None:
    with pytest.raises(DraftError, match="no se modifica"):
        draft.create(path, "x")
    with pytest.raises(DraftError, match="no se modifica"):
        draft.delete(path)


def test_replacement_must_be_unique(draft: Draft) -> None:
    for old, problem in (("zzz", "no aparece"), ("a", "aparece"), ("", "no aparece")):
        with pytest.raises(DraftError, match=problem):
            draft.replace("app.py", old, "x")
    with pytest.raises(DraftError, match="ya existe"):
        draft.create("app.py", "x")
    with pytest.raises(DraftError, match="no existe"):
        draft.replace("otro.py", "a", "b")


def _with_raw_files(tmp_path: Path) -> Draft:
    work = tmp_path / "crudo"
    init_repo(work)
    (work / "crlf.txt").write_bytes(b"uno\r\ndos\r\n")
    (work / "mixto.txt").write_bytes(b"uno\r\ndos\n")
    (work / "binario").write_bytes(b"\0\1")
    (work / "latin.txt").write_bytes("ñ".encode("latin-1"))
    git(work, "add", "-A")
    link = git(work, "hash-object", "-w", "binario").strip()
    git(work, "update-index", "--add", "--cacheinfo", f"120000,{link},enlace")
    git(work, "update-index", "--chmod=+x", "crlf.txt")
    tree = git(work, "write-tree").strip()
    return Draft(work, tree)


def test_line_endings_and_mode_are_kept(tmp_path: Path) -> None:
    draft = _with_raw_files(tmp_path)
    assert draft.read("crlf.txt") == "uno\ndos\n"
    draft.replace("crlf.txt", "uno\ndos", "uno\ntres")
    draft.replace("mixto.txt", "dos", "tres")
    lines = [
        line for line in draft.diff().split("\n") if line[:1] in "+-" and line[1:2] not in "+-"
    ]
    assert lines == ["-dos\r", "+tres\r", "-dos", "+tres"]
    assert "mode" not in draft.diff()


def test_links_and_binaries_are_not_text(tmp_path: Path) -> None:
    draft = _with_raw_files(tmp_path)
    for path, problem in (
        ("enlace", "archivo común"),
        ("binario", "binario"),
        ("latin.txt", "UTF-8"),
    ):
        with pytest.raises(DraftError, match=problem):
            draft.read(path)
    # Escribir "a través" de un enlace llevaría a otro lugar.
    with pytest.raises(DraftError, match="no se pudo guardar"):
        draft.create("enlace/x.py", "x")


def test_too_large_file_is_rejected(draft: Draft) -> None:
    with pytest.raises(DraftError, match="demasiado grande"):
        draft.create("grande.txt", "x" * 1_000_001)


def test_overlay_takes_only_some_files_from_the_proposal(draft: Draft, source: Path) -> None:
    draft.replace("app.py", "a - b", "a + b")
    draft.create("tests/test_app.py", "nuevo\n")
    tree = draft.overlay(("tests/test_app.py",))
    assert git(source, "show", f"{tree}:tests/test_app.py") == "nuevo\n"
    assert git(source, "show", f"{tree}:app.py") == FILES["app.py"]
    assert draft.overlay(()) == draft.base


def test_search_and_listing(draft: Draft) -> None:
    draft.create("src/nuevo.py", "valor = suma(1, 2)\n")
    assert draft.paths("**/*.md") == ("docs/guía larga.md",)
    assert draft.paths("src/*.py") == ("src/nuevo.py",)
    assert draft.search(r"suma\(", "**/*.py") == (
        "app.py:1:def suma(a, b):",
        "src/nuevo.py:1:valor = suma(1, 2)",
    )
    assert draft.search("--no-existe") == ()
    with pytest.raises(DraftError, match="no se pudo buscar"):
        draft.search("(")


# --- Herramientas


@dataclass
class FakeRunner:
    result: CommandResult = field(default_factory=lambda: CommandResult(0, "ok", False))
    log: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])

    def run(
        self, command: str, timeout: float, environment: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.log.append(("run", command))
        return self.result

    def load(self, source: Path, commit: str, paths: tuple[str, ...]) -> None:
        self.log.append(("load", *paths))


def call(name: str, **arguments: object) -> ToolCall:
    return ToolCall(f"id-{name}", name, arguments)


@pytest.fixture
def run(sink: MemoryTraceSink, clock: FakeClock) -> RunContext:
    return make_run(sink, clock)


@pytest.mark.scenario("INJ-003-S1")
def test_undeclared_tool_is_rejected_and_recorded(
    draft: Draft, run: RunContext, sink: MemoryTraceSink
) -> None:
    runner = FakeRunner()
    box = Toolbox(Workbench(draft, runner), (ToolName.READ,))
    assert [tool.name for tool in box.tools()] == ["leer"]
    for name in ("ejecutar", "desplegar"):
        result = box.call(run, call(name, comando="cat /etc/passwd"))
        assert result.failed
        assert "no está permitida" in result.output.text
    assert runner.log == []
    denied = [e.data for e in sink.events if e.event == "permission_denied"]
    assert denied == [{"tool": "ejecutar"}, {"tool": "desplegar"}]


def test_each_role_has_its_tools_in_the_configuration() -> None:
    config = load_tree(DirectoryTree(TEMPLATES / "fragua-config"))
    assert config.routing.roles["coder"].tools == ALL
    assert config.routing.roles["reviewer"].tools == READ_ONLY


def test_invalid_arguments_are_explained(draft: Draft, run: RunContext) -> None:
    box = Toolbox(Workbench(draft, FakeRunner()), ALL)
    for wrong in (call("leer"), call("leer", ruta="app.py", desde="1", otro=1)):
        result = box.call(run, wrong)
        assert result.failed
        assert "argumentos inválidos" in result.output.text
    result = box.call(run, call("leer", ruta="no.py", desde=1))
    assert result.failed
    assert result.output.text == "`no.py` no existe"


def test_command_sees_the_edits(draft: Draft, run: RunContext) -> None:
    runner = FakeRunner(CommandResult(1, "x" * (MAX_OUTPUT + 5) + "\nghp_" + "a" * 36, False))
    box = Toolbox(Workbench(draft, runner), ALL)
    box.call(run, call("ejecutar", comando="ls"))
    box.call(run, call("editar", ruta="app.py", buscar="a - b", reemplazar="a + b"))
    box.call(run, call("crear", ruta="b.py", contenido="x"))
    box.call(run, call("borrar", ruta="docs/guía larga.md"))
    result = box.call(run, call("ejecutar", comando="pytest"))
    box.call(run, call("ejecutar", comando="pytest"))
    assert runner.log == [
        ("run", "ls"),
        ("run", "rm -f -- 'docs/guía larga.md'"),
        ("load", "app.py", "b.py"),
        ("run", "pytest"),
        ("run", "pytest"),
    ]
    # Un test que falla es información, no un error de la herramienta.
    assert not result.failed
    assert result.output.text.startswith("[…]")
    assert result.output.text.endswith("[código de salida 1]")
    assert "ghp_" not in result.output.text
    runner.result = CommandResult(None, "", False)
    assert "se cortó por tiempo" in box.call(run, call("ejecutar", comando="x")).output.text


def test_long_outputs_are_cut(draft: Draft, run: RunContext) -> None:
    draft.create("largo.txt", "\n".join(f"línea {n}" for n in range(1, 1001)))
    box = Toolbox(Workbench(draft, FakeRunner()), ALL)
    text = box.call(run, call("leer", ruta="largo.txt", desde=101)).output.text
    assert text.startswith("101\tlínea 101\n")
    assert text.endswith("700\tlínea 700\n[faltan 300 líneas]")
    found = box.call(run, call("buscar", expresion="línea", archivos="**")).output.text
    assert found.endswith("[y 700 más: acotá la búsqueda]")
    assert box.call(run, call("listar", patron="*.zip")).output.text == "sin resultados"


# --- Verificación


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("FAILED tests/t.py::a - assert 1\nERROR tests/b.py - x", {"tests/t.py::a", "tests/b.py"}),
        ("FAIL: test_x (t.T.test_x)\nFAILED (failures=1)", {"test_x (t.T.test_x)"}),
        ("✖ suma (1.25ms)\n✖ failing tests:", {"suma"}),
        ("    not ok 3 - resta", {"resta"}),
        ("  ● calc › suma", {"calc › suma"}),
        ("\x1b[31m FAIL \x1b[39m a.test.ts > suma", {"a.test.ts > suma"}),
        ("  1) calc suma", {"calc suma"}),
        ("*** Error compiling './pkg/a.py'...\n  File", {"./pkg/a.py"}),
        ("3 passed", set[str]()),
    ],
)
def test_failures_of_each_test_runner(output: str, expected: set[str]) -> None:
    assert failures(output) == expected


@pytest.mark.parametrize(
    ("code", "output", "started"),
    [
        (127, "sh: 1: noexiste: not found\n", False),
        (126, "sh: 1: ./t: Permission denied", False),
        (1, "/deps/venv/bin/python: No module named uv\n", False),
        (1, "aviso\n/usr/bin/python3.13: No module named pytest", False),
        (1, "E   ModuleNotFoundError: No module named 'app'", True),
        (1, "/usr/bin/python: No module named uv\n1 failed", True),
        (5, "no tests ran in 0.05s", True),
        (0, "/usr/bin/python: No module named uv", True),
        (None, "", True),
    ],
)
def test_commands_that_never_started(code: int | None, output: str, started: bool) -> None:
    assert (CommandResult(code, output, truncated=False).launch_error is None) == started


def ran(code: int | None, *failed: str, truncated: bool = False) -> CommandResult:
    return CommandResult(code, "".join(f"FAILED {name}\n" for name in failed), truncated)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (ran(1, "a"), ran(0), "passed"),
        (ran(None), ran(0), "passed"),
        (ran(0), ran(1, "a"), "failed"),
        (ran(1, "red", "a"), ran(1, "red"), "no_new_failures"),
        (ran(1, "red"), ran(1, "red", "b"), "failed"),
        (ran(1), ran(1), "failed"),
        (ran(1, "red"), ran(2, "red"), "failed"),
        (ran(1, "red", truncated=True), ran(1, "red"), "failed"),
        (ran(1, "red"), ran(1, "red", truncated=True), "failed"),
        (ran(None, "red"), ran(None, "red"), "failed"),
    ],
)
def test_judgement(before: CommandResult, after: CommandResult, expected: str) -> None:
    verification = judge(before, after)
    assert verification.result == expected
    assert verification.accepted == (expected != "failed")


# --- Agente

TASK = Task("La suma resta", "suma(2, 1) da 1", "issue #12", "pytest")


def says(text: str, *calls: ToolCall) -> Reply:
    return Reply(text, calls, Usage(10, 5), "tools" if calls else "done")


def edit(old: str, new: str) -> Reply:
    return says("", call("editar", ruta="app.py", buscar=old, reemplazar=new))


@dataclass
class Scene:
    config: FraguaConfig
    root: Path
    run: RunContext
    draft: Draft
    verifications: list[Verification] = field(default_factory=list[Verification])
    verified: list[str] = field(default_factory=list[str])

    def router(self, provider: ScriptedProvider) -> ModelRouter:
        routing = rules()
        guard = BudgetGuard(
            replace(self.config, routing=routing),
            MemoryLedger(),
            WarningLog(self.root / "w"),
            RecordingNotifier(),
            NoPause(),
        )
        return ModelRouter(routing, {"fake": provider}, guard)

    def solve(
        self,
        provider: ScriptedProvider,
        policy: CoderPolicy | None = None,
        baseline: CommandResult | None = None,
        check_allowed: Callable[[], None] = lambda: None,
    ) -> Outcome:
        def verify(tree: str) -> Verification:
            self.verified.append(tree)
            return self.verifications.pop(0)

        coder = Coder(self.router(provider), policy or CoderPolicy(), check_allowed)
        box = Toolbox(Workbench(self.draft, FakeRunner()), ALL)
        return coder.solve(self.run, TASK, box, baseline or ran(0), verify)


@pytest.fixture
def scene(config: FraguaConfig, tmp_path: Path, run: RunContext, draft: Draft) -> Scene:
    return Scene(config, tmp_path, run, draft)


BROKEN = Verification("failed", "x" * MAX_OUTPUT + "AssertionError ghp_" + "a" * 36)
PASSED = Verification("passed", "1 passed")


def external(provider: ScriptedProvider) -> list[str]:
    last = provider.requests[-1].messages[-1]
    assert isinstance(last, UserMessage)
    return [part.text for part in last.parts if isinstance(part, Untrusted)]


@pytest.mark.scenario("COD-003-S1")
def test_failed_verification_is_retried_with_its_log(scene: Scene) -> None:
    scene.verifications = [BROKEN, PASSED]
    provider = ScriptedProvider(
        [edit("a - b", "a * b"), says("listo"), edit("a * b", "a + b"), says("era una resta")]
    )
    outcome = scene.solve(provider)
    log = provider.requests[2].messages[4]
    assert isinstance(log, UserMessage)
    text = next(part for part in log.parts if isinstance(part, Untrusted)).text
    assert "AssertionError" in text
    assert len(text) <= MAX_OUTPUT + 10
    assert "ghp_" not in text
    assert (outcome.status, outcome.detail) == (Status.SOLVED, "era una resta")
    assert [a.verification.result for a in outcome.attempts] == ["failed", "passed"]
    assert [a.tree for a in outcome.attempts] == scene.verified
    assert len(set(scene.verified)) == 2
    assert "+    return a + b" in outcome.diff


@pytest.mark.scenario("COD-003-S2")
def test_exhausted_retries_are_escalated_with_history(scene: Scene, sink: MemoryTraceSink) -> None:
    scene.verifications = [BROKEN] * 3
    provider = ScriptedProvider(
        [edit("a - b", "a * b"), says("uno"), says("dos"), says("tres"), says("de más")]
    )
    outcome = scene.solve(provider, CoderPolicy(max_retries=2))
    assert outcome.status is Status.EXHAUSTED
    assert [a.summary for a in outcome.attempts] == ["uno", "dos", "tres"]
    assert len(provider.requests) == 4
    (event,) = [e for e in sink.events if e.event == "needs_human_decision"]
    assert event.data == {"attempts": ["uno", "dos", "tres"]}
    assert "a * b" in outcome.diff


def test_no_changes_is_not_a_solution(scene: Scene) -> None:
    outcome = scene.solve(ScriptedProvider([says("falta información")]))
    assert (outcome.status, outcome.detail) == (Status.NO_CHANGES, "falta información")
    assert (outcome.diff, outcome.attempts, scene.verified) == ("", (), [])


def test_all_results_of_a_turn_go_together(scene: Scene) -> None:
    wrong = call("leer", ruta="no.py", desde=1)
    provider = ScriptedProvider([says("", call("listar", patron="**"), wrong), says("nada")])
    scene.solve(provider)
    results = provider.requests[1].messages[-1]
    assert isinstance(results, ToolResults)
    assert [(r.call_id, r.failed) for r in results.results] == [
        ("id-listar", False),
        ("id-leer", True),
    ]
    assert all(isinstance(result, ToolResult) for result in results.results)


def test_earlier_failures_are_reported_to_the_agent(scene: Scene) -> None:
    provider = ScriptedProvider([says("nada")])
    scene.solve(provider, baseline=ran(1, "red"))
    issue, files, failed = external(provider)
    assert (issue, failed) == ("La suma resta\n\nsuma(2, 1) da 1", "FAILED red\n")
    assert files.splitlines() == sorted(FILES)


def test_large_repo_is_summarized_by_folder(tmp_path: Path, scene: Scene) -> None:
    files = {f"src/m{number}.py": "" for number in range(300)} | {"LEEME": "x"}
    (tmp_path / "grande").mkdir()
    scene.draft = Draft(make_bare(tmp_path / "grande", files), "HEAD")
    provider = ScriptedProvider([says("nada")])
    scene.solve(provider)
    assert external(provider)[1] == "LEEME\nsrc/ (300 archivos)"
    first = provider.requests[0].messages[0]
    assert isinstance(first, UserMessage)
    assert "El repo tiene 301 archivos. En la raíz hay:" in first.parts


def test_agent_knows_whether_the_repo_has_tests(tmp_path: Path, scene: Scene) -> None:
    def request(draft: Draft) -> tuple[object, ...]:
        scene.draft = draft
        provider = ScriptedProvider([says("nada")])
        scene.solve(provider)
        first = provider.requests[0].messages[0]
        assert isinstance(first, UserMessage)
        return first.parts

    assert "El repo no tiene tests. La verificación corre `pytest`." in request(scene.draft)
    (tmp_path / "con_tests").mkdir()
    tested = Draft(make_bare(tmp_path / "con_tests", {"a.py": "", "tests/test_a.py": ""}), "HEAD")
    assert "Los tests se corren con `pytest`." in request(tested)


def test_step_limit_keeps_the_work_done(scene: Scene) -> None:
    look = says("", call("listar", patron="**"))
    provider = ScriptedProvider([edit("a - b", "a + b"), look, look])
    outcome = scene.solve(provider, CoderPolicy(max_steps=2))
    assert outcome.status is Status.INTERRUPTED
    assert "límite de 2 pasos" in outcome.detail
    assert "a + b" in outcome.diff
    assert len(provider.requests) == 2


def test_stop_is_checked_before_every_call(scene: Scene) -> None:
    checks = iter([None, FraguaError("Fragua está detenida")])

    def check() -> None:
        if error := next(checks):
            raise error

    provider = ScriptedProvider([edit("a - b", "a + b"), says("listo")])
    outcome = scene.solve(provider, check_allowed=check)
    assert (outcome.status, outcome.detail) == (Status.INTERRUPTED, "Fragua está detenida")
    assert len(provider.requests) == 1


# --- Recorrido completo, con Docker y un modelo simulado


def test_proposal_from_start_to_finish(scene: Scene, image: str, tmp_path: Path) -> None:
    test = (
        "import unittest\nfrom app import suma\n\n\nclass T(unittest.TestCase):\n"
        "    def test_ajeno(self):\n        self.fail()\n"
        "    def test_cero(self):\n        self.assertEqual(suma(3, 0), 3)\n"
        "    def test_suma(self):\n        self.assertEqual(suma(2, 1), {})\n"
    )
    folder = tmp_path / "tienda"
    folder.mkdir()
    bare = make_bare(folder, {"app.py": FILES["app.py"], "test_app.py": test.format(3)})
    provider = ScriptedProvider(
        [
            # Arreglar la copia con un comando no cambia la propuesta.
            says("", call("ejecutar", comando="sed -i 's/self.fail()/pass/' test_app.py; id -u")),
            edit("a - b", "a * b"),
            says("primer intento"),
            edit("a * b", "a + b"),
            says("", call("ejecutar", comando="python -m unittest 2>&1 | tail -1; cat app.py")),
            says("segundo intento"),
        ]
    )
    notes: list[str] = []
    outcome = propose(
        scene.run,
        Coder(scene.router(provider), CoderPolicy(), lambda: None),
        Project("python", bare, "HEAD", "tienda"),
        replace(TASK, test_command="python -m unittest"),
        ALL,
        notes.append,
    )
    assert outcome.status is Status.SOLVED, outcome
    assert [a.verification.result for a in outcome.attempts] == ["failed", "no_new_failures"]
    assert "test_app.py" not in outcome.diff
    seen = provider.requests[-1].messages[-1]
    assert isinstance(seen, ToolResults)
    assert "OK" in seen.results[0].output.text
    assert "a + b" in seen.results[0].output.text
    assert len(notes) == 4


CHECK = (
    "import unittest\nfrom app import suma\n\n\nclass T(unittest.TestCase):\n"
    "    def test_a(self):\n        self.assertEqual({}, {})\n"
)


@pytest.mark.parametrize(
    ("files", "command", "new_test", "expected"),
    [
        # Un test que pide el resultado correcto falla con el código original.
        (
            {"test_viejo.py": CHECK.format("suma(3, 0)", 3)},
            "python -m unittest",
            "suma(2, 1)",
            NewTests.CATCH,
        ),
        # Uno que ya se cumplía antes no prueba el arreglo.
        (
            {"test_viejo.py": CHECK.format("suma(3, 0)", 3)},
            "python -m unittest",
            "suma(5, 0)",
            NewTests.MISS,
        ),
        ({}, "python -m compileall -q .", None, NewTests.NONE),
    ],
)
def test_new_tests_are_run_without_the_fix(
    scene: Scene,
    sink: MemoryTraceSink,
    image: str,
    tmp_path: Path,
    files: dict[str, str],
    command: str,
    new_test: str | None,
    expected: NewTests,
) -> None:
    folder = tmp_path / "tienda"
    folder.mkdir()
    bare = make_bare(folder, {"app.py": FILES["app.py"], **files})
    replies: list[Reply | ModelError] = [edit("a - b", "a + b")]
    if new_test:
        test = CHECK.format(new_test, 3 if "2, 1" in new_test else 5)
        replies.append(says("", call("crear", ruta="test_nuevo.py", contenido=test)))
    replies.append(says("listo"))
    provider = ScriptedProvider(replies)
    outcome = propose(
        scene.run,
        Coder(scene.router(provider), CoderPolicy(), lambda: None),
        Project("python", bare, "HEAD", "tienda"),
        replace(TASK, test_command=command),
        ALL,
        lambda _: None,
    )
    assert outcome.status is Status.SOLVED, outcome
    assert outcome.new_tests is expected
    # Con tests habría que medir, pero el perfil todavía no sabe: queda dicho.
    assert outcome.coverage == (PENDING if files else None)
    (checked,) = [e for e in sink.events if e.event == "new_tests_checked"]
    assert checked.data["result"] == expected.value
    without = [e for e in sink.events if e.event == "repo_without_tests"]
    assert bool(without) is (not files)


@pytest.mark.parametrize(
    ("without", "expected"),
    [
        (ran(1, "test_nuevo"), NewTests.CATCH),
        (ran(0), NewTests.MISS),
        (ran(None), NewTests.UNKNOWN),
        (CommandResult(127, "sh: 1: pytest: not found", False), NewTests.UNKNOWN),
    ],
)
def test_result_of_running_new_tests_without_the_fix(
    without: CommandResult, expected: NewTests
) -> None:
    assert _without_fix(ran(0), without) is expected


def test_role_without_tools_cannot_start(scene: Scene, source: Path) -> None:
    coder = Coder(scene.router(ScriptedProvider([])), CoderPolicy(), lambda: None)
    project = Project("python", source, "HEAD", "r")
    with pytest.raises(FraguaError, match="no tiene herramientas"):
        propose(scene.run, coder, project, TASK, (), lambda _: None)


def test_a_correction_starts_from_the_previous_proposal(draft: Draft, source: Path) -> None:
    draft.replace("app.py", "a - b", "a + b")
    draft.create("nuevo.py", "x = 1\n")
    previous = draft.tree
    again = Draft(source, "HEAD", previous)
    assert (again.base, again.tree) == (draft.base, previous)
    assert "a + b" in again.read("app.py")
    assert "+    return a + b" in again.diff()
    # El sandbox tiene la versión original: recibe la propuesta antes del primer comando.
    runner = FakeRunner()
    Workbench(again, runner).execute("pytest")
    assert runner.log == [("load", "app.py", "nuevo.py"), ("run", "pytest")]


@pytest.mark.parametrize(
    ("previous", "origin", "says_"),
    [
        (Previous.CI, "log de la CI", "la CI del repo falló"),
        (Previous.CONFLICT, "cambio anterior", "ya no aplica sin conflictos"),
        (Previous.STALE, "verificación", "la verificación falla"),
    ],
)
def test_earlier_work_reaches_the_coder_as_external_text(
    scene: Scene, previous: Previous, origin: str, says_: str
) -> None:
    provider = ScriptedProvider([says("nada que cambiar")])
    coder = Coder(scene.router(provider), CoderPolicy(), lambda: None)
    task = replace(TASK, previous=previous, evidence="FAILED tests/test_a.py::test_x")
    box = Toolbox(Workbench(scene.draft, FakeRunner()), ALL)
    coder.solve(scene.run, task, box, ran(0), lambda tree: PASSED)
    first = provider.requests[0].messages[0]
    assert isinstance(first, UserMessage)
    external = [p for p in first.parts if isinstance(p, Untrusted) and p.origin == origin]
    assert [p.text for p in external] == ["FAILED tests/test_a.py::test_x"]
    assert any(says_ in p for p in first.parts if isinstance(p, str))


def test_a_paused_coder_is_told_to_continue(scene: Scene) -> None:
    provider = ScriptedProvider([says("nada que cambiar")])
    coder = Coder(scene.router(provider), CoderPolicy(), lambda: None)
    box = Toolbox(Workbench(scene.draft, FakeRunner()), ALL)
    coder.solve(scene.run, replace(TASK, previous=Previous.PAUSED), box, ran(0), lambda t: PASSED)
    first = provider.requests[0].messages[0]
    assert isinstance(first, UserMessage)
    assert any("seguí desde ahí" in p for p in first.parts if isinstance(p, str))
    assert not [p for p in first.parts if isinstance(p, Untrusted) and "anterior" in p.origin]


def test_a_new_request_talks_about_no_earlier_work(scene: Scene) -> None:
    provider = ScriptedProvider([says("nada que cambiar")])
    coder = Coder(scene.router(provider), CoderPolicy(), lambda: None)
    box = Toolbox(Workbench(scene.draft, FakeRunner()), ALL)
    coder.solve(scene.run, TASK, box, ran(0), lambda tree: PASSED)
    first = provider.requests[0].messages[0]
    assert isinstance(first, UserMessage)
    texts = " ".join(p for p in first.parts if isinstance(p, str))
    assert "Ya hiciste" not in texts
    assert "Ya empezaste" not in texts
    assert (TASK.previous, TASK.evidence) == (None, "")


class StoppedRunner(FakeRunner):
    """Un comando que se corta con Ctrl+C."""

    def run(
        self, command: str, timeout: float, environment: Mapping[str, str] | None = None
    ) -> CommandResult:
        raise KeyboardInterrupt


def cancelled_in_model() -> ModelInterrupted:
    error = ModelInterrupted("cancelaste la llamada al modelo")
    error.__cause__ = KeyboardInterrupt()
    return error


@pytest.mark.scenario("CHK-001-S1")
@pytest.mark.parametrize("where", ["modelo", "comando"])
def test_ctrl_c_keeps_the_unfinished_change(scene: Scene, where: str) -> None:
    replies: list[Reply | ModelError] = [edit("a - b", "a + b")]
    if where == "modelo":
        runner = FakeRunner()
        replies.append(cancelled_in_model())
    else:
        runner = StoppedRunner()
        replies.append(says("", call("ejecutar", comando="pytest")))
    coder = Coder(scene.router(ScriptedProvider(replies)), CoderPolicy(), lambda: None)
    box = Toolbox(Workbench(scene.draft, runner), ALL)
    outcome = coder.solve(scene.run, TASK, box, ran(0), lambda tree: PASSED)
    assert outcome.status is Status.INTERRUPTED
    assert isinstance(outcome.error, Cancelled)
    assert outcome.tree == scene.draft.tree != scene.draft.base
    assert "+    return a + b" in outcome.diff


def test_other_interruptions_are_not_a_cancellation(scene: Scene) -> None:
    provider = ScriptedProvider([ModelInterrupted("se cortó la conexión")])
    coder = Coder(scene.router(provider), CoderPolicy(), lambda: None)
    box = Toolbox(Workbench(scene.draft, FakeRunner()), ALL)
    outcome = coder.solve(scene.run, TASK, box, ran(0), lambda tree: PASSED)
    assert outcome.status is Status.INTERRUPTED
    assert not isinstance(outcome.error, Cancelled)
    assert outcome.tree == scene.draft.base


# --- Recorrido completo, sin Docker


@dataclass
class Workspaces:
    """Reemplaza los sandboxes: anota qué versión se abrió y corta donde se le pida."""

    opened: list[str] = field(default_factory=list[str])
    stop_on: int = 0
    """Número de sandbox (desde 1) en el que llega un Ctrl+C."""
    result: CommandResult = field(default_factory=lambda: ran(0))

    def __call__(self, stack: str, source: Path, version: str, *args: object) -> object:
        @contextmanager
        def workspace() -> Generator[FakeRunner]:
            self.opened.append(version)
            if len(self.opened) == self.stop_on:
                raise KeyboardInterrupt
            yield FakeRunner(self.result)

        return workspace()


@dataclass(frozen=True)
class WritesATest:
    """Un Coder que agrega un test y termina con la propuesta aceptada."""

    def solve(
        self, run: RunContext, task: Task, toolbox: Toolbox, baseline: CommandResult, verify: object
    ) -> Outcome:
        draft = toolbox.bench.draft
        draft.create("tests/test_nuevo.py", "def test_x():\n    assert True\n")
        attempt = Attempt("Listo", draft.tree, PASSED)
        return Outcome(Status.SOLVED, "Listo", draft.diff(), (), (attempt,), tree=draft.tree)


def test_ctrl_c_while_checking_the_new_tests_keeps_the_proposal(
    run: RunContext, plain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spaces = Workspaces(stop_on=2)
    monkeypatch.setattr(propose_module, "open_workspace", spaces)
    project = Project("python", plain, "HEAD", "r")
    coder = cast(Coder, WritesATest())
    outcome = propose(run, coder, project, TASK, ALL, lambda _: None)
    assert outcome.status is Status.INTERRUPTED
    assert isinstance(outcome.error, Cancelled)
    assert outcome.attempts[-1].tree == outcome.tree
    assert len(spaces.opened) == 2


@dataclass(frozen=True)
class ChangesTheCode:
    """Un Coder que arregla el código, agrega un test y termina con la propuesta aceptada."""

    def solve(
        self, run: RunContext, task: Task, toolbox: Toolbox, baseline: CommandResult, verify: object
    ) -> Outcome:
        draft = toolbox.bench.draft
        draft.replace("app.py", "a - b", "a + b")
        draft.create("tests/test_nuevo.py", "def test_x():\n    assert True\n")
        attempt = Attempt("Listo", draft.tree, PASSED)
        return Outcome(Status.SOLVED, "Listo", draft.diff(), (), (attempt,), tree=draft.tree)


PENDING = Unmeasured("Todavía no se mide la cobertura en python", supported=False)


def test_a_profile_that_cannot_measure_opens_no_sandbox(
    run: RunContext, plain: Path, sink: MemoryTraceSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    spaces = Workspaces()
    monkeypatch.setattr(propose_module, "open_workspace", spaces)
    project = Project("python", plain, "HEAD", "r")
    notes: list[str] = []
    outcome = propose(run, cast(Coder, ChangesTheCode()), project, TASK, ALL, notes.append)
    assert outcome.coverage == PENDING
    assert len(spaces.opened) == 2
    assert "Midiendo qué líneas cambiadas corren los tests…" not in notes
    assert not [e for e in sink.events if e.event == "coverage_measured"]


def test_the_changed_lines_are_measured_in_another_clean_sandbox(
    run: RunContext,
    plain: Path,
    sink: MemoryTraceSink,
    monkeypatch: pytest.MonkeyPatch,
    measurable: str,
) -> None:
    spaces = Workspaces()
    monkeypatch.setattr(propose_module, "open_workspace", spaces)
    project = Project(measurable, plain, "HEAD", "r")
    notes: list[str] = []
    outcome = propose(run, cast(Coder, ChangesTheCode()), project, TASK, ALL, notes.append)
    assert outcome.status is Status.SOLVED
    # El sandbox falso no imprime un informe: queda sin medir, con el motivo.
    assert outcome.coverage == Unmeasured("no se pudo leer el resultado de la medición")
    assert spaces.opened[-1] == outcome.attempts[-1].tree
    assert len(spaces.opened) == 3
    assert notes[-1] == "Midiendo qué líneas cambiadas corren los tests…"
    (measured,) = [e for e in sink.events if e.event == "coverage_measured"]
    assert measured.data == {"measured": False}


def test_ctrl_c_while_measuring_keeps_the_proposal(
    run: RunContext, plain: Path, monkeypatch: pytest.MonkeyPatch, measurable: str
) -> None:
    spaces = Workspaces(stop_on=3)
    monkeypatch.setattr(propose_module, "open_workspace", spaces)
    project = Project(measurable, plain, "HEAD", "r")
    outcome = propose(run, cast(Coder, ChangesTheCode()), project, TASK, ALL, lambda _: None)
    assert outcome.status is Status.INTERRUPTED
    assert isinstance(outcome.error, Cancelled)
    assert outcome.new_tests is not None


def test_an_accepted_proposal_on_the_base_is_also_measured(
    run: RunContext, plain: Path, monkeypatch: pytest.MonkeyPatch, measurable: str
) -> None:
    draft = Draft(plain, "HEAD")
    draft.replace("app.py", "a - b", "a + b")
    draft.create("tests/test_nuevo.py", "def test_x():\n    assert True\n")
    spaces = Workspaces()
    monkeypatch.setattr(propose_module, "open_workspace", spaces)
    notes: list[str] = []
    verification = check(
        run, Project(measurable, plain, "HEAD", "r"), "pytest", draft.tree, notes.append
    )
    assert verification.accepted
    assert verification.coverage == Unmeasured("no se pudo leer el resultado de la medición")
    assert notes[-1] == "Midiendo qué líneas cambiadas corren los tests…"
    assert spaces.opened == ["HEAD", draft.tree, draft.tree]


@pytest.mark.parametrize(("code", "accepted"), [(0, True), (1, False)])
def test_a_proposal_is_checked_on_the_base_without_the_model(
    run: RunContext, plain: Path, monkeypatch: pytest.MonkeyPatch, code: int, accepted: bool
) -> None:
    tree = git(plain, "rev-parse", "HEAD^{tree}").strip()
    project = Project("python", plain, "HEAD", "r")
    baseline = Workspaces()
    # La base pasa; la propuesta, según el caso.
    results = iter([ran(0), ran(code, *(("tests/test_a.py::test_x",) if code else ()))])

    def opened(stack: str, src: Path, version: str, *args: object) -> object:
        @contextmanager
        def workspace() -> Generator[FakeRunner]:
            baseline.opened.append(version)
            yield FakeRunner(next(results))

        return workspace()

    monkeypatch.setattr(propose_module, "open_workspace", opened)
    notes: list[str] = []
    verification = check(run, project, "pytest", tree, notes.append)
    assert verification.accepted is accepted
    assert baseline.opened == ["HEAD", tree]
    assert notes == [
        "Corriendo los tests de la versión actual…",
        "Verificando la propuesta en un entorno limpio…",
    ]
