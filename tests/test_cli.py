import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.core import TyperGroup
from typer.main import get_command
from typer.testing import CliRunner

from fragua.cli import spanish
from fragua.cli.main import app
from fragua.obs.trace import JsonlTraceSink
from tests.fakes import FakeClock
from tests.helpers import make_run


@pytest.fixture
def options(config_repo: Path, tmp_path: Path) -> list[str]:
    return ["--config-repo", str(config_repo), "--state-dir", str(tmp_path / "state")]


def test_version_matches_the_package() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text("utf-8"))["project"]
    result = CliRunner().invoke(app, ["--version"])
    assert (result.exit_code, result.output) == (0, f"fragua {project['version']}\n")
    changes = Path("CHANGELOG.md").read_text("utf-8")
    assert f"## {project['version']}" in changes


def test_status_and_drill(options: list[str]) -> None:
    runner = CliRunner()
    status = ["mode", "status", *options, "--config-ref", "v1.4.0"]
    output = runner.invoke(app, status).output
    assert "Kill switch: inactivo" in output
    assert "org/b: solo-propuestas" in output

    assert runner.invoke(app, ["mode", "drill", *options], input="n\n").exit_code != 0
    summary = ["summary", *options, "--config-ref", "v1.4.0"]
    assert "Hacelo con `fragua mode drill`" in runner.invoke(app, summary).output
    assert "exitoso" in runner.invoke(app, ["mode", "drill", "--yes", *options]).output
    assert "Simulacro" not in runner.invoke(app, summary).output

    runner.invoke(app, ["mode", "kill", "--reason", "incidente", *options[2:]])
    assert "ACTIVO (incidente)" in runner.invoke(app, status).output


def test_summary_adds_todays_cost_of_every_instance(options: list[str], tmp_path: Path) -> None:
    today = FakeClock(datetime.now(UTC))
    for name, clock in (("central", today), ("hotfix-1", today), ("vieja", FakeClock())):
        sink = JsonlTraceSink(tmp_path / "state" / "traces", name)
        make_run(sink, clock, instance_id=name).emit("compute", cost_usd=Decimal("1.5"))
    output = CliRunner().invoke(app, ["summary", *options, "--config-ref", "v1.4.0"]).output
    assert "3.0000 USD" in output
    assert "vieja" not in output


def test_domain_errors_have_no_traceback(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "fragua", "config", "validate", str(tmp_path)],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1
    assert "repos.yaml:1" in result.stderr
    assert "Traceback" not in result.stderr


def _commands(command: object, path: list[str]) -> list[list[str]]:
    found = [path]
    if isinstance(command, TyperGroup):
        for name, sub in command.commands.items():
            found += _commands(sub, [*path, name])
    return found


ENGLISH = (
    "Usage",
    "OPTIONS",
    "Options",
    "Arguments",
    "Commands",
    "Show this",
    "completion for",
    "default:",
    "env var",
    "required",
    "dynamic",
    "<str>",
    "<int",
    "<float",
    "<path>",
    "<bool>",
)


@pytest.mark.parametrize("path", _commands(get_command(app), []), ids=" ".join)
def test_help_is_in_spanish(path: list[str]) -> None:
    result = CliRunner().invoke(app, [*path, "--help"], prog_name="fragua", env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    assert f"Uso: {' '.join(['fragua', *path])} [OPCIONES]" in result.output
    assert "Muestra esta ayuda y termina" in result.output
    assert [word for word in ENGLISH if word in result.output] == []


def test_help_shows_types_and_defaults_in_spanish() -> None:
    output = (
        CliRunner()
        .invoke(app, ["try", "--help"], prog_name="fragua", env={"COLUMNS": "200"})
        .output
    )
    assert "<texto>" in output
    assert "<entero> [x>=1]" in output
    assert "<ruta>" in output
    assert "[por defecto: 15]" in output
    assert "[variable: FRAGUA_STATE_DIR]" in output
    assert "[obligatorio]" in output
    assert "Por defecto, ~/.fragua/state" in output
    top = CliRunner().invoke(app, ["--help"], prog_name="fragua", env={"COLUMNS": "200"}).output
    assert "Opciones" in top
    assert "Comandos" in top
    assert "Instala el autocompletado" in top


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["try"], "Falta el argumento issue."),
        (["budget", "status"], "Falta la opción --repo."),
        (["tryy"], "No existe el comando tryy. ¿Quisiste decir 'try'?"),
        (["try", "--nada"], "No existe la opción --nada."),
        (["try", "a", "b"], "Sobra lo siguiente: b"),
        (
            ["try", "a", "--timeout", "x"],
            "Valor inválido para '--timeout': tiene que ser un número",
        ),
        (["try", "a", "--timeout", "0"], "Valor inválido para '--timeout': tiene que ser 1 o más"),
        (
            ["model", "use", "a", "--input-price", "x"],
            "Valor inválido para '--input-price': tiene que ser un número",
        ),
        (
            ["evals", "measure", "--example", "x"],
            "Valor inválido para '--example': 'x' no es una de estas opciones: 'github', 'local'.",
        ),
    ],
)
def test_usage_errors_are_in_spanish(args: list[str], message: str) -> None:
    result = CliRunner().invoke(app, args, prog_name="fragua", env={"COLUMNS": "200"})
    assert result.exit_code == 2
    assert message in result.output
    assert "Uso: fragua" in result.output
    assert "Para ver la ayuda: 'fragua" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["try", "a", "--timeout"], "La opción --timeout necesita un valor."),
        (["connect", "a", "--yes=1"], "La opción --yes no lleva valor."),
    ],
)
def test_option_errors_are_in_spanish(args: list[str], message: str) -> None:
    result = CliRunner().invoke(app, args, prog_name="fragua", env={"COLUMNS": "200"})
    assert result.exit_code == 2
    assert message in result.output


def test_error_translation() -> None:
    assert spanish.error("Missing command.") == "Falta el comando."
    assert spanish.error("No such option: --x (Possible options: --a, --b)") == (
        "No existe la opción --x. (Opciones posibles: --a, --b)"
    )
    assert spanish.error("Invalid value: Input should be less than 3") == (
        "Valor inválido: tiene que ser menos que 3"
    )
    assert spanish.error("Invalid value for 'n': Input should be less than or equal to 3") == (
        "Valor inválido para 'n': tiene que ser 3 o menos"
    )
    assert spanish.error("Invalid value for 'n': Input should be greater than 0") == (
        "Valor inválido para 'n': tiene que ser más que 0"
    )
    # Lo que no conoce queda como está.
    assert spanish.error("Something new") == "Something new"
    assert spanish.usage("Usage: fragua [OPTIONS] COMMAND [ARGS]...") == (
        "Uso: fragua [OPCIONES] COMANDO [ARGUMENTOS]..."
    )


def test_cancelled_confirmation_is_in_spanish(options: list[str]) -> None:
    result = CliRunner().invoke(app, ["mode", "drill", *options], input="n\n")
    assert result.exit_code == 1
    assert "Cancelado." in result.output
