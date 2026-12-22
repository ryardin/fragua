import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from fragua.app.credentials import save as save_credentials
from fragua.cli import main as cli
from fragua.config.loader import load_pinned
from fragua.config.models import Mode
from fragua.connect import RepoSource, prepare, register
from fragua.errors import FraguaError
from fragua.github import (
    GitHubError,
    HttpGitHub,
    RepoInfo,
    RepoOwner,
    clone_url,
    git_credentials,
    parse_repo_name,
)
from fragua.gitio import git
from fragua.home import Home
from fragua.scaffold import create_config
from fragua.stacks import Detection, detect, has_tests
from tests.conftest import commit_all, init_repo
from tests.helpers import replace_in
from tests.test_app import FakeApi, ready_api
from tests.test_app import credentials as app_credentials

TOKEN = "github_pat_de_prueba"


@dataclass(frozen=True)
class MemoryFiles:
    files: Mapping[str, str]

    def paths(self) -> frozenset[str]:
        return frozenset(self.files)

    def read(self, path: str) -> str:
        return self.files[path]


@dataclass(frozen=True)
class FakeGitHub:
    info: RepoInfo

    def repo(self, name: str) -> RepoInfo:
        return self.info


def make_info(archived: bool = False) -> RepoInfo:
    return RepoInfo(full_name="Org/Tienda", default_branch="main", private=False, archived=archived)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """Repo de un cliente, con un hook y un test que delatarían cualquier ejecución."""
    root = tmp_path / "remoto"
    init_repo(root)
    (root / "pyproject.toml").write_text('dependencies = ["pytest"]\n', encoding="utf-8")
    (root / "conftest.py").write_text("raise SystemExit('se ejecutó')\n", encoding="utf-8")
    commit_all(root)
    return root


@pytest.fixture
def source(remote: Path) -> RepoSource:
    return RepoSource(lambda name: str(remote), git_credentials(None))


@pytest.fixture
def ready(home: Home) -> Home:
    create_config(home.config)
    return home


@pytest.mark.scenario("CON-001-S1")
def test_connected_repo_lives_in_the_user_folder(
    ready: Home, remote: Path, source: RepoSource
) -> None:
    candidate = prepare("org/tienda", ready, FakeGitHub(make_info()), source)
    entry = register(ready, candidate.info, "python", "python -m pytest")
    assert candidate.path == ready.root / "repos" / "org__tienda" / "source.git"
    head = git(remote, "rev-parse", "HEAD")
    assert git(candidate.path, "rev-parse", "HEAD") == head
    assert (entry.name, entry.mode, entry.base_branch) == (
        "Org/Tienda",
        Mode.PROPOSALS_ONLY,
        "main",
    )
    assert load_pinned(ready.config).config.repo("org/tienda") == entry
    assert not git(remote, "status", "--porcelain")


@pytest.mark.scenario("CON-001-S2")
def test_reconnecting_updates_the_copy_and_keeps_user_settings(
    ready: Home, remote: Path, source: RepoSource
) -> None:
    github = FakeGitHub(make_info())
    register(ready, prepare("org/tienda", ready, github, source).info, "python", "viejo")
    repos = ready.config / "repos.yaml"
    with repos.open("a", encoding="utf-8") as handle:
        handle.write("    daily_budget_usd: 7 # mi límite\n")
    with pytest.raises(FraguaError, match="sin commitear"):
        register(ready, make_info(), "python", "nuevo")
    commit_all(ready.config)

    (remote / "nuevo.txt").write_text("x", encoding="utf-8")
    head = commit_all(remote)
    candidate = prepare("org/tienda", ready, github, source)
    entry = register(ready, candidate.info, "python", "nuevo")
    assert git(candidate.path, "rev-parse", "HEAD").strip() == head
    assert [path.name for path in candidate.path.parent.iterdir()] == ["source.git"]
    assert (entry.test_command, entry.daily_budget_usd) == ("nuevo", 7)
    assert "# mi límite" in repos.read_text("utf-8")
    assert len(load_pinned(ready.config).config.repos.repos) == 1


def test_second_repo_is_added_and_comments_survive(ready: Home) -> None:
    register(ready, make_info(), "python", "a")
    other = make_info().model_copy(update={"full_name": "org/otro"})
    register(ready, other, "node", "npm test")
    config = load_pinned(ready.config).config
    assert [repo.name for repo in config.repos.repos] == ["Org/Tienda", "org/otro"]
    assert "solo-propuestas" in (ready.config / "repos.yaml").read_text("utf-8")
    before = git(ready.config, "rev-parse", "HEAD")
    register(ready, other, "node", "npm test")
    assert git(ready.config, "rev-parse", "HEAD") == before


def test_register_only_saves_its_own_file(ready: Home) -> None:
    replace_in(ready.config / "modes.yaml", "drill_max_age_days: 31", "drill_max_age_days: 15")
    register(ready, make_info(), "python", "a")
    assert load_pinned(ready.config).config.modes.drill_max_age_days == 31
    assert "modes.yaml" in git(ready.config, "status", "--porcelain")


def test_failed_registration_restores_the_file(ready: Home) -> None:
    before = (ready.config / "repos.yaml").read_bytes()
    with pytest.raises(FraguaError):
        register(ready, make_info(), "python", "")
    assert (ready.config / "repos.yaml").read_bytes() == before


@pytest.mark.scenario("CON-002-S1")
def test_failed_download_keeps_the_previous_copy(
    ready: Home, source: RepoSource, tmp_path: Path
) -> None:
    github = FakeGitHub(make_info())
    path = prepare("org/tienda", ready, github, source).path
    broken = RepoSource(lambda name: str(tmp_path / "no-existe"), {})
    with pytest.raises(FraguaError, match="no se pudo bajar"):
        prepare("org/tienda", ready, github, broken)
    assert git(path, "rev-parse", "HEAD")
    assert [item.name for item in path.parent.iterdir()] == ["source.git"]


def test_archived_repo_is_refused(ready: Home, source: RepoSource) -> None:
    with pytest.raises(FraguaError, match="archivado"):
        prepare("org/tienda", ready, FakeGitHub(make_info(archived=True)), source)
    assert not (ready.root / "repos").exists()


NODE = json.dumps({"scripts": {"test": "vitest"}})
EMPTY_NODE = json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}})


@pytest.mark.scenario("CON-003-S1")
@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pyproject.toml": '"pytest>=8"'}, ("python", "python -m pytest")),
        (
            {"pyproject.toml": "", "uv.lock": "", "tests/conftest.py": ""},
            ("python", "uv run python -m pytest"),
        ),
        (
            {"setup.py": "", "poetry.lock": "", "pytest.ini": ""},
            ("python", "poetry run python -m pytest"),
        ),
        (
            {"setup.py": "", "requirements/dev.txt": "pytest==8.0"},
            ("python", "python -m pytest"),
        ),
        ({"setup.py": "", "tests/test_a.py": ""}, ("python", "python -m unittest")),
        ({"setup.py": ""}, ("python", "python -m compileall -q .")),
        ({"package.json": NODE}, ("node", "npm test")),
        ({"package.json": NODE, "pnpm-lock.yaml": ""}, ("node", "pnpm test")),
        ({"package.json": NODE, "yarn.lock": ""}, ("node", "yarn test")),
        ({"package.json": EMPTY_NODE}, ("node", None)),
        ({"package.json": "{"}, ("node", None)),
        ({"package.json": "[]"}, ("node", None)),
        (
            {"package.json": NODE, "scripts/verify.sh": ""},
            ("node", "bash scripts/verify.sh"),
        ),
    ],
)
def test_detection(files: dict[str, str], expected: tuple[str, str | None]) -> None:
    (found,) = detect(MemoryFiles(files))
    assert (found.stack, found.test_command) == expected
    assert found.reason


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["tests/test_a.py"], True),
        (["test/a.py"], True),
        (["src/pkg/test_algo.py"], True),
        (["calc_test.py"], True),
        (["web/__tests__/a.js"], True),
        (["src/suma.test.ts"], True),
        (["src/suma.spec.mjs"], True),
        (["src/main.py", "README.md", "docs/test.md"], False),
        (["tests/datos.json"], False),
        (["src/testing.py", "src/contest.py", "latest/a.py"], False),
    ],
)
def test_repo_with_or_without_tests(paths: list[str], expected: bool) -> None:
    assert has_tests(paths) is expected


def test_detection_of_none_or_both_stacks() -> None:
    assert detect(MemoryFiles({"main.go": "", "sub/package.json": NODE})) == ()
    both = detect(MemoryFiles({"pyproject.toml": "", "package.json": NODE}))
    assert [found.stack for found in both] == ["python", "node"]


type Run = Callable[..., tuple[int, str]]


@pytest.fixture
def run(ready: Home, source: RepoSource, monkeypatch: pytest.MonkeyPatch) -> Run:
    """Ejecuta `fragua connect` con GitHub simulado."""

    def fake_prepare(name: str, home: Home, *_: object) -> object:
        return prepare(name, home, FakeGitHub(make_info()), source)

    monkeypatch.setattr(cli, "prepare", fake_prepare)

    def invoke(*args: str, answer: str | None = None) -> tuple[int, str]:
        result = CliRunner().invoke(cli.app, ["connect", "org/tienda", *args], input=answer)
        return result.exit_code, f"{result.output}{result.exception or ''}"

    return invoke


@pytest.mark.scenario("CON-003-S2")
def test_user_confirms_or_corrects_the_command(run: Run, ready: Home) -> None:
    code, output = run(answer="make test\n")
    assert code == 0, output
    assert "pytest en conftest.py" in output
    assert "No se modificó nada en GitHub" in output
    assert load_pinned(ready.config).config.repo("org/tienda").test_command == "make test"

    assert run("--yes")[0] == 0
    assert load_pinned(ready.config).config.repo("org/tienda").test_command == "python -m pytest"

    code, output = run("--stack", "node", "--yes")
    assert code != 0
    assert "--test-command" in output
    assert run("--stack", "node", "--test-command", "npm t")[0] == 0
    assert load_pinned(ready.config).config.repo("org/tienda").stack == "node"


@pytest.mark.parametrize("answer", ["y", "Sí", "NO", "ok"])
def test_a_confirmation_is_not_the_test_command(run: Run, ready: Home, answer: str) -> None:
    code, output = run(answer=f"{answer}\n")
    assert code != 0
    assert "no es un comando de tests" in output
    assert "Enter para usarlo" in output
    assert load_pinned(ready.config).config.repos.repos == ()
    assert run("--test-command", "make yes")[0] == 0


@pytest.mark.parametrize("given", ["answer", "option"])
def test_a_fragua_command_is_not_the_test_command(run: Run, ready: Home, given: str) -> None:
    pasted = "python -m uv run --frozen fragua test org/tienda"
    code, output = run(answer=f"{pasted}\n") if given == "answer" else run("--test-command", pasted)
    assert code != 0
    assert "es un comando de Fragua" in output
    assert load_pinned(ready.config).config.repos.repos == ()
    # Un proyecto puede llamarse parecido.
    assert run("--test-command", "pytest tests/fragua")[0] == 0


def test_unknown_stack_has_to_be_given(
    run: Run, ready: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(files: object) -> tuple[Detection, ...]:
        return ()

    monkeypatch.setattr("fragua.connect.detect", nothing)
    code, output = run("--yes")
    assert code != 0
    assert "--stack" in output
    assert load_pinned(ready.config).config.repos.repos == ()
    assert not list((ready.root / "repos").iterdir())

    assert run("--stack", "python", "--test-command", "x")[0] == 0
    assert run("--yes")[0] != 0  # ya estaba conectado: conserva su copia
    assert ready.source_of("org/tienda").is_dir()


def test_invalid_config_is_reported_before_downloading(run: Run, ready: Home) -> None:
    (ready.config / "repos.yaml").write_text("schema_version: 1\nrepos: [", encoding="utf-8")
    commit_all(ready.config)
    code, output = run("--yes")
    assert code != 0
    assert "repos.yaml" in output
    assert not (ready.root / "repos").exists()


def test_connect_needs_init(home: Home) -> None:
    result = CliRunner().invoke(cli.app, ["connect", "org/tienda"])
    assert "fragua init" in str(result.exception)
    assert not home.root.exists()


@pytest.mark.parametrize(
    "text",
    [
        "org/a",
        "https://github.com/org/a",
        "https://github.com/org/a.git",
        "git@github.com:org/a.git",
    ],
)
def test_repo_names(text: str) -> None:
    assert parse_repo_name(text) == "org/a"


@pytest.mark.parametrize("text", ["a", "org/..", "../a", "org/a/b", "https://otro.com/org/a", ""])
def test_invalid_repo_names(text: str) -> None:
    with pytest.raises(GitHubError):
        parse_repo_name(text)


def github(response: httpx.Response, token: str | None, seen: list[httpx.Request]) -> HttpGitHub:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return HttpGitHub(httpx.Client(transport=httpx.MockTransport(handle)), token)


@pytest.mark.scenario("CON-004-S1")
def test_reading_only_sends_get_requests() -> None:
    seen: list[httpx.Request] = []
    body = {**make_info().model_dump(), "extra": 1}
    assert github(httpx.Response(200, json=body), TOKEN, seen).repo("org/tienda") == make_info()
    assert github(httpx.Response(200, json=body), None, seen).repo("org/tienda")
    assert [request.method for request in seen] == ["GET", "GET"]
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in seen[1].headers


@pytest.mark.scenario("CON-004-S2")
@pytest.mark.parametrize(
    ("status", "headers", "token", "message"),
    [
        (404, {}, None, "FRAGUA_GITHUB_TOKEN"),
        (404, {}, TOKEN, "no tiene acceso"),
        (401, {}, TOKEN, "venció"),
        (403, {"x-ratelimit-remaining": "0"}, None, "límite"),
        (500, {}, None, "500"),
        (200, {}, None, "inesperada"),
    ],
)
def test_errors_explain_what_to_do(
    status: int, headers: dict[str, str], token: str | None, message: str
) -> None:
    response = httpx.Response(status, headers=headers, json={})
    with pytest.raises(GitHubError, match=message) as caught:
        github(response, token, []).repo("org/tienda")
    assert TOKEN not in str(caught.value)


def test_token_is_only_for_github_and_never_in_arguments(tmp_path: Path) -> None:
    init_repo(tmp_path / "r")
    env = git_credentials(TOKEN)
    assert TOKEN not in str(env)  # va codificado
    key = "http.extraHeader"
    args = ("config", "--get-urlmatch", key)
    assert "Basic" in git(tmp_path / "r", *args, clone_url("org/a"), env=env)
    with pytest.raises(FraguaError):
        git(tmp_path / "r", *args, "https://otro.com/org/a", env=env)


def app_api(**extra: object) -> FakeApi:
    api = ready_api(
        **{
            "GET /repos/org/tienda/branches/main": httpx.Response(200, json={"protected": False}),
            "GET /repos/org/tienda/rules/branches/main": httpx.Response(200, json=[]),
        }
    )
    for key, reply in extra.items():
        method, path = key.split(" ", 1)
        api.on(method, path, cast(httpx.Response, reply))
    return api


def test_connect_suggests_creating_the_app(run: Run) -> None:
    code, output = run("--yes")
    assert code == 0, output
    assert "creá tu App: fragua app create" in output


@pytest.mark.scenario("APP-004-S1")
def test_connect_explains_how_to_install_the_app(
    run: Run, ready: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_credentials(ready.secrets, app_credentials())
    api = FakeApi()
    monkeypatch.setattr(cli, "_http", api.client)
    code, output = run("--yes")
    assert code == 0, output
    assert "no está instalada en Org/Tienda" in output
    assert "https://github.com/apps/fragua-prueba/installations/new" in output
    assert load_pinned(ready.config).config.repo("org/tienda").mode == Mode.PROPOSALS_ONLY
    assert [request.method for request in api.seen] == ["GET"]


@pytest.mark.scenario("MRG-004-S1")
def test_connect_reports_the_branch_protections(
    run: Run, ready: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_credentials(ready.secrets, app_credentials())
    api = app_api()
    monkeypatch.setattr(cli, "_http", api.client)
    code, output = run("--yes")
    assert code == 0, output
    assert "La App fragua-prueba está instalada en Org/Tienda" in output
    assert "A la rama main le falta" in output
    assert api.calls()[-1] == "DELETE /installation/token"
    assert "ghs_" not in output


def test_connect_reports_missing_permissions_and_errors(
    run: Run, ready: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_credentials(ready.secrets, app_credentials())
    reduced = {"id": 7, "account": {"login": "org"}, "permissions": {"metadata": "read"}}
    api = app_api(**{"GET /repos/org/tienda/installation": httpx.Response(200, json=reduced)})
    monkeypatch.setattr(cli, "_http", api.client)
    code, output = run("--yes")
    assert code == 0, output
    assert "le faltan permisos" in output
    assert "contenido (escritura)" in output

    api = app_api(**{"GET /repos/org/tienda/rules/branches/main": httpx.Response(500)})
    monkeypatch.setattr(cli, "_http", api.client)
    code, output = run("--yes")
    assert code == 0, output
    assert "No se pudo revisar la App en Org/Tienda" in output
    assert api.calls()[-1] == "DELETE /installation/token"


def owned_by(login: str, kind: str) -> RepoInfo:
    return make_info().model_copy(update={"owner": RepoOwner(login=login, type=kind)})


def test_who_can_mark_issues(ready: Home, source: RepoSource) -> None:
    personal = owned_by("Ana", "User")
    assert register(ready, personal, "python", "pytest").allowed_users == ("Ana",)
    assert register(ready, personal, "python", "pytest", ("beto", "ANA")).allowed_users == (
        "Ana",
        "beto",
    )
    assert register(ready, personal, "python", "pytest").allowed_users == ("Ana", "beto")

    # Conectado antes de que existiera la lista: al reconectarlo queda su dueña.
    register(ready, make_info().model_copy(update={"full_name": "ana/viejo"}), "python", "pytest")
    old = owned_by("ana", "User").model_copy(update={"full_name": "ana/viejo"})
    assert register(ready, old, "python", "pytest").allowed_users == ("ana",)

    organization = owned_by("org", "Organization").model_copy(update={"full_name": "org/otro"})
    assert register(ready, organization, "python", "pytest").allowed_users == ()
    assert register(ready, organization, "python", "pytest", ("ana",)).allowed_users == ("ana",)


def test_connect_tells_who_can_mark_issues(run: Run) -> None:
    code, output = run("--yes")
    assert code == 0, output
    assert "Nadie puede marcar issues para Fragua todavía" in output
    code, output = run("--yes", "--allow", "@ana", "--allow", "beto")
    assert code == 0, output
    assert "Pueden marcar issues para Fragua: ana, beto" in output
    code, output = run("--yes", "--allow", "no válido")
    assert code != 0
    assert "no es un usuario de GitHub" in output
