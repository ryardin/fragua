"""Evalúa diffs propuestos contra la verificación y los tests de aceptación del golden set.

Los comandos corren en el host, sin sandbox: usar solo repos propios.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from fragua.evals.agents import IssueTask, Solver
from fragua.evals.datasets import GoldenCase
from fragua.gitio import GitError, git
from fragua.obs.redact import redact_text

_ENV_ALLOWLIST = frozenset(
    {
        *("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT"),
        *("TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "APPDATA", "LOCALAPPDATA"),
        *("PROGRAMDATA", "PROGRAMFILES"),
    }
)
_OUTPUT_TAIL = 2000


@dataclass(frozen=True)
class CommandResult:
    passed: bool
    output: str


class CommandRunner(Protocol):
    def run(self, command: Sequence[str], cwd: Path) -> CommandResult: ...


@dataclass(frozen=True)
class HostCommandRunner:
    timeout_seconds: float = 900

    def run(self, command: Sequence[str], cwd: Path) -> CommandResult:
        # Sin el entorno del operador: ahí puede haber tokens.
        env = {key: value for key, value in os.environ.items() if key.upper() in _ENV_ALLOWLIST}
        # `{python}` es el intérprete de Fragua: no todo sistema tiene un `python` en el PATH.
        argv = [sys.executable if part == "{python}" else part for part in command]
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(False, f"timeout a los {self.timeout_seconds:.0f} s")
        except OSError as exc:
            return CommandResult(False, f"no se pudo ejecutar: {exc}")
        output, _ = redact_text(result.stdout)
        return CommandResult(result.returncode == 0, output[-_OUTPUT_TAIL:])


@dataclass(frozen=True)
class GoldenResult:
    case_id: str
    applied: bool
    verify_passed: bool
    acceptance_passed: bool
    detail: str = ""

    @property
    def resolved(self) -> bool:
        return self.applied and self.verify_passed and self.acceptance_passed


def _checkout(case: GoldenCase, target: Path) -> None:
    git(case.source, "clone", "--quiet", "--no-checkout", str(case.source), str(target))
    git(target, "checkout", "--quiet", "--detach", case.spec.base_commit)


def _agent_workspace(case: GoldenCase, target: Path) -> None:
    """Copia sin historial: el `.git` del clon contiene la solución de referencia."""
    _checkout(case, target)
    _remove(target / ".git")
    git(target, "init", "--quiet")


def _remove(path: Path) -> None:
    def make_writable_and_retry(function: object, name: str, _: BaseException) -> None:
        # En Windows los objetos de git son de solo lectura.
        os.chmod(name, 0o700)
        if callable(function):
            function(name)

    shutil.rmtree(path, onexc=make_writable_and_retry)


def run_golden_case(case: GoldenCase, solver: Solver, runner: CommandRunner) -> GoldenResult:
    scratch = Path(tempfile.mkdtemp(prefix="fragua-eval-"))
    try:
        agent_dir, check_dir = scratch / "agent", scratch / "check"
        _agent_workspace(case, agent_dir)
        diff = solver.solve(
            IssueTask(case.id, case.spec.repo, case.spec.title, case.spec.body, agent_dir)
        )
        # Se evalúa el diff en un clon limpio, no el directorio que tocó el agente.
        _checkout(case, check_dir)
        patch = scratch / "proposal.diff"
        patch.write_text(diff, encoding="utf-8", newline="")
        try:
            git(check_dir, "apply", "--whitespace=nowarn", str(patch))
        except GitError as exc:
            return GoldenResult(case.id, False, False, False, str(exc))
        verify = runner.run(case.spec.verify, check_dir)
        if not verify.passed:
            return GoldenResult(case.id, True, False, False, verify.output)
        shutil.copytree(case.acceptance_dir, check_dir, dirs_exist_ok=True)
        acceptance = runner.run(case.spec.acceptance, check_dir)
        detail = "" if acceptance.passed else acceptance.output
        return GoldenResult(case.id, True, True, acceptance.passed, detail)
    finally:
        _remove(scratch)
