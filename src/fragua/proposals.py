"""Informe de una propuesta, su guardado en la carpeta del usuario y el listado de las guardadas."""

import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, ValidationError

from fragua.coder.agent import Attempt, NewTests, Outcome, Status
from fragua.coder.verify import Verification, failures
from fragua.controls import Finding, describe
from fragua.github import Issue
from fragua.gitio import GitError, git, git_bytes
from fragua.obs.redact import redact_text

_LOG_LINES = 40
_TITLES: Final = {
    Status.SOLVED: "Propuesta lista para revisar",
    Status.NO_CHANGES: "El Coder no propuso cambios",
    Status.EXHAUSTED: "El Coder no lo logró",
    Status.INTERRUPTED: "La corrida se interrumpió",
}
_RECORD: Final = "propuesta.json"
_REPORT: Final = "informe.md"
_DIFF: Final = "cambio.diff"
_DISCARDED: Final = "descartada"


@dataclass(frozen=True)
class Proposal:
    repo: str
    issue: Issue
    commit: str
    outcome: Outcome
    cost_usd: Decimal
    seconds: float
    notices: tuple[str, ...] = ()
    controls: tuple[Finding, ...] = ()
    """Los controles de Fragua sobre la propuesta aceptada."""


@dataclass(frozen=True)
class SavedProposal:
    report: Path
    diff: Path | None


def printable(text: str) -> str:
    """Sin secuencias de control: un texto ajeno podría alterar lo que muestra la terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", text)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.strip().splitlines())


_NEW_TESTS = {
    NewTests.CATCH: "Los tests nuevos fallan sin el resto del cambio: prueban el arreglo.",
    NewTests.MISS: "Los tests nuevos pasan también sin el resto del cambio: no prueban el arreglo.",
    NewTests.NONE: "El cambio no agrega ni modifica tests.",
    NewTests.UNKNOWN: "No se pudo comprobar si los tests nuevos fallan sin el cambio.",
}


def _tests(outcome: Outcome) -> str:
    if outcome.status is Status.INTERRUPTED:
        return "Se interrumpió antes de terminar: este cambio no está verificado."
    text = _verification(outcome.attempts[-1].verification)
    return f"{text}\n\n{_NEW_TESTS[outcome.new_tests]}" if outcome.new_tests else text


def _verification(verification: Verification) -> str:
    if verification.result == "passed":
        return "Pasan, en un entorno limpio."
    if verification.result == "no_new_failures":
        names = "\n".join(f"- {name}" for name in sorted(failures(verification.output)))
        return (
            "El cambio no agrega fallas, pero siguen fallando tests que ya fallaban antes. "
            f"Si alguno corresponde a este pedido, no está resuelto:\n\n{names}"
        )
    log = "\n".join(verification.output.strip().splitlines()[-_LOG_LINES:])
    return f"Fallan. Final de la salida:\n\n{_quote(log)}"


def _attempt(number: int, attempt: Attempt) -> str:
    passed = "aceptado" if attempt.verification.accepted else "falló la verificación"
    return f"{number}. {passed}: {' '.join(attempt.summary.split())[:300]}"


def render(proposal: Proposal) -> str:
    outcome = proposal.outcome
    title = _TITLES[outcome.status]
    issue = proposal.issue
    parts = [
        f"# {title}",
        f"{proposal.repo}#{issue.number}: {issue.title}",
        f"## {'Motivo' if outcome.status is Status.INTERRUPTED else 'Resumen del Coder'}",
        _quote(outcome.detail) or "> (sin explicación)",
    ]
    if outcome.files:
        parts += ["## Archivos", "\n".join(f"- {path}" for path in outcome.files)]
        parts += ["## Tests", _tests(outcome)]
    if proposal.controls:
        parts += ["## Controles", "\n".join(describe(item) for item in proposal.controls)]
    if len(outcome.attempts) > 1 or outcome.status is Status.EXHAUSTED:
        history = (_attempt(n, item) for n, item in enumerate(outcome.attempts, 1))
        parts += ["## Intentos", "\n".join(history)]
    if proposal.notices:
        parts += ["## Avisos", "\n".join(f"- {notice}" for notice in proposal.notices)]
    minutes, seconds = divmod(round(proposal.seconds), 60)
    parts += [
        "## Datos",
        f"- Costo: {proposal.cost_usd:.4f} USD\n"
        f"- Duración: {minutes} min {seconds} s\n"
        f"- Versión del código: {proposal.commit}",
    ]
    text, _ = redact_text(printable("\n\n".join(parts)))
    return text + "\n"


class Record(BaseModel):
    """Datos de una propuesta guardada, para listarlas sin leer el informe."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    repo: str
    issue: int
    title: str
    status: Status
    commit: str
    cost_usd: Decimal
    created: datetime


def save(root: Path, run_id: str, proposal: Proposal, created: datetime) -> SavedProposal:
    folder = root / proposal.repo.lower().replace("/", "__") / f"{proposal.issue.number}-{run_id}"
    folder.mkdir(parents=True)
    report = folder / _REPORT
    report.write_text(render(proposal), encoding="utf-8", newline="\n")
    record = Record(
        repo=proposal.repo,
        issue=proposal.issue.number,
        title=proposal.issue.title,
        status=proposal.outcome.status,
        commit=proposal.commit,
        cost_usd=proposal.cost_usd,
        created=created,
    )
    (folder / _RECORD).write_text(record.model_dump_json(indent=2), encoding="utf-8")
    if not proposal.outcome.diff:
        return SavedProposal(report, None)
    diff = folder / _DIFF
    diff.write_text(proposal.outcome.diff, encoding="utf-8", newline="")
    return SavedProposal(report, diff)


@dataclass(frozen=True)
class Saved:
    record: Record
    folder: Path

    @property
    def diff(self) -> Path | None:
        path = self.folder / _DIFF
        return path if path.is_file() else None

    @property
    def discarded(self) -> bool:
        return (self.folder / _DISCARDED).exists()

    def discard(self, at: datetime) -> None:
        """La marca como descartada. No borra nada: se puede deshacer con `keep`."""
        (self.folder / _DISCARDED).write_text(f"{at.isoformat()}\n", encoding="utf-8")

    def keep(self) -> None:
        (self.folder / _DISCARDED).unlink(missing_ok=True)


def saved_proposals(root: Path, repo: str | None = None) -> list[Saved]:
    """Las propuestas guardadas, de la más nueva a la más vieja. Saltea las carpetas ilegibles."""
    folders = [root / repo.lower().replace("/", "__")] if repo else sorted(root.glob("*"))
    found = [
        Saved(record, folder)
        for parent in folders
        if parent.is_dir()
        for folder in sorted(parent.iterdir())
        if (record := _read(folder)) is not None
    ]
    return sorted(found, key=lambda saved: saved.record.created, reverse=True)


def saved_proposal(root: Path, folder: Path) -> Saved | None:
    """La propuesta guardada en esa carpeta, si es una de `root`."""
    try:
        folder = folder.resolve(strict=True)
        folder.relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return None
    record = _read(folder)
    return None if record is None else Saved(record, folder)


def _read(folder: Path) -> Record | None:
    try:
        return Record.model_validate_json((folder / _RECORD).read_bytes())
    except FileNotFoundError:
        return _from_report(folder)
    except (OSError, ValidationError):
        return None


def _from_report(folder: Path) -> Record | None:
    """Las propuestas guardadas antes de que existiera `propuesta.json` solo tienen el informe."""
    try:
        text = (folder / _REPORT).read_text(encoding="utf-8")
        created = datetime.fromtimestamp((folder / _REPORT).stat().st_mtime, UTC)
    except OSError:
        return None
    lines = text.splitlines()
    status = next((s for s, title in _TITLES.items() if lines[:1] == [f"# {title}"]), None)
    heading = re.fullmatch(r"(\S+/\S+)#(\d+): (.*)", lines[2]) if len(lines) > 2 else None
    cost = re.search(r"^- Costo: (\S+) USD$", text, re.MULTILINE)
    commit = re.search(r"^- Versión del código: (\S+)$", text, re.MULTILINE)
    if status is None or heading is None or cost is None or commit is None:
        return None
    try:
        cost_usd = Decimal(cost[1])
    except InvalidOperation:
        return None
    repo, issue, title = heading.groups()
    return Record(
        repo=repo,
        issue=int(issue),
        title=title,
        status=status,
        commit=commit[1],
        cost_usd=cost_usd,
        created=created,
    )


class Applied(StrEnum):
    APPLIED = "aplicada"
    """El código ya tiene el cambio."""
    PENDING = "pendiente"
    """El cambio se puede aplicar sobre el código de hoy."""
    STALE = "desactualizada"
    """El código cambió y el cambio ya no se puede aplicar tal cual."""


def applied(source: Path, commit: str, diff: str) -> Applied:
    """Compara el cambio con una versión del código, sin tocar ninguna carpeta de trabajo."""
    with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        git(source, "read-tree", commit, env=env)

        def fits(*options: str) -> bool:
            try:
                git_bytes(
                    source, "apply", "--cached", "--check", *options, env=env, stdin=diff.encode()
                )
            except GitError:
                return False
            return True

        if fits("--reverse"):
            return Applied.APPLIED
        return Applied.PENDING if fits() else Applied.STALE
