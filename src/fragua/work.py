"""Trabajo sobre un issue tomado: el Coder propone; Fragua abre el PR o lo deja a una persona.

- Propuesta aceptada: commit en la rama `agent/<n>-<slug>`, PR en borrador con `Closes #n` y el
  issue en `needs-human-approval`.
- Propuesta que toca el esquema o los datos de una base: no se abre PR. Queda la propuesta local
  y el issue pasa a `needs-human-decision`.
- Sin propuesta aceptada: el informe va como comentario y el issue pasa a `needs-human-decision`.
"""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from fragua import stacks
from fragua.app.checks import CiResult, CiRun
from fragua.app.pulls import FileChange
from fragua.coder.agent import Status as Result
from fragua.gitio import git, git_bytes
from fragua.proposals import Proposal, printable, render
from fragua.run import Job
from fragua.state.labels import Status

_SLUG_LENGTH: Final = 40
_MAX_BODY: Final = 60_000
"""GitHub acepta hasta 65 536 caracteres en el cuerpo de un PR o un comentario."""


@dataclass(frozen=True)
class Solution:
    """Lo que dejó el Coder, ya guardado como propuesta local."""

    proposal: Proposal
    source: Path
    """Copia del repo donde están los objetos de git de la propuesta."""
    base_branch: str


def slug(title: str) -> str:
    """Parte legible del nombre de la rama: `Sumar descuento` → `sumar-descuento`."""
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return words[:_SLUG_LENGTH].rstrip("-") or "issue"


def branch_for(number: int, title: str) -> str:
    return f"agent/{number}-{slug(title)}"


def quiet_mentions(text: str) -> str:
    """Un texto que escribió el modelo no avisa a nadie en GitHub: `@ana` queda sin mención."""
    return re.sub(r"(?<![\w`])@(?=[A-Za-z0-9])", "@\u200b", text)


def for_github(text: str, ending: str = "") -> str:
    body = quiet_mentions(text)
    if len(body) + len(ending) > _MAX_BODY:
        note = "\n\n[el informe sigue en la propuesta local]"
        body = body[: _MAX_BODY - len(ending) - len(note)] + note
    return body + ending


def tree_changes(source: Path, base: str, tree: str) -> tuple[FileChange, ...]:
    """Los archivos que difieren entre dos árboles de la copia, con su contenido nuevo."""
    raw = git(source, "diff-tree", "-r", "-z", "--no-renames", base, tree).split("\0")[:-1]
    changes: list[FileChange] = []
    for header, path in zip(raw[::2], raw[1::2], strict=True):
        old_mode, new_mode, _, new_sha, status = header.lstrip(":").split(" ")
        if status == "D":
            changes.append(FileChange(path, old_mode, None))
        else:
            changes.append(
                FileChange(path, new_mode, git_bytes(source, "cat-file", "blob", new_sha))
            )
    return tuple(changes)


NOT_SOLVED: Final = (
    "Fragua intentó resolver este issue y no lo logró, así que no abrió un PR. "
    "Lo deja para que decida una persona."
)
DATA_CHANGE: Final = (
    "Fragua tiene una propuesta para este issue, pero cambia el esquema o los datos de una base "
    "({files}). Esos cambios no se proponen como PR: los revisa una persona. La propuesta quedó "
    "guardada en la máquina donde corre Fragua: `fragua proposals {repo}`."
)
OPENED: Final = "Fragua abrió el PR #{number} en borrador."
UPDATED: Final = "Fragua actualizó el PR #{number} con una propuesta nueva."
REVIEW: Final = "Falta que lo revise una persona."
CI_PASSED: Final = "La CI del repo pasó."
CI_FLAKY: Final = (
    "La CI falló una vez y pasó al repetirla sin cambios: puede haber un test inestable."
)
CI_NONE: Final = "El repo no tiene CI para los PRs: solo lo verificó Fragua."
CI_FAILED: Final = (
    "La CI del repo falló, también al repetirla sin cambios. Lo deja para que decida una persona."
)
CI_TIMEOUT: Final = "La CI del repo no terminó a tiempo. Lo deja para que decida una persona."
RERUN: Final = "Volver a correr la CI"
_LISTED_CHECKS: Final = 10


def _failed_checks(run: CiRun) -> str:
    lines = [
        f"- {printable(check.name)}" + (f": {check.url}" if check.url else "")
        for check in run.failed[:_LISTED_CHECKS]
    ]
    return quiet_mentions("\n".join(lines))


@dataclass(frozen=True)
class Coding:
    solve: Callable[[Job], Solution]
    wait_ci: Callable[[str, str], CiRun]
    """Espera la CI del repo sobre un commit y dice cómo terminó."""
    notify: Callable[[str], None]

    def work(self, job: Job) -> None:
        solution = self.solve(job)
        proposal = solution.proposal
        outcome = proposal.outcome
        issue = job.issue
        report = render(proposal)
        if outcome.status is not Result.SOLVED:
            issue.comment(for_github(f"{NOT_SOLVED}\n\n{report}"))
            issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
            issue.save(Status.NEEDS_HUMAN_DECISION, {"reason": outcome.status.value})
            self.notify(f"{job.repo.name}#{issue.number}: no se resolvió; queda para una persona.")
            return
        if data := stacks.changes_data(outcome.files):
            names = ", ".join(f"`{printable(path)}`" for path in data[:5])
            issue.comment(DATA_CHANGE.format(files=names, repo=job.repo.name))
            issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
            issue.save(Status.NEEDS_HUMAN_DECISION, {"reason": "data_change"})
            self.notify(
                f"{job.repo.name}#{issue.number}: la propuesta cambia datos o el esquema; "
                "no abro PR."
            )
            return
        base_tree = git(solution.source, "rev-parse", f"{proposal.commit}^{{tree}}").strip()
        tree = outcome.attempts[-1].tree
        title = printable(" ".join(proposal.issue.title.split()))
        branch = branch_for(issue.number, title)
        commit = issue.push(
            branch,
            proposal.commit,
            base_tree,
            f"{title} (#{issue.number})",
            tree_changes(solution.source, base_tree, tree),
            outcome.diff,
        )
        pull = issue.open_draft(
            branch, solution.base_branch, title, for_github(report, f"\nCloses #{issue.number}\n")
        )
        draft = "" if pull.draft else " (el repo no admite borradores: quedó como PR común)"
        self.notify(f"Abrí el PR {pull.url}{draft}. Espero la CI del repo…")
        ci = self.wait_ci(job.repo.name, commit)
        flaky = False
        if ci.result is CiResult.FAILED:
            # Puede ser un test inestable: se repite una vez, sobre el mismo código.
            self.notify("La CI falló. La vuelvo a correr una vez, sin cambios…")
            commit = issue.push(branch, commit, tree, RERUN, (), "")
            first, ci = ci, self.wait_ci(job.repo.name, commit)
            flaky = ci.result is CiResult.PASSED
            if flaky:
                failing: list[JsonValue] = [check.name for check in first.failed]
                issue.run.emit("ci_flaky", {"checks": failing[:_LISTED_CHECKS]})
        opened = (UPDATED if pull.reused else OPENED).format(number=pull.number)
        record: dict[str, JsonValue] = {
            "pull": pull.number,
            "branch": branch,
            "commit": commit,
            "ci": ci.result.value,
        }
        if ci.result in (CiResult.FAILED, CiResult.TIMEOUT):
            failed = ci.result is CiResult.FAILED
            text = CI_FAILED if failed else CI_TIMEOUT
            listing = f"\n\n{_failed_checks(ci)}" if failed and ci.failed else ""
            issue.comment(f"{opened} {text}{listing}")
            issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
            reason = "ci_failed" if failed else "ci_timeout"
            issue.save(Status.NEEDS_HUMAN_DECISION, {**record, "reason": reason})
            what = "falló" if failed else "no terminó a tiempo"
            self.notify(f"{job.repo.name}#{issue.number}: la CI {what}; queda para una persona.")
            return
        note = CI_FLAKY if flaky else CI_NONE if ci.result is CiResult.NONE else CI_PASSED
        issue.comment(f"{opened} {note} {REVIEW}")
        issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
        issue.save(Status.NEEDS_HUMAN_APPROVAL, {**record, "flaky": flaky})
        self.notify(f"{job.repo.name}#{issue.number}: {note} Queda para que lo revises.")
