import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua.cli import main as cli
from fragua.config.models import Stack
from fragua.connect import register
from fragua.dependencies import REGISTRIES, InstallPlan, plan_install
from fragua.egress_proxy import Proxy, destination
from fragua.errors import FraguaError
from fragua.github import RepoInfo
from fragua.gitio import git
from fragua.home import Home
from fragua.sandbox import SandboxError, open_sandbox
from fragua.scaffold import create_config
from fragua.workspace import InstallError, open_egress, open_workspace
from tests.conftest import commit_all, init_repo
from tests.helpers import replace_in

PYPROJECT = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
[project]
name = "tienda"
version = "1.0"
dependencies = ["six==1.17.0"]
[tool.hatch.build.targets.wheel]
packages = ["tienda"]
"""


@dataclass(frozen=True)
class Files:
    files: Mapping[str, str]

    def paths(self) -> frozenset[str]:
        return frozenset(self.files)

    def read(self, path: str) -> str:
        return self.files[path]


def plan(stack: Stack, files: Mapping[str, str]) -> InstallPlan:
    return plan_install(stack, Files(files), "python -m pytest")


def make_bare(tmp_path: Path, files: Mapping[str, str], target: Path | None = None) -> Path:
    work = tmp_path / "trabajo"
    init_repo(work)
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content, encoding="utf-8", newline="\n")
    commit_all(work)
    bare = target or tmp_path / "source.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return bare


# --- Proxy


def test_destination_of_each_kind_of_request() -> None:
    assert destination("CONNECT PyPI.org:443 HTTP/1.1") == ("CONNECT", "pypi.org:443")
    assert destination("GET http://example.com/x HTTP/1.1") == ("GET", "example.com:80")


async def _ask(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    writer.write_eof()
    answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return answer


def test_proxy_only_reaches_allowed_destinations() -> None:
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"eco:" + await reader.read(100))
        await writer.drain()
        writer.close()

    async def scenario() -> tuple[list[bytes], list[str]]:
        blocked: list[str] = []
        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        target = f"127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
        proxy = Proxy(frozenset({target}), blocked.append)
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        requests = [
            f"CONNECT {target} HTTP/1.1\r\n\r\nhola".encode(),
            b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
            b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
            f"GET http://{target}/ HTTP/1.1\r\n\r\n".encode(),
            b"basura\r\n\r\n",
        ]
        answers = [await _ask(port, request) for request in requests]
        server.close()
        upstream.close()
        return answers, [item.replace(target, "permitido") for item in blocked]

    answers, blocked = asyncio.run(scenario())
    assert answers[0].startswith(b"HTTP/1.1 200")
    assert answers[0].endswith(b"eco:hola")
    assert all(answer.startswith(b"HTTP/1.1 403") for answer in answers[1:4])
    assert answers[4] == b""
    assert blocked == ["example.com:443", "permitido"]


# --- Plan de instalación


def test_repo_code_is_never_part_of_the_download_step() -> None:
    code = {"setup.py": "", "conftest.py": "", "src/a.py": "", "scripts/x.sh": ""}
    python = plan(Stack.PYTHON, {**code, "pyproject.toml": PYPROJECT, "requirements.txt": ""})
    assert python.manifests == ("pyproject.toml", "requirements.txt")
    node = {".pnpmfile.cjs": "", ".yarn/releases/yarn.cjs": "", "node_modules/a/package.json": "{}"}
    assert plan(Stack.NODE, {**code, **node, "package.json": "{}"}).manifests == ("package.json",)


def test_uv_lock_includes_test_groups_and_workspace_members() -> None:
    root = "[dependency-groups]\ntests = []\ndocs = []\n[project.optional-dependencies]\ndev = []\n"
    member = '[build-system]\nrequires = ["flit_core<4"]\n'
    files = {"pyproject.toml": root, "uv.lock": "", "lib/pyproject.toml": member}
    found = plan(Stack.PYTHON, {**files, "tests/malo/pyproject.toml": "a = 1\na = 2\n"})
    download, sync = found.online[-1], found.offline[0]
    assert "--extra dev --group tests" in download
    assert "docs" not in download
    assert "--no-build --no-install-project --no-install-workspace" in download
    assert "--no-build" not in sync
    assert any("'flit_core<4'" in command for command in found.online)


def test_fragua_tools_cannot_be_replaced_by_the_repo() -> None:
    for lock in ("uv.lock", "poetry.lock", "README.md"):
        found = plan(Stack.PYTHON, {"pyproject.toml": PYPROJECT, lock: ""})
        for command in (*found.online, *found.offline):
            assert not command.startswith(("uv ", "poetry ")), command


def test_declared_dependencies_without_a_lockfile() -> None:
    cfg = "[options]\ninstall_requires =\n  six>=1\n  -e .\n[options.extras_require]\ntest = mock\n"
    files = {
        "pyproject.toml": '[project]\ndynamic = ["dependencies"]\n[dependency-groups]\ntest = []\n',
        "setup.cfg": cfg,
        "requirements-dev.txt": "",
        "docs/requirements.txt": "",
        "requirements/tests.txt": "",
    }
    install = plan(Stack.PYTHON, files).online[-1]
    assert "-r pyproject.toml" not in install
    assert install.endswith(
        "--only-binary :all: --group test 'six>=1' mock "
        "-r requirements-dev.txt -r requirements/tests.txt pytest"
    )


def test_poetry_does_not_load_plugins() -> None:
    files = {"pyproject.toml": "[tool.poetry]\npackage-mode = false\n", "poetry.lock": ""}
    found = plan(Stack.PYTHON, files)
    assert "--no-plugins install --no-root" in found.online[-1]
    assert not any("--editable" in command for command in found.offline)


def test_values_from_the_repo_cannot_add_commands() -> None:
    evil = '[build-system]\nrequires = ["a; touch /tmp/x", "--index-url=http://malo"]\n'
    commands = " ".join(plan(Stack.PYTHON, {"pyproject.toml": evil}).online)
    assert "'a; touch /tmp/x'" in commands
    assert "malo" not in commands


@pytest.mark.parametrize(
    ("lockfile", "manager", "expected"),
    [
        ("package-lock.json", "", "npm ci --ignore-scripts"),
        ("pnpm-lock.yaml", "", "--ignore-scripts --ignore-pnpmfile"),
        ("yarn.lock", "yarn@1.22.22", "--frozen-lockfile --ignore-scripts"),
        ("yarn.lock", "yarn@4.6.0", "YARN_ENABLE_SCRIPTS=false YARN_IGNORE_PATH=1"),
        ("README.md", "", "npm install --ignore-scripts"),
    ],
)
def test_node_installs_never_run_scripts(lockfile: str, manager: str, expected: str) -> None:
    files = {"package.json": json.dumps({"packageManager": manager}), lockfile: ""}
    assert expected in plan(Stack.NODE, files).online[0]


def test_unusable_manifests_are_explained() -> None:
    cases: list[tuple[Stack, dict[str, str], str]] = [
        (Stack.PYTHON, {"pyproject.toml": "a = "}, r"pyproject\.toml"),
        (Stack.PYTHON, {"setup.cfg": "a"}, r"setup\.cfg"),
        (Stack.NODE, {"package.json": "{}", "yarn.lock": "", ".yarnrc.yml": ""}, "packageManager"),
    ]
    for stack, files, message in cases:
        with pytest.raises(FraguaError, match=message):
            plan(stack, files)


# --- Con Docker real


def test_download_step_only_reaches_the_registry(image: str) -> None:
    code = (
        "import socket, urllib.request\n"
        "def tries(name, action):\n"
        "    try:\n"
        "        action()\n"
        "        print(name, 'llega')\n"
        "    except Exception:\n"
        "        print(name, 'no llega')\n"
        "tries('directo', lambda: socket.create_connection(('1.1.1.1', 443), 5))\n"
        "tries('nombre', lambda: socket.getaddrinfo('example.com', 443))\n"
        "tries('otro', lambda: urllib.request.urlopen('https://example.com', timeout=20))\n"
        "tries('registro', lambda: urllib.request.urlopen('https://pypi.org/simple/six/'))\n"
    )
    command = f"/usr/local/bin/python - <<'E'\n{code}E"
    with (
        open_egress(REGISTRIES[Stack.PYTHON], 300) as egress,
        open_sandbox(image, network=egress.network) as sandbox,
    ):
        result = sandbox.run(command, 90, egress.environment())
        assert result.output.splitlines() == [
            "directo no llega",
            "nombre no llega",
            "otro no llega",
            "registro llega",
        ]
        assert egress.blocked() == ("example.com:443",)
        with pytest.raises(SandboxError, match="aislado"):
            sandbox.disconnect("red-que-no-es")
        sandbox.disconnect(egress.network)
        after = sandbox.run(command, 90, egress.environment()).output
    assert "registro no llega" in after


@pytest.mark.scenario("SBX-004-S1")
@pytest.mark.scenario("SUP-004-S1")
def test_package_from_another_host_is_blocked_and_reported(image: str, tmp_path: Path) -> None:
    bare = make_bare(
        tmp_path, {"requirements.txt": "malo @ https://example.com/malo-1.0-py3-none-any.whl\n"}
    )
    blocked: list[str] = []
    with (
        pytest.raises(InstallError, match=r"Destinos bloqueados: example\.com:443"),
        open_workspace(Stack.PYTHON, bare, "HEAD", "pytest", blocked.append),
    ):
        pass
    assert blocked == ["example.com:443"]


@pytest.mark.scenario("SUP-002-S1")
def test_install_scripts_do_not_run(image: str, tmp_path: Path) -> None:
    def scripts(name: str) -> dict[str, str]:
        return {"postinstall": f"touch /deps/{name}", "install": f"touch /deps/{name}"}

    root = {
        "name": "raiz",
        "scripts": scripts("raiz"),
        "dependencies": {"is-number": "7.0.0", "local": "file:local"},
    }
    local = {"name": "local", "version": "1.0.0", "scripts": scripts("local")}
    bare = make_bare(
        tmp_path, {"package.json": json.dumps(root), "local/package.json": json.dumps(local)}
    )
    with open_workspace(Stack.NODE, bare, "HEAD", "npm test", print) as sandbox:
        result = sandbox.run("node -p \"require('is-number')(5)\"; ls /deps", 60)
    assert result.output.split()[0] == "true"
    assert "raiz" not in result.output
    assert "local" not in result.output


@pytest.fixture
def connected(home: Home, tmp_path: Path) -> Home:
    create_config(home.config)
    info = RepoInfo(full_name="org/tienda", default_branch="main", private=False, archived=False)
    register(home, info, Stack.PYTHON, "python -m pytest -q")
    test = (
        "import pathlib, socket, six, tienda, pytest\n"
        "def test_ok():\n"
        "    assert tienda.PRECIO == 5\n"
        "    assert pathlib.Path.cwd().name == 'tienda'\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('pypi.org', 443), 5)\n"
    )
    files = {
        "pyproject.toml": PYPROJECT,
        "requirements.txt": "-e .[dev]\nidna==3.10\n",
        "tienda/__init__.py": "PRECIO = 5\n",
        "tests/test_tienda.py": test,
    }
    make_bare(tmp_path, files, home.source_of("org/tienda"))
    return home


@pytest.mark.scenario("VER-001-S2")
def test_tests_of_a_connected_repo_run_isolated(image: str, connected: Home) -> None:
    result = CliRunner().invoke(cli.app, ["test", "org/tienda"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "1 passed" in result.output
    assert "Los tests pasan." in result.output
    (trace,) = (connected.state / "traces").glob("*/org__tienda/*.jsonl")
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert [(e["event"], e["data"]["exit_code"]) for e in events] == [("tests_finished", 0)]


def test_failing_tests_and_missing_copy_are_errors(image: str, connected: Home) -> None:
    repos = connected.config / "repos.yaml"
    text = repos.read_text(encoding="utf-8")
    repos.write_text(text.replace("python -m pytest -q", "exit 3"), encoding="utf-8")
    commit_all(connected.config)
    failed = CliRunner().invoke(cli.app, ["test", "org/tienda"])
    assert "código 3" in str(failed.exception)
    replace_in(repos, "exit 3", "noexiste")
    commit_all(connected.config)
    absent = CliRunner().invoke(cli.app, ["test", "org/tienda"])
    assert "`noexiste` no puede arrancar" in str(absent.exception)
    connected.source_of("org/tienda").rename(connected.root / "movido")
    missing = CliRunner().invoke(cli.app, ["test", "org/tienda"])
    assert "fragua connect org/tienda" in str(missing.exception)
