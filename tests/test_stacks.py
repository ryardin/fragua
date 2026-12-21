import ast
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from fragua import stacks
from fragua.cli import main as cli
from fragua.config.models import RepoEntry
from fragua.egress_proxy import PORT
from fragua.errors import FraguaError
from fragua.stacks import Detection
from fragua.workspace import Egress

SOURCE = Path(stacks.__file__).parents[1]
# Lenguajes y herramientas que solo pueden aparecer en su perfil.
_LANGUAGE = re.compile(
    rf"\b({'|'.join(stacks.PROFILES)}|pytest|unittest|pip|pypi|uv|poetry|setuptools|npm|pnpm"
    r"|yarn|jest|vitest|mocha)\b",
    re.IGNORECASE,
)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def _mentions(path: Path) -> list[str]:
    """Nombres y textos del código que nombran un lenguaje. Comentarios y docstrings no cuentan."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstrings(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings and _LANGUAGE.search(node.value):
                found.append(node.value)
        elif isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            # `node` también es un nodo de un árbol, como en YAML o en `ast`.
            if name.lower() != "node" and _LANGUAGE.fullmatch(name):
                found.append(name)
    return found


def test_only_profiles_name_a_language() -> None:
    offending: dict[str, list[str]] = {}
    for path in sorted(SOURCE.rglob("*.py")):
        relative = path.relative_to(SOURCE).as_posix()
        if relative.startswith(("stacks/", "templates/")):
            continue
        if mentions := _mentions(path):
            offending[relative] = mentions
    assert offending == {}, "Lo que depende del lenguaje va en un perfil de fragua/stacks"


def test_the_rule_finds_what_it_looks_for(tmp_path: Path) -> None:
    sample = tmp_path / "muestra.py"
    sample.write_text(
        '"""Habla de python: no cuenta."""\n'
        "# npm tampoco cuenta en un comentario\n"
        'COMANDO = "npm test"\n'
        "ruta = pytest.ini\n"
        "for node in arbol: pass\n",
        encoding="utf-8",
    )
    assert _mentions(sample) == ["npm test", "pytest"]


def test_every_profile_has_its_image() -> None:
    for name in stacks.PROFILES:
        assert (SOURCE / "images" / name / "Dockerfile").is_file()


def test_unknown_stack_lists_the_available_ones() -> None:
    with pytest.raises(FraguaError, match="Disponibles: python, node"):
        stacks.profile("cobol")


def test_configuration_only_accepts_known_stacks() -> None:
    assert RepoEntry(name="o/a", stack="node").stack == "node"
    with pytest.raises(ValidationError, match="disponibles: python, node"):
        RepoEntry(name="o/a", stack="cobol")


def test_stack_option_ignores_case() -> None:
    found = (Detection("python", "python -m pytest", "pytest.ini"),)
    choose = cli._choose  # pyright: ignore[reportPrivateUsage]
    assert choose(found, "PYTHON", None, True) == ("python", "python -m pytest")


def test_installers_reach_the_proxy_with_the_variables_of_their_profile() -> None:
    egress = Egress("red", "proxy", "10.0.0.2")
    url = f"http://10.0.0.2:{PORT}"
    for_node = egress.environment(stacks.profile("node"))
    assert for_node["yarn_https_proxy"] == for_node["HTTPS_PROXY"] == url
    assert for_node["NODE_USE_ENV_PROXY"] == "1"
    for_python = egress.environment(stacks.profile("python"))
    assert for_python["UV_OFFLINE"] == "0"
    assert not any(name.lower().startswith("yarn") for name in for_python)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_a.py", True),
        ("tests/datos.json", True),
        ("src/suma.test.ts", True),
        ("web/__tests__/a.js", True),
        ("src/app.py", False),
        ("src/app.ts", False),
    ],
)
def test_test_files_of_any_profile(path: str, expected: bool) -> None:
    assert stacks.is_test(path) is expected
