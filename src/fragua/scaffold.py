"""Crea el punto de partida de un usuario nuevo: su `fragua-config` y un dataset de ejemplo."""

import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Final

import yaml
from pydantic import Field, TypeAdapter

from fragua import stacks
from fragua.config.loader import DirectoryTree, load_tree
from fragua.config.models import RepoName, StrictModel
from fragua.errors import FraguaError
from fragua.evals.datasets import load_dataset
from fragua.gitio import commit, git

TEMPLATES: Final = Path(__file__).parent / "templates"
EXAMPLE_REPO: Final = "fragua-example/tienda"


class ExampleCase(StrictModel):
    file: str
    title: str
    body: str
    old: Annotated[str, Field(min_length=1)]
    new: str
    acceptance: str


def _require_empty(target: Path) -> None:
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise FraguaError(f"{target} ya existe y no está vacía: no se modificó nada")


def create_config(target: Path) -> None:
    """Copia la plantilla de `fragua-config` y guarda la primera versión en un repo git."""
    _require_empty(target)
    shutil.copytree(TEMPLATES / "fragua-config", target, dirs_exist_ok=True)
    load_tree(DirectoryTree(target))
    git(target, "init", "--quiet", "--initial-branch=main")
    commit(target, "Configuración inicial")


def _commit(repo: Path, message: str) -> str:
    git(repo, "add", "--all")
    # Identidad propia: el ejemplo funciona aunque git no esté configurado.
    identity = ("-c", "user.name=fragua", "-c", "user.email=fragua@example.invalid")
    git(repo, *identity, "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


def example_cases() -> list[ExampleCase]:
    text = (TEMPLATES / "evals-example" / "cases.yaml").read_text(encoding="utf-8")
    return TypeAdapter(list[ExampleCase]).validate_python(yaml.safe_load(text))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


class GitHubExample(StrictModel):
    """La tienda publicada en GitHub: dónde está y cómo se prueba."""

    repo: RepoName
    source: str
    base_commit: str
    verify: tuple[str, ...]
    acceptance: tuple[str, ...]


def github_example() -> GitHubExample:
    text = (TEMPLATES / "evals-example" / "github.yaml").read_text(encoding="utf-8")
    return GitHubExample.model_validate(yaml.safe_load(text))


def _reference_diffs(project: Path) -> list[tuple[ExampleCase, str]]:
    """La solución de referencia de cada caso, aplicada sobre el proyecto de a una."""
    found: list[tuple[ExampleCase, str]] = []
    for case in example_cases():
        source = project / case.file
        original = source.read_text(encoding="utf-8")
        if original.count(case.old) != 1:
            raise FraguaError(f"caso de ejemplo inválido: {case.title}")
        _write(source, original.replace(case.old, case.new))
        found.append((case, git(project, "diff", "--no-color", "--no-ext-diff")))
        _write(source, original)
    return found


def _copy_project(target: Path) -> str:
    shutil.copytree(
        TEMPLATES / "evals-example" / "project",
        target,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    git(target, "init", "--quiet", "--initial-branch=main")
    git(target, "config", "core.autocrlf", "false")
    return _commit(target, "Proyecto de ejemplo")


def create_example_dataset(target: Path, *, online: bool = False) -> None:
    """Dataset completo de la tienda de ejemplo.

    Sin `online`, no usa repos externos: el primer commit es el proyecto y el segundo lo reemplaza
    por el dataset, así cada caso parte de un commit del mismo repo y funciona en cualquier clon.
    Con `online`, cada caso parte del repo de la tienda en GitHub, que además tiene tests propios.
    """
    _require_empty(target)
    example = TEMPLATES / "evals-example"
    if online:
        remote = github_example()
        repo, source, base = remote.repo, remote.source, remote.base_commit
        verify, acceptance = list(remote.verify), list(remote.acceptance)
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
            _copy_project(Path(folder))
            golden = _reference_diffs(Path(folder))
        git(target, "init", "--quiet", "--initial-branch=main")
        git(target, "config", "core.autocrlf", "false")
    else:
        repo, source, base = EXAMPLE_REPO, ".", _copy_project(target)
        verify = [stacks.PLACEHOLDER, "scripts/verify.py"]
        acceptance = [stacks.PLACEHOLDER, "acceptance_test.py"]
        golden = _reference_diffs(target)
        git(target, "rm", "--quiet", "-r", ".")
    for number, (case, diff) in enumerate(golden, start=1):
        folder = target / "golden_set" / repo.replace("/", "__") / f"{number:02}"
        spec = {
            "schema_version": 1,
            "repo": repo,
            "issue": number,
            "title": case.title,
            "body": case.body,
            "source": source,
            "base_commit": base,
            "verify": verify,
            "acceptance": acceptance,
        }
        _write(folder / "case.yaml", yaml.safe_dump(spec, allow_unicode=True, sort_keys=False))
        _write(folder / "reference.diff", diff)
        _write(folder / "acceptance" / "acceptance_test.py", case.acceptance)
    for name in ("intake_set", "seeded_bugs"):
        shutil.copytree(example / name, target / name)
    # Los bugs sembrados se aplican sobre la misma versión de la tienda que el golden set.
    origin = {"repo": repo, "source": source, "base_commit": base}
    for path in sorted((target / "seeded_bugs").glob("*/*/case.yaml")):
        spec = yaml.safe_load(path.read_bytes()) | origin
        _write(path, yaml.safe_dump(spec, allow_unicode=True, sort_keys=False))
    _write(target / ".gitattributes", "* text=auto eol=lf\n*.diff -text\n")
    _commit(target, "Dataset de ejemplo")
    if gaps := load_dataset(target).gaps():
        raise FraguaError(f"el dataset de ejemplo está incompleto: {'; '.join(gaps)}")
