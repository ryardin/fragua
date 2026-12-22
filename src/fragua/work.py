"""Trabajo sobre un issue tomado: el Coder propone; Fragua abre el PR o lo deja a una persona.

- Propuesta aceptada: commit en la rama `agent/<n>-<slug>`, PR en borrador con `Closes #n` y el
  issue en `needs-human-approval`.
- Propuesta que toca el esquema o los datos de una base: no se abre PR. Queda la propuesta local
  y el issue pasa a `needs-human-decision`.
- Sin propuesta aceptada: el informe va como comentario y el issue pasa a `needs-human-decision`.

Con el PR abierto, Fragua espera la CI del repo. Si falla, la repite una vez sin cambios, por si
hay un test inestable. Si sigue fallando, el Coder la corrige con el log, hasta `max_pr_retries`
veces; cada corrección es un commit nuevo en el PR.
"""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from fragua import stacks
from fragua.app.checks import Check, CiResult, CiRun
from fragua.app.pulls import FileChange
from fragua.coder.agent import Status as Result
from fragua.errors import FraguaError
from fragua.gitio import git, git_bytes
from fragua.proposals import Proposal, printable, render
from fragua.run import Job
from fragua.state.labels import Status

_SLUG_LENGTH: Final = 40
_MAX_BODY: Final = 60_000
"""GitHub acepta hasta 65 536 caracteres en el cuerpo de un PR o un comentario."""


class NoBudget(FraguaError):
    """No queda presupuesto para el issue."""


@dataclass(frozen=True)
class Retry:
    """Lo que necesita el Coder para corregir su propuesta después de una falla de la CI."""

    tree: str
    """La propuesta anterior, tal como está en el PR."""
    ci_log: str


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
    "La CI del repo falló, también al repetirla sin cambios, y no quedan correcciones "
    "(`coder.max_pr_retries`). Lo deja para que decida una persona."
)
CI_TIMEOUT: Final = "La CI del repo no terminó a tiempo. Lo deja para que decida una persona."
NOT_FIXED: Final = (
    "La CI del repo falló y el Coder no logró corregirla. Lo deja para que decida una persona."
)
NO_BUDGET: Final = (
    "La CI del repo falló y se agotó el presupuesto de este issue antes de corregirla. "
    "Lo deja para que decida una persona."
)
NO_BUDGET_START: Final = (
    "No queda presupuesto para este issue, así que Fragua no lo trabajó. "
    "Lo deja para que decida una persona."
)
RERUN: Final = "Volver a correr la CI"
FIX: Final = "Corregir lo que falló en la CI (#{number})"
_LISTED_CHECKS: Final = 10
_LOGGED_CHECKS: Final = 3
_FIX_SUMMARY: Final = 300


def _failed_checks(run: CiRun) -> str:
    lines = [
        f"- {printable(check.name)}" + (f": {check.url}" if check.url else "")
        for check in run.failed[:_LISTED_CHECKS]
    ]
    return quiet_mentions("\n".join(lines))


def _names(run: CiRun) -> str:
    return ", ".join(printable(check.name) for check in run.failed[:_LISTED_CHECKS])


@dataclass
class _Pull:
    """El PR abierto y su último commit."""

    branch: str
    commit: str
    tree: str
    number: int
    opened: str
    """Cómo empieza cada comentario: "Fragua abrió el PR #n en borrador"."""
    retries: int = 0
    history: list[str] = field(default_factory=list[str])

    def record(self, ci: CiRun) -> dict[str, JsonValue]:
        return {
            "pull": self.number,
            "branch": self.branch,
            "commit": self.commit,
            "ci": ci.result.value,
            "retries": self.retries,
        }


@dataclass(frozen=True)
class Coding:
    solve: Callable[[Job, Retry | None], Solution]
    """Corre el Coder: desde el issue, o corrigiendo la propuesta anterior."""
    wait_ci: Callable[[str, str], CiRun]
    """Espera la CI del repo sobre un commit y dice cómo terminó."""
    read_log: Callable[[str, Check], str]
    notify: Callable[[str], None]
    max_retries: int = 2

    def work(self, job: Job) -> None:
        try:
            solution = self.solve(job, None)
        except NoBudget:
            job.issue.comment(NO_BUDGET_START)
            self._to_person(job, {"reason": "no_budget"}, "no queda presupuesto")
            return
        proposal = solution.proposal
        outcome = proposal.outcome
        issue = job.issue
        report = render(proposal)
        if outcome.status is not Result.SOLVED:
            issue.comment(for_github(f"{NOT_SOLVED}\n\n{report}"))
            self._to_person(job, {"reason": outcome.status.value}, "no se resolvió")
            return
        if self._changes_data(job, outcome.files, {}):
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
        ending = f"\nCloses #{issue.number}\n"
        pull = issue.open_draft(branch, solution.base_branch, title, for_github(report, ending))
        draft = "" if pull.draft else " (el repo no admite borradores: quedó como PR común)"
        self.notify(f"Abrí el PR {pull.url}{draft}. Espero la CI del repo…")
        opened = (UPDATED if pull.reused else OPENED).format(number=pull.number)
        state = _Pull(branch, commit, tree, pull.number, opened)
        ci, flaky = self._wait(job, state, rerun=True)
        while ci.result is CiResult.FAILED:
            if state.retries >= self.max_retries:
                self._give_up(job, state, ci, CI_FAILED, "ci_failed")
                return
            fixed = self._fix(job, state, ci)
            if fixed is None:
                return
            # El cuerpo del PR pasa a ser el informe de la corrección.
            issue.open_draft(
                branch, solution.base_branch, title, for_github(render(fixed.proposal), ending)
            )
            ci, _ = self._wait(job, state, rerun=False)
        if ci.result is CiResult.TIMEOUT:
            self._give_up(job, state, ci, CI_TIMEOUT, "ci_timeout")
            return
        note = CI_FLAKY if flaky else CI_NONE if ci.result is CiResult.NONE else CI_PASSED
        fixes = f"\n\nCorrecciones:\n{_history(state)}" if state.history else ""
        issue.comment(for_github(f"{state.opened} {note} {REVIEW}{fixes}"))
        issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
        issue.save(Status.NEEDS_HUMAN_APPROVAL, {**state.record(ci), "flaky": flaky})
        self.notify(f"{job.repo.name}#{issue.number}: {note} Queda para que lo revises.")

    def _wait(self, job: Job, state: _Pull, *, rerun: bool) -> tuple[CiRun, bool]:
        """Espera la CI. Con `rerun`, si falla la repite una vez: puede ser un test inestable."""
        ci = self.wait_ci(job.repo.name, state.commit)
        if ci.result is not CiResult.FAILED or not rerun:
            return ci, False
        self.notify("La CI falló. La vuelvo a correr una vez, sin cambios…")
        state.commit = job.issue.push(state.branch, state.commit, state.tree, RERUN, (), "")
        first, ci = ci, self.wait_ci(job.repo.name, state.commit)
        flaky = ci.result is CiResult.PASSED
        if flaky:
            failing: list[JsonValue] = [check.name for check in first.failed]
            job.issue.run.emit("ci_flaky", {"checks": failing[:_LISTED_CHECKS]})
        return ci, flaky

    def _fix(self, job: Job, state: _Pull, ci: CiRun) -> Solution | None:
        """Una corrección del Coder con el log de la CI. None si no la logró: ya se avisó."""
        issue = job.issue
        state.retries += 1
        state.history.append(f"{state.retries}. Falló {_names(ci)}.")
        self.notify(
            f"La CI falló. El Coder lo corrige con el log "
            f"(corrección {state.retries} de {self.max_retries})…"
        )
        issue.run.emit("pr_retry", {"retry": state.retries, "checks": _names(ci)})
        logs = "\n\n".join(
            f"Check `{check.name}`:\n{self.read_log(job.repo.name, check)}"
            for check in ci.failed[:_LOGGED_CHECKS]
        )
        try:
            fixed = self.solve(job, Retry(state.tree, logs))
        except NoBudget:
            self._give_up(job, state, ci, NO_BUDGET, "no_budget")
            return None
        outcome = fixed.proposal.outcome
        tree = outcome.attempts[-1].tree if outcome.attempts else state.tree
        if outcome.status is not Result.SOLVED or tree == state.tree:
            self._give_up(job, state, ci, NOT_FIXED, "not_fixed")
            return None
        if self._changes_data(job, outcome.files, state.record(ci)):
            return None
        state.commit = issue.push(
            state.branch,
            state.commit,
            state.tree,
            FIX.format(number=issue.number),
            tree_changes(fixed.source, state.tree, tree),
            outcome.diff,
        )
        state.tree = tree
        summary = " ".join(outcome.detail.split())[:_FIX_SUMMARY]
        state.history[-1] += f" El Coder lo corrigió: {summary}"
        return fixed

    def _changes_data(self, job: Job, files: tuple[str, ...], record: dict[str, JsonValue]) -> bool:
        data = stacks.changes_data(files)
        if not data:
            return False
        names = ", ".join(f"`{printable(path)}`" for path in data[:5])
        job.issue.comment(DATA_CHANGE.format(files=names, repo=job.repo.name))
        self._to_person(job, {**record, "reason": "data_change"}, "cambia datos o el esquema")
        return True

    def _give_up(self, job: Job, state: _Pull, ci: CiRun, text: str, reason: str) -> None:
        listing = f"\n\n{_failed_checks(ci)}" if ci.failed else ""
        history = f"\n\nCorrecciones:\n{_history(state)}" if state.history else ""
        job.issue.comment(for_github(f"{state.opened} {text}{listing}{history}"))
        self._to_person(job, {**state.record(ci), "reason": reason}, "la CI no pasa")

    def _to_person(self, job: Job, record: dict[str, JsonValue], why: str) -> None:
        job.issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
        job.issue.save(Status.NEEDS_HUMAN_DECISION, record)
        self.notify(f"{job.repo.name}#{job.issue.number}: {why}; queda para una persona.")


def _history(state: _Pull) -> str:
    return "\n".join(state.history)
