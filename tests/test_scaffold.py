import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua.cli.main import app
from fragua.config.loader import load_pinned
from fragua.config.models import Mode
from fragua.evals.report import EvalReport, Kpi
from fragua.gitio import git
from fragua.scaffold import TEMPLATES, create_example_dataset, example_cases
from tests.conftest import commit_all


@pytest.mark.scenario("DIST-001-S1")
def test_init_creates_a_valid_config(tmp_path: Path) -> None:
    target = tmp_path / "mi-config"
    result = CliRunner().invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.output
    assert (target / ".github" / "workflows" / "publish-tag.yml").is_file()
    commit_all(target)
    git(target, "tag", "v0.1.0")
    config = load_pinned(target, "v0.1.0").config
    assert all(repo.mode is Mode.PROPOSALS_ONLY for repo in config.repos.repos)


@pytest.mark.scenario("DIST-001-S2")
@pytest.mark.parametrize("command", [["init"], ["evals", "example"]])
def test_existing_content_is_never_touched(tmp_path: Path, command: list[str]) -> None:
    (tmp_path / "repos.yaml").write_text("mío", encoding="utf-8")
    result = CliRunner().invoke(app, [*command, str(tmp_path)])
    assert result.exit_code != 0
    assert "no está vacía" in str(result.exception)
    assert [path.name for path in tmp_path.iterdir()] == ["repos.yaml"]
    assert (tmp_path / "repos.yaml").read_text("utf-8") == "mío"


@pytest.mark.scenario("DIST-002-S1")
def test_wheel_carries_every_template(tmp_path: Path) -> None:
    root = Path(__file__).parent.parent
    subprocess.run(
        [sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(tmp_path)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    names = set(zipfile.ZipFile(next(tmp_path.glob("*.whl"))).namelist())
    expected = {
        path.relative_to(TEMPLATES.parent.parent).as_posix()
        for path in TEMPLATES.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert "fragua/templates/fragua-config/.github/workflows/validate.yml" in expected
    assert expected <= names


@pytest.mark.scenario("DIST-003-S1")
def test_first_tag_can_be_published_with_the_example(tmp_path: Path) -> None:
    runner = CliRunner()
    config, dataset, reports = tmp_path / "config", tmp_path / "evals", tmp_path / "reports"
    assert runner.invoke(app, ["init", str(config)]).exit_code == 0
    sha = commit_all(config)
    assert runner.invoke(app, ["evals", "example", str(dataset)]).exit_code == 0
    assert not git(dataset, "status", "--porcelain")
    # Un clon alcanza: el dataset no depende de ningún otro repo.
    clone = tmp_path / "clon"
    git(dataset, "clone", "-q", str(dataset), str(clone))

    shared = ["--config-repo", str(config), "--reports", str(reports)]
    run = ["evals", "run", *shared, "--config-ref", sha, "--dataset", str(clone), "--repeat", "1"]
    result = runner.invoke(app, run)
    assert result.exit_code == 0, result.output
    report = EvalReport.model_validate_json((reports / f"{sha}.json").read_bytes())
    assert report.dataset_gaps == ()
    assert len(report.runs[0].golden) == 20
    assert report.kpis[Kpi.GOLDEN_RESOLUTION].median == 1
    assert runner.invoke(app, ["evals", "gate", *shared, "--candidate", sha]).exit_code == 0


def test_every_example_defect_is_caught_by_its_acceptance_test(tmp_path: Path) -> None:
    dataset = tmp_path / "evals"
    create_example_dataset(dataset)
    base = git(dataset, "rev-list", "--max-parents=0", "HEAD").strip()
    git(dataset, "checkout", "-q", base)
    for case in example_cases():
        test = dataset / "acceptance_test.py"
        test.write_text(case.acceptance, encoding="utf-8")
        result = subprocess.run([sys.executable, test.name], cwd=dataset, capture_output=True)
        assert result.returncode != 0, case.title
