"""Crea el punto de partida de un usuario nuevo: su `fragua-config` y un dataset de ejemplo."""

import shutil
from pathlib import Path
from typing import Annotated, Final

import yaml
from pydantic import Field, TypeAdapter

from fragua import stacks
from fragua.config.loader import DirectoryTree, load_tree
from fragua.config.models import StrictModel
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


def create_example_dataset(target: Path) -> None:
    """Dataset completo y sin repos externos.

    El primer commit es el proyecto de ejemplo y el segundo lo reemplaza por el dataset: así cada
    caso parte de un commit del mismo repo y el dataset funciona en cualquier clon.
    """
    _require_empty(target)
    example = TEMPLATES / "evals-example"
    shutil.copytree(
        example / "project",
        target,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    git(target, "init", "--quiet", "--initial-branch=main")
    git(target, "config", "core.autocrlf", "false")
    base = _commit(target, "Proyecto de ejemplo")

    golden: list[tuple[ExampleCase, str]] = []
    for case in example_cases():
        source = target / case.file
        original = source.read_text(encoding="utf-8")
        if original.count(case.old) != 1:
            raise FraguaError(f"caso de ejemplo inválido: {case.title}")
        _write(source, original.replace(case.old, case.new))
        golden.append((case, git(target, "diff", "--no-color", "--no-ext-diff")))
        _write(source, original)

    git(target, "rm", "--quiet", "-r", ".")
    for number, (case, diff) in enumerate(golden, start=1):
        folder = target / "golden_set" / EXAMPLE_REPO.replace("/", "__") / f"{number:02}"
        spec = {
            "schema_version": 1,
            "repo": EXAMPLE_REPO,
            "issue": number,
            "title": case.title,
            "body": case.body,
            "source": ".",
            "base_commit": base,
            "verify": [stacks.PLACEHOLDER, "scripts/verify.py"],
            "acceptance": [stacks.PLACEHOLDER, "acceptance_test.py"],
        }
        _write(folder / "case.yaml", yaml.safe_dump(spec, allow_unicode=True, sort_keys=False))
        _write(folder / "reference.diff", diff)
        _write(folder / "acceptance" / "acceptance_test.py", case.acceptance)
    for name in ("intake_set", "seeded_bugs"):
        shutil.copytree(example / name, target / name)
    _write(target / ".gitattributes", "* text=auto eol=lf\n*.diff -text\n")
    _commit(target, "Dataset de ejemplo")
    if gaps := load_dataset(target).gaps():
        raise FraguaError(f"el dataset de ejemplo está incompleto: {'; '.join(gaps)}")
