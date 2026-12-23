import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest

from fragua import osv, stacks
from fragua.cli import main as cli
from fragua.config.loader import DirectoryTree, FraguaConfig, load_tree
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.home import Home, default_home
from fragua.sandbox import SandboxError, check_docker, ensure_image
from fragua.scaffold import TEMPLATES
from fragua.stacks import CoverageTool, python
from tests.fakes import FakeClock, MemoryTraceSink

TEMPLATE = TEMPLATES / "fragua-config"
REPOS = """\
schema_version: 1
repos:
  - { name: org/a, stack: python, mode: normal }
  - { name: org/b, stack: python }
"""


# Precios fijos: los tests de gasto no dependen de los modelos que traiga la plantilla.
ROUTING = """\
schema_version: 1
models:
  example-coder: { provider: example, input_usd_per_mtok: 3, output_usd_per_mtok: 15 }
  example-reviewer: { provider: example, input_usd_per_mtok: 5, output_usd_per_mtok: 25 }
roles:
  coder: { model: example-coder }
  reviewer: { model: example-reviewer }
"""


def commit_all(repo: Path, message: str = "cambio") -> str:
    git(repo, "add", "-A")
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    git(repo, *identity, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "core.autocrlf", "false")


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    """Ningún test toca la carpeta real del usuario."""
    monkeypatch.setenv("FRAGUA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FRAGUA_GITHUB_TOKEN", raising=False)
    return default_home()


@pytest.fixture(autouse=True)
def no_osv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ningún test consulta OSV por internet: el que la necesite, la reemplaza."""

    def offline(packages: object, client: object = None) -> list[tuple[str, ...]]:
        raise FraguaError("sin red en los tests")

    monkeypatch.setattr(osv, "lookup", offline)


INSPECTOR: Final = cli._inspector  # pyright: ignore[reportPrivateUsage]
"""El Reviewer de `run`, para el test que lo prueba con un modelo de mentira."""


@pytest.fixture(autouse=True)
def no_reviewer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ningún test llama al modelo del Reviewer: el que lo necesite, lo reemplaza."""

    def inspector(*args: object) -> Callable[..., object]:
        def inspect(*args: object) -> object:
            raise FraguaError("sin Reviewer en los tests")

        return inspect

    monkeypatch.setattr(cli, "_inspector", inspector)


@pytest.fixture(scope="session")
def image() -> str:
    try:
        check_docker()
    except SandboxError as exc:
        # En CI Docker tiene que estar: saltear estos tests ocultaría un sandbox sin probar.
        if os.environ.get("GITHUB_ACTIONS"):
            raise
        pytest.skip(str(exc))
    return ensure_image("python")


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    target = tmp_path / "fragua-config"
    shutil.copytree(TEMPLATE, target)
    (target / "repos.yaml").write_text(REPOS, encoding="utf-8")
    (target / "routing_rules.yaml").write_text(ROUTING, encoding="utf-8")
    return target


@pytest.fixture
def config_repo(config_dir: Path) -> Path:
    init_repo(config_dir)
    commit_all(config_dir)
    git(config_dir, "tag", "v1.4.0")
    return config_dir


@pytest.fixture
def config(config_dir: Path) -> FraguaConfig:
    return load_tree(DirectoryTree(config_dir))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sink() -> MemoryTraceSink:
    return MemoryTraceSink()


MEASURABLE = "medible"
"""Un perfil de prueba que sabe medir la cobertura: ningún perfil real lo hace todavía."""


@pytest.fixture
def measurable(monkeypatch: pytest.MonkeyPatch) -> str:
    tool = CoverageTool(
        prepare="preparar-medicion",
        environment={"MEDIR": "1"},
        report=lambda paths: " ".join(("informe", *paths)),
    )
    profile = replace(python.PROFILE, name=MEASURABLE, coverage=tool)
    monkeypatch.setitem(stacks.PROFILES, MEASURABLE, profile)  # pyright: ignore[reportArgumentType]
    return MEASURABLE
