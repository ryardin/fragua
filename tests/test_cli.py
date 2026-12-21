import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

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
