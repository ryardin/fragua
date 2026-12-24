"""Trabajo sobre un issue tomado: el Coder propone; Fragua abre el PR o lo deja a una persona.

- Propuesta aceptada: commit en la rama `agent/<n>-<slug>`, PR en borrador con `Closes #n` y el
  issue en `needs-human-approval`.
- Propuesta que toca el esquema o los datos de una base: no se abre PR. Queda la propuesta local
  y el issue pasa a `needs-human-decision`.
- Sin propuesta aceptada: el informe va como comentario y el issue pasa a `needs-human-decision`.

Con el PR abierto, Fragua espera la CI del repo. Si falla, la repite una vez sin cambios, por si
hay un test inestable. Si sigue fallando, el Coder la corrige con el log, hasta `max_pr_retries`
veces; cada corrección es un commit nuevo en el PR. Los controles de Fragua se publican en cada
commit como checks `fragua/...`; si alguno falla, el Coder también lo corrige. Con la CI en verde
revisa el Reviewer, otro modelo: publica una review de comentario y, si bloquea, el Coder corrige
con el mismo contador.

Después de cada paso queda un checkpoint. Si Fragua se detiene, al volver retoma desde ahí: el
Coder sigue con su cambio a medias, o el PR se pone al día con la base y se verifica de nuevo
antes de seguir. Si ya no aplica o no pasa la verificación, el Coder lo corrige como con la CI.
Si el checkpoint es muy viejo, o la base cambió mucho donde toca la propuesta, se archiva y el
trabajo empieza de nuevo desde el issue.
"""

import re
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, JsonValue, ValidationError

from fragua import stacks
from fragua.app.checks import Check, CiResult, CiRun
from fragua.app.pulls import FileChange, Merge, PullState
from fragua.coder.agent import Previous
from fragua.coder.agent import Status as Result
from fragua.coder.tools import tail
from fragua.coder.verify import Verification
from fragua.controls import CONCLUSIONS, Finding, changed_paths, describe, evidence, failed, review
from fragua.decision import FileStat, Package
from fragua.decision import render as package
from fragua.errors import Cancelled, FraguaError
from fragua.gitio import GitError, git, git_bytes
from fragua.merge import approval, same_change
from fragua.policy import (
    SENSITIVE,
    Classification,
    Evidence,
    Sensitive,
    as_finding,
    classify,
    sensitive,
)
from fragua.proposals import Proposal, printable, render
from fragua.review import Review, publication, signals
from fragua.review import evidence as blocking
from fragua.run import Job
from fragua.state.labels import Status
from fragua.state.store import Checkpoint

_SLUG_LENGTH: Final = 40
_MAX_BODY: Final = 60_000
"""GitHub acepta hasta 65 536 caracteres en el cuerpo de un PR o un comentario."""


class NoBudget(FraguaError):
    """No queda presupuesto para el issue."""


@dataclass(frozen=True)
class Retry:
    """El Coder vuelve sobre su trabajo: lo corrige, lo sigue o lo rehace."""

    base: str
    """La versión del repo sobre la que trabaja."""
    tree: str | None
    """Desde dónde sigue: su propuesta anterior sobre `base`, o None para empezar de `base`."""
    previous: Previous
    evidence: str = ""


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
REVIEW: Final = "Falta que lo apruebe una persona autorizada; con la aprobación, Fragua lo integra."
MERGED_OUTSIDE: Final = "El PR #{number} se integró por fuera de Fragua."
CLOSED_WAITING: Final = (
    "El PR #{number} se cerró sin integrar. Lo deja para que decida una persona."
)
INTEGRATED: Final = "Fragua integró el PR #{number}, aprobado por {user}."
STALE_APPROVAL: Final = (
    "La aprobación de {user} era para otro código: el diff del PR cambió desde entonces. "
    "Para que Fragua lo integre, hace falta aprobarlo de nuevo."
)
REFUSED: Final = (
    "GitHub no dejó integrar el PR #{number}{why}. Lo deja para que decida una persona."
)
BASE_MOVING: Final = (
    "La rama {branch} cambió varias veces mientras Fragua integraba el PR #{number}. "
    "Lo vuelve a intentar en la próxima vuelta."
)
QUEUED: Final = (
    "Fragua puso el PR #{number}, aprobado por {user}, en la merge queue. "
    "GitHub lo integra cuando pase la verificación con lo que entra antes."
)
INTEGRATED_QUEUE: Final = "GitHub integró el PR #{number} desde la merge queue."
LEFT_QUEUE: Final = "El PR #{number} salió de la merge queue: {reason}."
LEFT_QUEUE_NO_RETRIES: Final = (
    " No quedan correcciones (`coder.max_pr_retries`). Lo deja para que decida una persona."
)
_MERGE_TRIES: Final = 3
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
FIX_CONTROLS: Final = "Corregir lo que marcaron los controles de Fragua (#{number})"
CONTROLS_FAILED: Final = (
    "Los controles de Fragua marcaron problemas y no quedan correcciones "
    "(`coder.max_pr_retries`). Lo deja para que decida una persona."
)
CONTROLS_NOT_FIXED: Final = (
    "Los controles de Fragua marcaron problemas y el Coder no logró corregirlos. "
    "Lo deja para que decida una persona."
)
CONTROLS_NO_BUDGET: Final = (
    "Los controles de Fragua marcaron problemas y se agotó el presupuesto de este issue antes "
    "de corregirlos. Lo deja para que decida una persona."
)
REVIEW_BLOCKED: Final = (
    "El Reviewer bloqueó el PR y no quedan correcciones (`coder.max_pr_retries`). "
    "Lo deja para que decida una persona."
)
REVIEW_NOT_FIXED: Final = (
    "El Reviewer bloqueó el PR y el Coder no lo corrigió. Lo deja para que decida una persona."
)
REVIEW_NO_BUDGET: Final = (
    "El Reviewer bloqueó el PR y se agotó el presupuesto de este issue antes de corregirlo. "
    "Lo deja para que decida una persona."
)
BLOCKS: Final = "el Reviewer bloquea el PR"
FIX_REVIEW: Final = "Corregir lo que bloqueó el Reviewer (#{number})"
REVIEWED: Final = "El Reviewer no encontró bloqueos."
REVIEWED_RISKS: Final = "El Reviewer no encontró bloqueos; marcó {risks}: miralos en su revisión."
LEVEL: Final = (
    "{title}. El paquete para decidir está en el PR #{number} "
    "(y cada motivo, en el check `fragua/risk-level`)."
)
NOT_REVIEWED: Final = (
    "No hubo revisión del Reviewer: no pudo terminar. El motivo quedó donde corre Fragua."
)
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


UPDATE: Final = "Actualizar con {branch}"
REDO: Final = "Rehacer sobre la versión actual de {branch} (#{number})"
PULL_MERGED: Final = "El PR #{number} se integró mientras Fragua estaba detenida."
PULL_CLOSED: Final = (
    "El PR #{number} se cerró sin integrar mientras Fragua estaba detenida. "
    "Lo deja para que decida una persona."
)
STALE_NO_RETRIES: Final = (
    "El repo cambió mientras Fragua estaba detenida y la propuesta ya no sirve sobre la versión "
    "actual, pero no quedan correcciones (`coder.max_pr_retries`). "
    "Lo deja para que decida una persona."
)
STALE_NOT_FIXED: Final = (
    "El repo cambió mientras Fragua estaba detenida, la propuesta ya no sirve sobre la versión "
    "actual y el Coder no logró rehacerla. Lo deja para que decida una persona."
)
STALE_NO_BUDGET: Final = (
    "El repo cambió mientras Fragua estaba detenida y se agotó el presupuesto de este issue antes "
    "de rehacer la propuesta. Lo deja para que decida una persona."
)
ARCHIVED: Final = (
    "Fragua archivó el avance que había guardado de este issue: {why}. "
    "Empieza de nuevo desde el issue."
)
ARCHIVED_OLD: Final = "tenía {days} días (`checkpoints.max_age_days`)"
ARCHIVED_MOVED: Final = (
    "desde entonces `{branch}` tiene {count} commits nuevos en los archivos que cambiaba "
    "(`checkpoints.max_base_commits`)"
)
ARCHIVED_PULL: Final = " La propuesta anterior queda en el historial del PR: {url}"
ARCHIVED_LOCAL: Final = (
    " Lo archivado queda en la máquina donde corre Fragua: aparece en `fragua summary`."
)
_IDENTITY: Final = {
    "GIT_AUTHOR_NAME": "Fragua",
    "GIT_AUTHOR_EMAIL": "fragua@localhost",
    "GIT_COMMITTER_NAME": "Fragua",
    "GIT_COMMITTER_EMAIL": "fragua@localhost",
}


class Phase(StrEnum):
    CODING = "coding"
    """El Coder trabajaba y todavía no había PR."""
    PULL = "pull"
    """El PR estaba abierto: esperando la CI o corrigiéndola."""


class Saved(BaseModel):
    """El checkpoint de un issue: lo justo para retomarlo sin la memoria de la corrida."""

    version: Literal[1] = 1
    phase: Phase
    base: str
    """Commit de la base sobre el que está hecha la propuesta."""
    base_branch: str
    tree: str
    """La propuesta, como árbol de la copia del repo."""
    diff: str
    """La misma propuesta como diff, por si la copia ya no tiene el árbol."""
    title: str = ""
    branch: str = ""
    commit: str = ""
    """Último commit del PR."""
    pull: int = 0
    opened: str = ""
    retries: int = 0
    history: list[str] = []


def _load(checkpoint: Checkpoint | None) -> Saved | None:
    if checkpoint is None or not checkpoint.data:
        return None
    try:
        return Saved.model_validate(checkpoint.data)
    except ValidationError:
        # De otra versión de Fragua o dañado: se empieza desde el issue.
        return None


def _exists(source: Path, name: str) -> bool:
    try:
        git(source, "cat-file", "-e", name)
    except GitError:
        return False
    return True


def tree_of(source: Path, commit: str) -> str:
    return git(source, "rev-parse", f"{commit}^{{tree}}").strip()


def stats(source: Path, base: str, tree: str) -> tuple[FileStat, ...]:
    """Líneas agregadas y quitadas en cada archivo; los binarios, sin cuenta."""
    raw = git(source, "diff-tree", "-r", "-z", "--no-renames", "--numstat", base, tree)
    found: list[FileStat] = []
    for entry in raw.split("\0"):
        if not entry:
            continue
        added, removed, path = entry.split("\t", 2)
        if added == "-":
            found.append(FileStat(path, None, None))
        else:
            found.append(FileStat(path, int(added), int(removed)))
    return tuple(found)


def patch(source: Path, base: str, tree: str) -> str:
    """La propuesta como diff de `git apply`, igual en cualquier máquina."""
    options = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text", "--binary")
    prefixes = ("--src-prefix=a/", "--dst-prefix=b/")
    return git_bytes(source, "diff", *options, *prefixes, base, tree, "--").decode()


def _applied(source: Path, base: str, diff: str) -> str | None:
    with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        try:
            git(source, "read-tree", base, env=env)
            git_bytes(source, "apply", "--cached", "--binary", env=env, stdin=diff.encode())
        except GitError:
            return None
        return git(source, "write-tree", env=env).strip()


def _proposal_tree(source: Path, base: str, tree: str, diff: str) -> str | None:
    return tree if _exists(source, f"{tree}^{{tree}}") else _applied(source, base, diff)


def changed_since(source: Path, base: str, head: str, tree: str, diff: str) -> int:
    """Commits de la base, desde `base` hasta `head`, que tocan los archivos de la propuesta."""
    if not _exists(source, f"{base}^{{commit}}"):
        return 0
    found = _proposal_tree(source, base, tree, diff)
    if found is None:
        return 0
    files = git(source, "diff", "--name-only", "-z", "--no-renames", base, found).split("\0")[:-1]
    if not files:
        return 0
    return int(git(source, "rev-list", "--count", f"{base}..{head}", "--", *files))


def rebase(source: Path, old: str, new: str, tree: str, diff: str) -> str | None:
    """La propuesta hecha sobre `old`, aplicada sobre `new`. None si hay conflictos.

    Si la copia ya no tiene el árbol de la propuesta, la rearma con el diff.
    """
    if not _exists(source, f"{old}^{{commit}}"):
        return None
    found = _proposal_tree(source, old, tree, diff)
    if found is None or old == new:
        return found
    proposal = git(source, "commit-tree", found, "-p", old, "-m", "propuesta", env=_IDENTITY)
    merged = git_bytes(
        source,
        "merge-tree",
        "--write-tree",
        "--no-messages",
        f"--merge-base={old}",
        new,
        proposal.strip(),
        accept=(0, 1),
    )
    lines = merged.decode().split()
    # Sin conflictos, la única línea es el árbol; con conflictos le siguen los archivos.
    return lines[0] if len(lines) == 1 else None


@dataclass
class _Pull:
    """El PR abierto, su último commit y cómo llegó hasta ahí."""

    base: str
    base_branch: str
    title: str
    branch: str
    commit: str
    tree: str
    number: int
    opened: str
    """Cómo empieza cada comentario: "Fragua abrió el PR #n en borrador"."""
    retries: int = 0
    history: list[str] = field(default_factory=list[str])
    source: Path | None = None
    """La copia del repo de esta corrida. None recién retomado, hasta que se actualiza."""
    diff: str = ""
    findings: tuple[Finding, ...] = ()
    """Los controles de Fragua sobre el último commit."""

    @classmethod
    def of(cls, saved: Saved) -> "_Pull":
        return cls(
            saved.base,
            saved.base_branch,
            saved.title,
            saved.branch,
            saved.commit,
            saved.tree,
            saved.pull,
            saved.opened,
            saved.retries,
            list(saved.history),
            diff=saved.diff,
        )

    def saved(self) -> Saved:
        if self.source is not None:
            self.diff = patch(self.source, tree_of(self.source, self.base), self.tree)
        return Saved(
            phase=Phase.PULL,
            base=self.base,
            base_branch=self.base_branch,
            tree=self.tree,
            diff=self.diff,
            title=self.title,
            branch=self.branch,
            commit=self.commit,
            pull=self.number,
            opened=self.opened,
            retries=self.retries,
            history=list(self.history),
        )

    def record(self, ci: CiRun | None) -> dict[str, JsonValue]:
        return {
            "pull": self.number,
            "branch": self.branch,
            "commit": self.commit,
            "ci": ci.result.value if ci else None,
            "retries": self.retries,
        }


def _unavailable(*args: object) -> object:
    raise FraguaError("esta corrida no puede retomar trabajo")


@dataclass(frozen=True)
class Coding:
    solve: Callable[[Job, Retry | None], Solution]
    """Corre el Coder: desde el issue, o volviendo sobre su trabajo anterior."""
    wait_ci: Callable[[str, str], CiRun]
    """Espera la CI del repo sobre un commit y dice cómo terminó."""
    read_log: Callable[[str, Check], str]
    notify: Callable[[str], None]
    max_retries: int = 2
    latest: Callable[[Job], tuple[Path, str]] = _unavailable  # pyright: ignore[reportAssignmentType]
    """Actualiza la copia del repo: dónde está y el commit actual de la base."""
    verify: Callable[[Job, str, str], Verification] = _unavailable  # pyright: ignore[reportAssignmentType]
    """Verifica una propuesta (un árbol) sobre un commit de la base, sin el modelo."""
    max_age: timedelta = timedelta(days=14)
    """Un checkpoint más viejo se archiva."""
    max_base_commits: int = 20
    """También si la base tiene más commits nuevos que estos en los archivos de la propuesta."""
    review: Callable[[Job, Path, str, str, Verification], tuple[Finding, ...]] = (
        lambda job, source, base, tree, verified: review(
            source, base, tree, verified.coverage, generated=verified.codegen
        )
    )
    """Los controles de Fragua sobre una propuesta (árbol) hecha sobre otro árbol."""
    reviewer: Callable[[Job, Path, str, str, str], Review] | None = None
    """El Reviewer: recibe la copia, el commit base, el diff y lo que dijeron controles y CI."""
    spent: Callable[[Job], Decimal | None] = lambda job: None
    """Lo gastado en el issue, para el paquete de decisión."""
    fetch: Callable[[Job, Path, tuple[str, ...]], None] = lambda job, source, commits: None
    """Trae a la copia commits del PR que no tenga, como el que vio quien aprobó."""
    same: Callable[[Path, str, str, str], bool] = same_change
    """Si dos commits del PR tienen el mismo diff propio respecto de la base."""

    def work(self, job: Job) -> None:
        self._start(job, None)

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        saved = _load(checkpoint)
        where = f"{job.repo.name}#{job.issue.number}"
        if saved is None or checkpoint is None:
            self.notify(f"{where}: no había avance guardado; empiezo desde el issue.")
            self._start(job, None)
            return
        state = _Pull.of(saved) if saved.phase is Phase.PULL else None
        if state is not None and self._pull_ended(job, state):
            return
        age = job.issue.clock() - checkpoint.saved_at
        if age > self.max_age:
            self._archive(job, saved, "old", ARCHIVED_OLD.format(days=age.days))
            return
        source, head = self.latest(job)
        count = changed_since(source, saved.base, head, saved.tree, saved.diff)
        if count > self.max_base_commits:
            why = ARCHIVED_MOVED.format(branch=saved.base_branch, count=count)
            self._archive(job, saved, "moved", why)
            return
        if state is None:
            tree = rebase(source, saved.base, head, saved.tree, saved.diff)
            self.notify(f"{where}: el Coder sigue desde donde quedó…")
            if tree is None:
                self._start(job, Retry(head, None, Previous.CONFLICT, saved.diff))
            else:
                self._start(job, Retry(head, tree, Previous.PAUSED))
            return
        self.notify(f"{where}: retomo el PR #{state.number}…")
        if self._catch_up(job, state, source, head):
            self._follow(job, state, rerun=True)

    def integrate(self, job: Job, checkpoint: Checkpoint | None) -> None:
        """El PR esperaba aprobación y tiene novedades: se integró, se cerró o lo aprobaron."""
        issue = job.issue
        where = f"{job.repo.name}#{issue.number}"
        saved = _load(checkpoint)
        if saved is None or saved.phase is not Phase.PULL:
            self.notify(f"{where}: no hay un PR guardado para integrar.")
            return
        state = _Pull.of(saved)
        current = issue.state.item(issue.lease.key)
        data: dict[str, JsonValue] = dict(current.data) if current is not None else {}
        try:
            details = issue.pull_details(state.number)
            opened = details.state is PullState.OPEN
            reviews = issue.reviews(state.number) if opened else []
            queue = issue.queue(state.number) if opened else None
        except FraguaError as exc:
            # Solo leía: el issue sigue esperando y se mira de nuevo en la próxima vuelta.
            self.notify(f"{where}: no pude leer el PR #{state.number}: {exc}")
            return
        match details.state:
            case PullState.MERGED if data.get("queued"):
                issue.comment(INTEGRATED_QUEUE.format(number=state.number))
                issue.move(Status.NEEDS_HUMAN_APPROVAL, Status.DONE)
                issue.save(Status.DONE, {**data, "reason": "merged"})
                issue.forget()
                self._delete_branch(job, state)
                self.notify(f"{where}: GitHub integró el PR #{state.number} desde la cola.")
                return
            case PullState.MERGED:
                issue.comment(MERGED_OUTSIDE.format(number=state.number))
                issue.move(Status.NEEDS_HUMAN_APPROVAL, Status.DONE)
                issue.save(Status.DONE, {**data, "reason": "merged_outside"})
                issue.forget()
                self.notify(f"{where}: el PR #{state.number} se integró por fuera de Fragua.")
                return
            case PullState.CLOSED:
                issue.comment(CLOSED_WAITING.format(number=state.number))
                issue.move(Status.NEEDS_HUMAN_APPROVAL, Status.IN_PROGRESS)
                self._to_person(job, {**data, "reason": "pull_closed"}, "se cerró el PR")
                return
            case PullState.OPEN:
                pass
        if data.get("queued") and queue is not None:
            if queue.queued:
                return
            if not self._left_queue(job, state, data, queue.removed or "sin motivo"):
                return
            # Ya no está en la cola: se guarda enseguida, para no contar la salida dos veces.
            data = {key: value for key, value in data.items() if key != "queued"}
            issue.save(Status.NEEDS_HUMAN_APPROVAL, data)
        found = approval(reviews, job.repo.allows)
        if found is None or data.get("approval_seen") == found.review:
            return
        self.notify(f"{where}: {found.user} aprobó el PR #{state.number}. Lo integro…")
        issue.move(Status.NEEDS_HUMAN_APPROVAL, Status.IN_PROGRESS)
        issue.save(Status.IN_PROGRESS, data)
        for _ in range(_MERGE_TRIES):
            source = self._update(job, state)
            if source is None:
                return
            self.fetch(job, source, (found.commit, state.commit))
            if not self.same(source, state.base, found.commit, state.commit):
                issue.comment(for_github(STALE_APPROVAL.format(user=found.user)), on=state.number)
                issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
                issue.save(Status.NEEDS_HUMAN_APPROVAL, {**data, "approval_seen": found.review})
                self.notify(f"{where}: la aprobación era para otro código; espera otra.")
                return
            if queue is not None and queue.enabled:
                # La cola verifica el PR junto con lo que entra antes que él.
                issue.ready(state.number)
                merged = issue.enqueue(state.number, state.commit)
            else:
                # Solo con la rama al día: si la base avanzó mientras tanto, se actualiza de nuevo.
                if self.latest(job)[1] != state.base:
                    continue
                issue.ready(state.number)
                title = f"{state.title} (#{issue.number})"
                merged = issue.merge(state.number, state.commit, title)
            match merged.result:
                case Merge.QUEUED:
                    issue.comment(QUEUED.format(number=state.number, user=found.user))
                    issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
                    queued = {"queued": state.commit, "approved_by": found.user}
                    issue.save(Status.NEEDS_HUMAN_APPROVAL, {**data, **queued})
                    self.notify(f"{where}: el PR #{state.number} quedó en la merge queue.")
                    return
                case Merge.MERGED:
                    issue.comment(INTEGRATED.format(number=state.number, user=found.user))
                    issue.move(Status.IN_PROGRESS, Status.DONE)
                    record = {**data, "reason": "merged", "approved_by": found.user}
                    issue.save(Status.DONE, {**record, "commit": state.commit})
                    issue.forget()
                    self._delete_branch(job, state)
                    self.notify(f"{where}: integré el PR #{state.number}.")
                    return
                case Merge.MOVED:
                    # Alguien cambió el PR mientras tanto: hace falta volver a aprobarlo.
                    issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
                    issue.save(Status.NEEDS_HUMAN_APPROVAL, data)
                    self.notify(f"{where}: el PR cambió mientras lo integraba; espera.")
                    return
                case Merge.REFUSED:
                    why = f": {merged.message}" if merged.message else ""
                    issue.comment(
                        for_github(REFUSED.format(number=state.number, why=printable(why)))
                    )
                    self._to_person(
                        job, {**data, "reason": "merge_refused"}, "GitHub no dejó integrarlo"
                    )
                    return
        issue.comment(BASE_MOVING.format(branch=state.base_branch, number=state.number))
        issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
        issue.save(Status.NEEDS_HUMAN_APPROVAL, data)

    def _left_queue(self, job: Job, state: _Pull, data: dict[str, JsonValue], reason: str) -> bool:
        """El PR salió de la merge queue: cuenta como una corrección. False si no quedan."""
        issue = job.issue
        text = LEFT_QUEUE.format(number=state.number, reason=printable(reason))
        if state.retries >= self.max_retries:
            issue.comment(for_github(text + LEFT_QUEUE_NO_RETRIES))
            issue.move(Status.NEEDS_HUMAN_APPROVAL, Status.IN_PROGRESS)
            self._to_person(job, {**data, "reason": "left_queue"}, "salió de la merge queue")
            return False
        state.retries += 1
        state.history.append(f"{state.retries}. {text}")
        job.issue.run.emit("pr_retry", {"retry": state.retries, "previous": "queue"})
        issue.comment(for_github(text))
        self._keep(job, state)
        return True

    def _delete_branch(self, job: Job, state: _Pull) -> None:
        try:
            job.issue.delete_branch(state.branch)
        except FraguaError as exc:
            self.notify(f"No pude borrar la rama {state.branch}: {exc}")

    def _update(self, job: Job, state: _Pull) -> Path | None:
        """El PR sobre la base actual, verificado y con la CI en verde. Devuelve la copia del repo.

        None si no quedó así: siguió el camino de siempre (correcciones, Reviewer, paquete) y ya
        terminó donde corresponde, con una aprobación que ya no vale para el código nuevo.
        """
        source, head = self.latest(job)
        state.source = source
        if head == state.base:
            return source
        self.notify(f"La rama {state.base_branch} avanzó: actualizo el PR #{state.number}…")
        if not self._catch_up(job, state, source, head):
            return None
        ci, _ = self._wait(job, state, rerun=True)
        if ci.result in (CiResult.PASSED, CiResult.NONE) and not failed(state.findings):
            return source
        self._follow(job, state, rerun=False)
        return None

    def _pull_ended(self, job: Job, state: _Pull) -> bool:
        """El PR se integró o se cerró mientras Fragua estaba detenida: ya no se sigue."""
        issue = job.issue
        where = f"{job.repo.name}#{issue.number}"
        match issue.pull_state(state.number):
            case PullState.MERGED:
                issue.comment(PULL_MERGED.format(number=state.number))
                issue.move(Status.IN_PROGRESS, Status.DONE)
                issue.save(Status.DONE, {**state.record(None), "reason": "merged"})
                issue.forget()
                self.notify(f"{where}: el PR #{state.number} ya se integró.")
                return True
            case PullState.CLOSED:
                issue.comment(PULL_CLOSED.format(number=state.number))
                self._to_person(
                    job, {**state.record(None), "reason": "pull_closed"}, "se cerró el PR"
                )
                return True
            case PullState.OPEN:
                return False

    def _archive(self, job: Job, saved: Saved, reason: str, why: str) -> None:
        """El checkpoint ya no sirve: se aparta y el trabajo empieza de nuevo desde el issue."""
        issue = job.issue
        issue.archive(reason)
        issue.run.emit("checkpoint_archived", {"reason": reason, "phase": saved.phase.value})
        if saved.phase is Phase.PULL:
            url = f"https://github.com/{job.repo.name}/pull/{saved.pull}"
            link = ARCHIVED_PULL.format(url=url)
        else:
            link = ARCHIVED_LOCAL
        issue.comment(ARCHIVED.format(why=why) + link)
        self.notify(f"{job.repo.name}#{issue.number}: archivé el avance guardado ({why}).")
        self._start(job, None)

    def _start(self, job: Job, retry: Retry | None) -> None:
        try:
            solution = self.solve(job, retry)
        except NoBudget:
            job.issue.comment(NO_BUDGET_START)
            self._to_person(job, {"reason": "no_budget"}, "no queda presupuesto")
            return
        proposal = solution.proposal
        outcome = proposal.outcome
        issue = job.issue
        if isinstance(outcome.error, Cancelled):
            if outcome.tree and outcome.tree != tree_of(solution.source, proposal.commit):
                saved = Saved(
                    phase=Phase.CODING,
                    base=proposal.commit,
                    base_branch=solution.base_branch,
                    tree=outcome.tree,
                    diff=outcome.diff,
                )
                issue.keep(saved.model_dump(mode="json"))
            raise KeyboardInterrupt
        report = render(proposal)
        if outcome.status is not Result.SOLVED:
            issue.comment(for_github(f"{NOT_SOLVED}\n\n{report}"))
            self._to_person(job, {"reason": outcome.status.value}, "no se resolvió")
            return
        if self._changes_data(job, outcome.files, {}):
            return
        base_tree = tree_of(solution.source, proposal.commit)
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
            branch, solution.base_branch, title, for_github(report, _closes(issue.number))
        )
        draft = "" if pull.draft else " (el repo no admite borradores: quedó como PR común)"
        self.notify(f"Abrí el PR {pull.url}{draft}. Espero la CI del repo…")
        opened = (UPDATED if pull.reused else OPENED).format(number=pull.number)
        state = _Pull(
            proposal.commit,
            solution.base_branch,
            title,
            branch,
            commit,
            tree,
            pull.number,
            opened,
            source=solution.source,
            findings=proposal.controls,
        )
        self._publish(job, state)
        self._keep(job, state)
        self._follow(job, state, rerun=True)

    def _follow(self, job: Job, state: _Pull, *, rerun: bool) -> None:
        """Con el PR abierto: corrige lo que marquen los controles, espera la CI y termina."""
        issue = job.issue
        flaky, waited = False, False
        reviewed: Review | str | None = None
        while True:
            if failing := failed(state.findings):
                if state.retries >= self.max_retries:
                    self._give_up(job, state, None, CONTROLS_FAILED, "controls_failed", failing)
                    return
                self.notify(
                    f"Fallaron controles de Fragua. El Coder lo corrige "
                    f"(corrección {state.retries + 1} de {self.max_retries})…"
                )
                retry = Retry(state.base, state.tree, Previous.CONTROLS, evidence(failing))
                names = ", ".join(f"`{item.name}`" for item in failing)
                if not self._correct(job, state, retry, f"Falló {names}.", None):
                    return
                continue
            ci, first_flaky = self._wait(job, state, rerun=rerun and not waited)
            flaky = flaky or first_flaky
            waited = True
            if ci.result is CiResult.TIMEOUT:
                self._give_up(job, state, ci, CI_TIMEOUT, "ci_timeout")
                return
            if ci.result is not CiResult.FAILED:
                reviewed = self._review(job, state, ci)
                if not isinstance(reviewed, Review) or not reviewed.blocks:
                    break
                if state.retries >= self.max_retries:
                    self._give_up(job, state, None, REVIEW_BLOCKED, "review_blocked", why=BLOCKS)
                    return
                self.notify(
                    f"El Reviewer bloqueó el PR. El Coder lo corrige "
                    f"(corrección {state.retries + 1} de {self.max_retries})…"
                )
                retry = Retry(state.base, state.tree, Previous.REVIEW, blocking(reviewed))
                count = len(reviewed.blocks)
                found = f"{count} {'bloqueo' if count == 1 else 'bloqueos'}"
                note = f"El Reviewer bloqueó el PR ({found})."
                if not self._correct(job, state, retry, note, None):
                    return
                continue
            if state.retries >= self.max_retries:
                self._give_up(job, state, ci, CI_FAILED, "ci_failed")
                return
            self.notify(
                f"La CI falló. El Coder lo corrige con el log "
                f"(corrección {state.retries + 1} de {self.max_retries})…"
            )
            logs = "\n\n".join(
                f"Check `{check.name}`:\n{self.read_log(job.repo.name, check)}"
                for check in ci.failed[:_LOGGED_CHECKS]
            )
            retry = Retry(state.base, state.tree, Previous.CI, logs)
            if not self._correct(job, state, retry, f"Falló {_names(ci)}.", ci):
                return
        note = CI_FLAKY if flaky else CI_NONE if ci.result is CiResult.NONE else CI_PASSED
        outcome = note
        record: dict[str, JsonValue] = {**state.record(ci), "flaky": flaky}
        match reviewed:
            case Review():
                risks = len(reviewed.risks)
                listed = f"{risks} {'riesgo' if risks == 1 else 'riesgos'}"
                note += " " + (REVIEWED_RISKS.format(risks=listed) if risks else REVIEWED)
                record["review"] = {"risks": signals(reviewed)}  # pyright: ignore[reportArgumentType]
            case str():
                note += " " + NOT_REVIEWED
                record["review"] = {"error": reviewed}
            case None:
                pass
        level = self._classify(job, state, ci, reviewed)
        self._decide(job, state, level, outcome, reviewed)
        note += " " + LEVEL.format(title=level.title, number=state.number)
        record["risk"] = {
            "level": level.level.value,
            "blocked": level.blocked,
            "gates": [reason.rule for reason in level.gates],
            "signals": [reason.text for reason in level.signals],
        }
        fixes = f"\n\nCorrecciones:\n{_history(state)}" if state.history else ""
        issue.comment(for_github(f"{state.opened} {note} {REVIEW}{fixes}"))
        # Un borrador no se puede aprobar ni integrar.
        issue.ready(state.number)
        issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_APPROVAL)
        issue.save(Status.NEEDS_HUMAN_APPROVAL, record)
        self.notify(f"{job.repo.name}#{issue.number}: {note} Queda para que lo revises.")

    def _review(self, job: Job, state: _Pull, ci: CiRun) -> Review | str | None:
        """El Reviewer revisa el último commit y lo publica. Si no pudo revisar, el motivo."""
        if self.reviewer is None or state.source is None:
            return None
        self.notify("La CI pasó. Revisa el Reviewer…")
        source = state.source
        diff = patch(source, tree_of(source, state.base), state.tree)
        checks = "\n".join(
            [
                *(f"{item.name}: {item.verdict.value}. {item.title}" for item in state.findings),
                f"CI del repo: {ci.result.value}",
            ]
        )
        try:
            reviewed = self.reviewer(job, source, state.base, diff, checks)
        except FraguaError as exc:
            if isinstance(exc, Cancelled) or isinstance(exc.__cause__, KeyboardInterrupt):
                raise KeyboardInterrupt from exc
            job.issue.run.emit("review_failed", {"reason": str(exc)[:500]})
            self.notify(f"El Reviewer no pudo revisar: {exc}")
            return printable(str(exc))
        body, comments = publication(reviewed, diff, lambda text: quiet_mentions(printable(text)))
        job.issue.review(state.number, state.commit, for_github(body), comments)
        return reviewed

    def _classify(
        self, job: Job, state: _Pull, ci: CiRun, reviewed: Review | str | None
    ) -> Classification:
        """El nivel de riesgo del último commit, publicado como un check más."""
        files: tuple[str, ...] = ()
        declared = Sensitive()
        if state.source is not None:
            source = state.source
            files = tuple(changed_paths(source, tree_of(source, state.base), state.tree))
            # Del repo antes del cambio: la propuesta no puede sacarse de la lista.
            where = f"{state.base}:{SENSITIVE}"
            declared = sensitive(git(source, "show", where) if _exists(source, where) else None)
        remarks = reviewed.remarks if isinstance(reviewed, Review) else None
        result = classify(Evidence(files, state.findings, ci.result, remarks, declared))
        item = as_finding(result)
        job.issue.check(
            state.commit,
            item.name,
            CONCLUSIONS[item.verdict],
            quiet_mentions(printable(item.title)),
            for_github(printable(describe(item))),
        )
        return result

    def _decide(
        self,
        job: Job,
        state: _Pull,
        level: Classification,
        ci: str,
        reviewed: Review | str | None,
    ) -> None:
        """El paquete de decisión, como comentario del PR."""
        files: tuple[FileStat, ...] = ()
        if state.source is not None:
            files = stats(state.source, tree_of(state.source, state.base), state.tree)
        try:
            cost = self.spent(job)
        except FraguaError as exc:
            self.notify(f"No pude sumar lo gastado en el issue: {exc}")
            cost = None
        found = Package(
            job.issue.number, state.title, level, files, state.findings, ci, reviewed, cost
        )
        body = package(found, lambda text: quiet_mentions(printable(text)))
        job.issue.comment(for_github(body), on=state.number)

    def _keep(self, job: Job, state: _Pull) -> None:
        job.issue.keep(state.saved().model_dump(mode="json"))

    def _publish(self, job: Job, state: _Pull) -> None:
        """Los controles de Fragua, como checks del último commit del PR."""
        for item in state.findings:
            job.issue.check(
                state.commit,
                item.name,
                CONCLUSIONS[item.verdict],
                quiet_mentions(printable(item.title)),
                for_github(printable(describe(item))),
            )

    def _wait(self, job: Job, state: _Pull, *, rerun: bool) -> tuple[CiRun, bool]:
        """Espera la CI. Con `rerun`, si falla la repite una vez: puede ser un test inestable."""
        ci = self.wait_ci(job.repo.name, state.commit)
        if ci.result is not CiResult.FAILED or not rerun:
            return ci, False
        self.notify("La CI falló. La vuelvo a correr una vez, sin cambios…")
        state.commit = job.issue.push(state.branch, state.commit, state.tree, RERUN, (), "")
        self._publish(job, state)
        self._keep(job, state)
        first, ci = ci, self.wait_ci(job.repo.name, state.commit)
        flaky = ci.result is CiResult.PASSED
        if flaky:
            failing: list[JsonValue] = [check.name for check in first.failed]
            job.issue.run.emit("ci_flaky", {"checks": failing[:_LISTED_CHECKS]})
        return ci, flaky

    def _catch_up(self, job: Job, state: _Pull, source: Path, head: str) -> bool:
        """Al retomar un PR: lo aplica sobre la base actual (`head`) y lo verifica antes de seguir.

        False si no se pudo y ya quedó para una persona.
        """
        state.source = source
        rebased = rebase(source, state.base, head, state.tree, state.diff)
        if rebased is not None:
            verification = self.verify(job, head, rebased)
            if verification.accepted:
                head_tree = tree_of(source, head)
                state.findings = self.review(job, source, head_tree, rebased, verification)
                if head != state.base:
                    state.commit = job.issue.push(
                        state.branch,
                        state.commit,
                        head_tree,
                        UPDATE.format(branch=state.base_branch),
                        tree_changes(source, head_tree, rebased),
                        patch(source, head_tree, rebased),
                        merge=head,
                    )
                    state.base, state.tree = head, rebased
                    self._keep(job, state)
                # Al retomar puede faltar lo publicado antes del corte: se publica de nuevo.
                self._publish(job, state)
                return True
            retry = Retry(head, rebased, Previous.STALE, tail(verification.output))
            note = "Sobre la versión actual del repo, la verificación falló."
        else:
            retry = Retry(head, None, Previous.CONFLICT, state.diff)
            note = "La propuesta ya no aplicaba sobre la versión actual del repo."
        if state.retries >= self.max_retries:
            self._give_up(job, state, None, STALE_NO_RETRIES, "stale")
            return False
        self.notify(
            f"{note} El Coder lo corrige (corrección {state.retries + 1} de {self.max_retries})…"
        )
        return self._correct(job, state, retry, note, None)

    def _correct(self, job: Job, state: _Pull, retry: Retry, note: str, ci: CiRun | None) -> bool:
        """Una corrección del Coder, como commit nuevo del PR. False si no la logró: ya se avisó."""
        issue = job.issue
        state.retries += 1
        state.history.append(f"{state.retries}. {note}")
        event: dict[str, JsonValue] = {"retry": state.retries, "previous": retry.previous.value}
        if ci:
            event["checks"] = _names(ci)
        issue.run.emit("pr_retry", event)
        texts = _TEXTS.get(retry.previous, _STALE)
        try:
            fixed = self.solve(job, retry)
        except NoBudget:
            self._give_up(job, state, ci, texts.no_budget, "no_budget", why=texts.why)
            return False
        outcome = fixed.proposal.outcome
        if isinstance(outcome.error, Cancelled):
            # El checkpoint sigue siendo el de antes de la corrección: se retoma desde ahí.
            raise KeyboardInterrupt
        source = fixed.source
        start = retry.tree or tree_of(source, retry.base)
        tree = outcome.attempts[-1].tree if outcome.attempts else start
        if outcome.status is not Result.SOLVED or tree == start:
            self._give_up(job, state, ci, texts.not_fixed, "not_fixed", why=texts.why)
            return False
        if self._changes_data(job, outcome.files, state.record(ci)):
            return False
        moved = retry.base != state.base
        # Si la base cambió, el commit también la trae: el PR queda al día con ella.
        on = tree_of(source, retry.base) if moved else state.tree
        message = texts.commit
        state.commit = issue.push(
            state.branch,
            state.commit,
            on,
            message.format(branch=state.base_branch, number=issue.number),
            tree_changes(source, on, tree),
            outcome.diff,
            merge=retry.base if moved else None,
        )
        state.base, state.tree, state.source = retry.base, tree, source
        state.findings = fixed.proposal.controls
        self._publish(job, state)
        summary = " ".join(outcome.detail.split())[:_FIX_SUMMARY]
        state.history[-1] += f" El Coder lo corrigió: {summary}"
        # El cuerpo del PR pasa a ser el informe de la corrección.
        issue.open_draft(
            state.branch,
            state.base_branch,
            state.title,
            for_github(render(fixed.proposal), _closes(issue.number)),
        )
        self._keep(job, state)
        return True

    def _changes_data(self, job: Job, files: tuple[str, ...], record: dict[str, JsonValue]) -> bool:
        data = stacks.changes_data(files)
        if not data:
            return False
        names = ", ".join(f"`{printable(path)}`" for path in data[:5])
        job.issue.comment(DATA_CHANGE.format(files=names, repo=job.repo.name))
        self._to_person(job, {**record, "reason": "data_change"}, "cambia datos o el esquema")
        return True

    def _give_up(
        self,
        job: Job,
        state: _Pull,
        ci: CiRun | None,
        text: str,
        reason: str,
        controls: tuple[Finding, ...] = (),
        why: str = "",
    ) -> None:
        listing = f"\n\n{_failed_checks(ci)}" if ci and ci.failed else ""
        if controls:
            listing = f"\n\n{printable(evidence(controls))}"
        history = f"\n\nCorrecciones:\n{_history(state)}" if state.history else ""
        job.issue.comment(for_github(f"{state.opened} {text}{listing}{history}"))
        if why:
            pass
        elif ci:
            why = "la CI no pasa"
        elif controls:
            why = "fallan controles de Fragua"
        else:
            why = "la propuesta ya no sirve"
        self._to_person(job, {**state.record(ci), "reason": reason}, why)

    def _to_person(self, job: Job, record: dict[str, JsonValue], why: str) -> None:
        job.issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
        job.issue.save(Status.NEEDS_HUMAN_DECISION, record)
        self.notify(f"{job.repo.name}#{job.issue.number}: {why}; queda para una persona.")


@dataclass(frozen=True)
class _Texts:
    """Cómo se cuenta una corrección, según qué la pidió."""

    commit: str
    not_fixed: str
    no_budget: str
    why: str = ""
    """Por qué queda para una persona, si no se deduce de lo demás."""


_STALE: Final = _Texts(REDO, STALE_NOT_FIXED, STALE_NO_BUDGET)
_TEXTS: Final = {
    Previous.CI: _Texts(FIX, NOT_FIXED, NO_BUDGET),
    Previous.CONTROLS: _Texts(FIX_CONTROLS, CONTROLS_NOT_FIXED, CONTROLS_NO_BUDGET),
    Previous.REVIEW: _Texts(FIX_REVIEW, REVIEW_NOT_FIXED, REVIEW_NO_BUDGET, BLOCKS),
}


def _closes(number: int) -> str:
    return f"\nCloses #{number}\n"


def _history(state: _Pull) -> str:
    return "\n".join(state.history)
