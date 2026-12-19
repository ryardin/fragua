from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua.cli.main import app
from fragua.config.loader import (
    ConfigRefError,
    DirectoryTree,
    InvalidConfig,
    UnregisteredRepo,
    load_candidate,
    load_pinned,
    load_tree,
)
from fragua.config.models import ModesFile
from fragua.config.yamlio import ConfigError, parse_yaml
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.obs.trace import JsonlTraceSink, RunContext
from fragua.schema import MissingSchemaVersion, UnsupportedSchemaVersion
from tests.conftest import TEMPLATE, commit_all, init_repo
from tests.fakes import FakeClock
from tests.helpers import replace_in


@pytest.mark.scenario("CFG-001-S1")
def test_unknown_key_reports_file_key_and_line(config_dir: Path) -> None:
    replace_in(config_dir / "global_policies.yaml", "  warn_ratio", "  sorpresa: 1\n  warn_ratio")
    with pytest.raises(InvalidConfig) as caught:
        load_tree(DirectoryTree(config_dir))
    error = caught.value.errors[0]
    assert isinstance(error, ConfigError)
    issue = error.issues[0]
    assert (issue.file, issue.key, issue.line) == ("global_policies.yaml", "budget.sorpresa", 7)
    assert "desconocida" in issue.message


@pytest.mark.scenario("CFG-001-S2")
def test_template_is_valid_and_typed() -> None:
    config = load_tree(DirectoryTree(TEMPLATE))
    assert config.modes.kill_switch is False
    assert config.policies.evals.repeat == 3


def test_errors_of_every_file_are_reported_together(config_dir: Path) -> None:
    (config_dir / "modes.yaml").unlink()
    (config_dir / "repos.yaml").write_text("schema_version: 1\nrepos: [", encoding="utf-8")
    with pytest.raises(InvalidConfig) as caught:
        load_tree(DirectoryTree(config_dir))
    assert len(caught.value.errors) == 2


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("schema_version: 1\nkill_switch: true\nkill_switch: false\n", "duplicada"),
        ("- 1\n", "mapa"),
        ("", "mapa"),
        ("schema_version: 1\n", "modes.yaml:1: kill_switch"),
    ],
)
def test_invalid_yaml_is_rejected(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_yaml(text, ModesFile, kind="modes", file="modes.yaml")


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("repos.yaml", "org/b", "ORG/A"),
        ("routing_rules.yaml", "coder: { model: example-coder }", "coder: { model: otro }"),
        ("global_policies.yaml", "timezone: UTC", "timezone: Marte/Olimpo"),
        ("global_policies.yaml", "limit_usd: 5", "limit_usd: -5"),
        ("global_policies.yaml", "limit_usd: 5", "limit_usd: .nan"),
    ],
)
def test_semantic_errors_are_rejected(config_dir: Path, file: str, old: str, new: str) -> None:
    replace_in(config_dir / file, old, new)
    with pytest.raises(InvalidConfig, match=file):
        load_tree(DirectoryTree(config_dir))


@pytest.mark.scenario("CFG-002-S1")
def test_missing_schema_version() -> None:
    with pytest.raises(MissingSchemaVersion, match=r"modes\.yaml"):
        parse_yaml("kill_switch: false\n", ModesFile, kind="modes", file="modes.yaml")


@pytest.mark.parametrize("version", ["2", "true", "'1'"])
def test_unknown_version_is_not_interpreted(version: str) -> None:
    # La clave desconocida no se llega a mirar: primero manda la versión.
    with pytest.raises(UnsupportedSchemaVersion):
        parse_yaml(
            f"schema_version: {version}\notra: 1\n", ModesFile, kind="modes", file="modes.yaml"
        )


@pytest.mark.scenario("CFG-004-S1")
def test_without_tag_the_last_commit_is_used(config_repo: Path, tmp_path: Path) -> None:
    replace_in(config_repo / "repos.yaml", "org/b", "org/c")
    sha = commit_all(config_repo)
    replace_in(config_repo / "repos.yaml", "org/c", "org/sin-guardar")
    pinned = load_pinned(config_repo)
    assert pinned.sha == sha
    assert pinned.config.repo("org/c")
    empty = tmp_path / "vacio"
    init_repo(empty)
    with pytest.raises(ConfigRefError, match="fragua init"):
        load_pinned(empty)


def test_branch_or_sha_do_not_pin_an_instance(config_repo: Path) -> None:
    sha = git(config_repo, "rev-parse", "HEAD").strip()
    for ref in ("main", sha, "--help"):
        with pytest.raises(ConfigRefError):
            load_pinned(config_repo, ref)
    assert load_candidate(config_repo, sha).sha == sha


@pytest.mark.scenario("CFG-004-S2")
def test_traces_carry_the_resolved_sha(config_repo: Path, tmp_path: Path) -> None:
    sha = git(config_repo, "rev-parse", "HEAD").strip()
    replace_in(config_repo / "repos.yaml", "mode: normal", "mode: solo-propuestas")
    commit_all(config_repo)
    pinned = load_pinned(config_repo, "v1.4.0")
    assert pinned.sha == sha
    assert pinned.config.repo("org/a").mode == "normal"
    sink = JsonlTraceSink(tmp_path / "traces", "central")
    run = RunContext(sink, FakeClock(), "central", pinned.sha, "run-1", "coder")
    assert run.emit("started").config_sha == sha


def test_unregistered_repo(config_repo: Path) -> None:
    with pytest.raises(UnregisteredRepo):
        load_pinned(config_repo, "v1.4.0").config.repo("org/z")


@pytest.mark.scenario("CFG-005-S1")
def test_validate_command_fails_on_invalid_file(config_dir: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["config", "validate", str(config_dir)]).exit_code == 0
    (config_dir / "modes.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    result = runner.invoke(app, ["config", "validate", str(config_dir)])
    assert result.exit_code != 0
    assert isinstance(result.exception, FraguaError)
