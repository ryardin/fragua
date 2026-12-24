"""`fragua run`: mientras está abierto, toma de a uno los issues que una persona marcó.

Cada vuelta mira los issues con `ready-for-dev` de los repos en modo normal. Ignora los que
marcó alguien que no está en `allowed_users`, y si el freno o el presupuesto lo impiden no toma
ninguno. Si puede, toma el marcado hace más tiempo: lease, label `in-progress` y a trabajar.
Mientras trabaja renueva el lease; si algo sale mal, deja el issue a una persona.

Antes que los issues nuevos retoma los que quedaron a medias: los que se pausaron con Ctrl+C
(label `paused`) y los de una corrida que terminó de golpe, cuando vence su lease. Si alguien
cerró el issue mientras tanto, no lo sigue.
"""

import signal
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from pydantic import JsonValue

from fragua.app.issues import Marking
from fragua.app.pulls import (
    FileChange,
    LineComment,
    Merged,
    PullDetails,
    PullRequest,
    PullReview,
    PullState,
    Queue,
)
from fragua.config.models import RepoEntry
from fragua.errors import FraguaError
from fragua.modes.guard import Effect, EffectKind, Executed, Proposed, WriteGuard
from fragua.modes.kill_switch import KillSwitchActive
from fragua.obs.trace import RunContext
from fragua.sandbox import owned_by
from fragua.state.labels import Status
from fragua.state.store import (
    Archived,
    Checkpoint,
    Item,
    Key,
    Lease,
    LeaseLost,
    WorkState,
    fenced,
)

REPO_LOCK: Final = 0
"""El número de issue del lock de integración de un repo: ningún issue real es el 0."""
LEASE_TTL: Final = timedelta(minutes=3)
"""Corto: si la corrida termina de golpe, el issue se retoma a los pocos minutos."""
RENEW_EVERY: Final = LEASE_TTL.total_seconds() / 3


class Markings(Protocol):
    def marked(self, repo: str) -> list[Marking] | None: ...


class GitHubWriter(Protocol):
    def ensure_labels(self, repo: str) -> None: ...

    def move(self, repo: str, number: int, current: Status, target: Status) -> None: ...

    def comment(self, repo: str, number: int, body: str) -> None: ...

    def push(
        self,
        repo: str,
        branch: str,
        base_commit: str,
        base_tree: str,
        message: str,
        changes: Sequence[FileChange],
        merge: str | None = None,
    ) -> str: ...

    def open_draft(
        self, repo: str, branch: str, base: str, title: str, body: str
    ) -> PullRequest: ...

    def pull_state(self, repo: str, number: int) -> PullState: ...

    def issue_open(self, repo: str, number: int) -> bool: ...

    def check_run(
        self, repo: str, sha: str, name: str, conclusion: str, title: str, summary: str
    ) -> None: ...

    def review(
        self, repo: str, number: int, sha: str, body: str, comments: Sequence[LineComment]
    ) -> None: ...

    def pull_details(self, repo: str, number: int) -> PullDetails: ...

    def reviews(self, repo: str, number: int) -> list[PullReview]: ...

    def ready(self, repo: str, number: int) -> None: ...

    def merge(self, repo: str, number: int, sha: str, title: str) -> Merged: ...

    def queue(self, repo: str, number: int) -> Queue: ...

    def enqueue(self, repo: str, number: int, sha: str) -> Merged: ...

    def delete_branch(self, repo: str, branch: str) -> None: ...


class NotWriting(FraguaError):
    """El repo dejó de estar en modo normal: la escritura quedó como propuesta."""


@dataclass(frozen=True)
class GuardedIssue:
    """Escrituras sobre un issue y su PR: pasan por el modo, el freno y el lease de la corrida."""

    writer: GitHubWriter
    guard: WriteGuard
    state: WorkState
    lease: Lease
    run: RunContext
    repo: str
    number: int
    clock: Callable[[], datetime]

    def ensure_labels(self) -> None:
        self._write(
            EffectKind.LABEL,
            "crear las labels de Fragua que falten",
            lambda: self.writer.ensure_labels(self.repo),
        )

    def move(self, current: Status, target: Status) -> None:
        self._write(
            EffectKind.LABEL,
            f"#{self.number}: `{current}` → `{target}`",
            lambda: self.writer.move(self.repo, self.number, current, target),
        )

    def comment(self, body: str, on: int | None = None) -> None:
        """En el issue, o en otro número del repo como su PR."""
        number = self.number if on is None else on
        self._write(
            EffectKind.COMMENT,
            f"comentario en #{number}",
            lambda: self.writer.comment(self.repo, number, body),
            body,
        )

    def push(
        self,
        branch: str,
        base_commit: str,
        base_tree: str,
        message: str,
        changes: Sequence[FileChange],
        diff: str,
        merge: str | None = None,
    ) -> str:
        return self._write(
            EffectKind.PUSH,
            f"#{self.number}: commit en `{branch}`",
            lambda: self.writer.push(
                self.repo, branch, base_commit, base_tree, message, changes, merge
            ),
            diff,
        )

    def open_draft(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        return self._write(
            EffectKind.PULL_REQUEST,
            f"#{self.number}: PR en borrador desde `{branch}`",
            lambda: self.writer.open_draft(self.repo, branch, base, title, body),
            body,
        )

    def pull_state(self, number: int) -> PullState:
        return self.writer.pull_state(self.repo, number)

    def check(self, sha: str, name: str, conclusion: str, title: str, summary: str) -> None:
        self._write(
            EffectKind.CHECK,
            f"#{self.number}: check `{name}` en {sha[:12]}",
            lambda: self.writer.check_run(self.repo, sha, name, conclusion, title, summary),
            summary,
        )

    def review(self, number: int, sha: str, body: str, comments: Sequence[LineComment]) -> None:
        artifact = "\n\n".join([body, *(f"{c.path}:{c.line}\n{c.body}" for c in comments)])
        self._write(
            EffectKind.COMMENT,
            f"#{self.number}: revisión del PR #{number}",
            lambda: self.writer.review(self.repo, number, sha, body, comments),
            artifact,
        )

    def is_open(self) -> bool:
        return self.writer.issue_open(self.repo, self.number)

    def pull_details(self, number: int) -> PullDetails:
        return self.writer.pull_details(self.repo, number)

    def reviews(self, number: int) -> list[PullReview]:
        return self.writer.reviews(self.repo, number)

    def ready(self, number: int) -> None:
        self._write(
            EffectKind.PULL_REQUEST,
            f"#{self.number}: sacar de borrador el PR #{number}",
            lambda: self.writer.ready(self.repo, number),
        )

    def merge(self, number: int, sha: str, title: str) -> Merged:
        return self._write(
            EffectKind.MERGE,
            f"#{self.number}: integrar el PR #{number} en {sha[:12]}",
            lambda: self.writer.merge(self.repo, number, sha, title),
        )

    def queue(self, number: int) -> Queue:
        return self.writer.queue(self.repo, number)

    def enqueue(self, number: int, sha: str) -> Merged:
        return self._write(
            EffectKind.MERGE,
            f"#{self.number}: poner el PR #{number} en la merge queue en {sha[:12]}",
            lambda: self.writer.enqueue(self.repo, number, sha),
        )

    def delete_branch(self, branch: str) -> None:
        self._write(
            EffectKind.PUSH,
            f"#{self.number}: borrar la rama `{branch}`",
            lambda: self.writer.delete_branch(self.repo, branch),
        )

    def keep(self, data: dict[str, JsonValue]) -> None:
        """Guarda el checkpoint: por dónde va el trabajo, para retomarlo si Fragua se detiene."""
        self.state.keep(self.lease, data, self.clock())

    def archive(self, reason: str) -> Archived | None:
        """Aparta el checkpoint: el trabajo vuelve a empezar desde el issue."""
        return self.state.archive(self.lease, reason, self.clock())

    def forget(self) -> None:
        """Borra el checkpoint: el issue ya no se va a retomar."""
        self.state.forget(self.lease.key, self.clock(), self.lease)

    def save(self, status: Status, data: dict[str, JsonValue]) -> Item:
        key = self.lease.key
        current = self.state.item(key)
        version = current.version if current is not None else 0
        return self.state.save(self.lease, status.value, data, version, self.clock())

    def _write[T](
        self, kind: EffectKind, summary: str, action: Callable[[], T], artifact: str = ""
    ) -> T:
        effect = Effect(kind, self.repo, summary, artifact or summary)
        result: Executed[T] | Proposed = self.guard.execute(
            self.run,
            effect,
            lambda: fenced(self.state, self.lease, self.run, self.clock(), action),
        )
        if isinstance(result, Proposed):
            raise NotWriting(f"{self.repo} ya no está en modo normal: no se escribió en GitHub")
        return result.value


@dataclass(frozen=True)
class Job:
    marking: Marking
    repo: RepoEntry
    issue: GuardedIssue


class Worker(Protocol):
    def work(self, job: Job) -> None: ...

    def resume(self, job: Job, checkpoint: Checkpoint | None) -> None:
        """Sigue un trabajo que quedó a medias, desde su checkpoint si lo tiene."""
        ...


class Integrator(Protocol):
    def integrate(self, job: Job, checkpoint: Checkpoint | None) -> None:
        """Un PR que esperaba aprobación tiene novedades: integrarlo o decir por qué no."""
        ...


def _marking_data(marking: Marking) -> dict[str, JsonValue]:
    return {
        "event": marking.event_id,
        "actor": marking.actor,
        "title": marking.title,
        "at": marking.at.isoformat(),
    }


def marking_of(repo: str, item: Item) -> Marking:
    """La marca de un issue a medias, como se guardó al tomarlo."""
    data = item.data
    at = data.get("at")
    return Marking(
        repo,
        item.key.issue,
        str(data.get("title", "")),
        str(data.get("event", "")),
        str(data.get("actor", "")),
        datetime.fromisoformat(at) if isinstance(at, str) else item.updated_at,
    )


FAILED: Final = (
    "Fragua no pudo terminar este issue por un error de su lado. Lo deja para que decida una "
    "persona. El detalle quedó en la terminal donde corre `fragua run`."
)
PAUSED: Final = "Guardé por dónde iba {issue}: lo retomo la próxima vez que corras `fragua run`."
CLOSED: Final = "{issue} se cerró mientras Fragua estaba detenida: no lo sigo."


@contextmanager
def renewing(
    state: WorkState,
    lease: Lease,
    run: RunContext,
    clock: Callable[[], datetime],
    every: float,
) -> Generator[None]:
    """Renueva el lease cada `every` segundos mientras dura el bloque.

    Si no puede renovarlo (otra corrida tomó el issue), deja de intentar: las escrituras que
    sigan fallan por el fencing, que es lo que protege a GitHub.
    """
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(every):
            try:
                state.renew(lease, LEASE_TTL, clock())
            except LeaseLost as exc:
                run.emit("lease_lost", {"reason": str(exc)})
                return

    thread = threading.Thread(target=beat, name="fragua-lease", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


@contextmanager
def shielded() -> Generator[None]:
    """Otro Ctrl+C no corta a la mitad lo que deja el issue en orden: se ignora mientras dura."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@dataclass(frozen=True)
class Taker:
    """Toma un issue: lease, label `in-progress`, trabajo y liberación del lease."""

    state: WorkState
    writer_for: Callable[[str], AbstractContextManager[GitHubWriter]]
    """Escritor con tokens propios de la corrida, revocados al salir."""
    guard: WriteGuard
    worker: Worker
    new_run: Callable[[RepoEntry, int], RunContext]
    clock: Callable[[], datetime]
    owner: str
    notify: Callable[[str], None]
    renew_every: float = RENEW_EVERY
    integrator: Integrator | None = None

    def __call__(self, marking: Marking, repo: RepoEntry) -> bool:
        return self._hold(marking, repo, None)

    def resume(self, item: Item, repo: RepoEntry) -> bool:
        """Retoma un issue que quedó a medias."""
        return self._hold(marking_of(repo.name, item), repo, item)

    def integrate(self, item: Item, repo: RepoEntry) -> bool:
        """Integra el PR de un issue aprobado. De a uno por repo, aunque haya varias corridas."""
        if self.integrator is None:
            return False
        lock = self.state.acquire(Key.of(repo.name, REPO_LOCK), self.owner, LEASE_TTL, self.clock())
        if lock is None:
            self.notify(f"Otra corrida está integrando en {repo.name}: espero.")
            return False
        try:
            # El lock del repo también se renueva: integrar puede esperar una CI larga.
            with renewing(
                self.state, lock, self.new_run(repo, item.key.issue), self.clock, self.renew_every
            ):
                return self._hold(marking_of(repo.name, item), repo, item, integrating=True)
        finally:
            self.state.release(lock)

    def _hold(
        self,
        marking: Marking,
        repo: RepoEntry,
        unfinished: Item | None,
        *,
        integrating: bool = False,
    ) -> bool:
        key = Key.of(repo.name, marking.number)
        lease = self.state.acquire(key, self.owner, LEASE_TTL, self.clock())
        if lease is None:
            self.notify(f"{repo.name}#{marking.number} ya lo está trabajando otra corrida.")
            return False
        run = self.new_run(repo, marking.number)
        if unfinished is None:
            run.emit("issue_taken", {"event": marking.event_id, "actor": marking.actor})
            self.notify(f"Tomé {repo.name}#{marking.number}: {marking.title}")
        elif integrating:
            run.emit("pull_news", {})
        else:
            run.emit("issue_resumed", {"state": unfinished.state})
            self.notify(f"Retomo {repo.name}#{marking.number}: {marking.title}")
        try:
            with (
                renewing(self.state, lease, run, self.clock, self.renew_every),
                self.writer_for(repo.name) as writer,
                owned_by(self.owner),
            ):
                issue = GuardedIssue(
                    writer,
                    self.guard,
                    self.state,
                    lease,
                    run,
                    repo.name,
                    marking.number,
                    self.clock,
                )
                issue.ensure_labels()
                job = Job(marking, repo, issue)
                if integrating:
                    # Lo que haya pasado con el PR (integrado, cerrado) lo decide el integrador:
                    # el issue puede estar cerrado justamente porque el PR se integró.
                    pass
                elif unfinished is None:
                    issue.move(Status.READY_FOR_DEV, Status.IN_PROGRESS)
                    issue.save(Status.IN_PROGRESS, _marking_data(marking))
                    # Un checkpoint de otra vez que se trabajó el issue no sirve para esta.
                    issue.keep({})
                    self.state.first_time(marking.event_id, self.clock())
                elif not issue.is_open():
                    self._closed(issue, run, unfinished)
                    return True
                else:
                    if unfinished.state == Status.PAUSED:
                        issue.move(Status.PAUSED, Status.IN_PROGRESS)
                    issue.save(Status.IN_PROGRESS, dict(unfinished.data))
                try:
                    if integrating and self.integrator is not None:
                        self.integrator.integrate(job, self.state.checkpoint(key))
                    elif unfinished is None:
                        self.worker.work(job)
                    else:
                        self.worker.resume(job, self.state.checkpoint(key))
                except (LeaseLost, KillSwitchActive, NotWriting):
                    raise
                except FraguaError as exc:
                    self._hand_over(issue, run, exc)
                except KeyboardInterrupt:
                    self._pause(issue, run)
                    raise
        finally:
            self.state.release(lease)
        return True

    def _closed(self, issue: GuardedIssue, run: RunContext, item: Item) -> None:
        """Alguien cerró el issue que quedó a medias: se termina sin seguir el trabajo."""
        run.emit("issue_closed", {"state": item.state})
        issue.move(Status(item.state), Status.DONE)
        issue.save(Status.DONE, {**item.data, "reason": "closed"})
        issue.forget()
        self.notify(CLOSED.format(issue=f"{issue.repo}#{issue.number}"))

    def _pause(self, issue: GuardedIssue, run: RunContext) -> None:
        """Ctrl+C: el issue queda en `paused` con su checkpoint, para retomarlo al volver."""
        item = self.state.item(issue.lease.key)
        if item is None or item.state != Status.IN_PROGRESS:
            return
        run.emit("work_paused", {})
        with shielded():
            # Primero el estado guardado: es lo que manda al retomar.
            issue.save(Status.PAUSED, dict(item.data))
            try:
                issue.move(Status.IN_PROGRESS, Status.PAUSED)
            except FraguaError as exc:
                self.notify(f"No pude poner la label `paused`: {exc}")
        self.notify(PAUSED.format(issue=f"{issue.repo}#{issue.number}"))

    def _hand_over(self, issue: GuardedIssue, run: RunContext, error: FraguaError) -> None:
        """El trabajo falló: lo deja a una persona. El detalle queda solo en la máquina."""
        run.emit("work_failed", {"error": type(error).__name__})
        self.notify(f"No pude terminar {issue.repo}#{issue.number}: {error}")
        issue.comment(FAILED)
        issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
        issue.save(Status.NEEDS_HUMAN_DECISION, {"reason": "error"})


@dataclass
class Runner:
    markings: Markings
    state: WorkState
    take: Callable[[Marking, RepoEntry], bool]
    blocked: Callable[[RepoEntry], str | None]
    """Por qué no se puede tomar trabajo en el repo (freno, presupuesto), o None."""
    new_run: Callable[[RepoEntry, int], RunContext]
    notify: Callable[[str], None]
    clock: Callable[[], datetime]
    resume: Callable[[Item, RepoEntry], bool] = lambda item, repo: False
    """Retoma un issue que quedó a medias."""
    news: Callable[[Item, RepoEntry], bool] = lambda item, repo: False
    """Si el PR de un issue que espera aprobación tiene algo nuevo: integrado, cerrado, aprobado."""
    integrate: Callable[[Item, RepoEntry], bool] = lambda item, repo: False
    _pending: dict[str, list[Marking]] = field(default_factory=dict[str, list[Marking]])

    def tick(self, repos: Sequence[RepoEntry]) -> Marking | None:
        """Una vuelta: devuelve el issue que tomó, si tomó alguno."""
        for repo in repos:
            found = self.markings.marked(repo.name)
            if found is not None:
                self._pending[repo.name.lower()] = found
        for item in self.state.unfinished(self.clock()):
            watched = next(
                (repo for repo in repos if Key.of(repo.name, 0).repo == item.key.repo), None
            )
            if watched is None:
                continue
            if reason := self.blocked(watched):
                self.notify(
                    f"{watched.name}#{item.key.issue} quedó a medias, pero Fragua no toma "
                    f"trabajo: {reason}"
                )
                return None
            return marking_of(watched.name, item) if self.resume(item, watched) else None
        if (done := self._approved(repos)) is not None:
            return done
        queue: list[tuple[Marking, RepoEntry]] = []
        for repo in repos:
            for marking in self._pending.get(repo.name.lower(), []):
                if self.state.seen(marking.event_id):
                    continue
                if not repo.allows(marking.actor):
                    self._ignore(marking, repo)
                    continue
                queue.append((marking, repo))
        if not queue:
            return None
        queue.sort(key=lambda pair: (pair[0].at, pair[0].event_id))
        marking, repo = queue[0]
        if reason := self.blocked(repo):
            waiting = "1 issue espera" if len(queue) == 1 else f"{len(queue)} issues esperan"
            self.notify(f"{waiting}, pero Fragua no toma trabajo: {reason}")
            return None
        return marking if self.take(marking, repo) else None

    def _approved(self, repos: Sequence[RepoEntry]) -> Marking | None:
        """Mira los PRs que esperan aprobación e integra el primero que tenga novedades."""
        for item in self.state.waiting(Status.NEEDS_HUMAN_APPROVAL, self.clock()):
            watched = next(
                (repo for repo in repos if Key.of(repo.name, 0).repo == item.key.repo), None
            )
            if watched is None or self.blocked(watched) is not None:
                continue
            try:
                news = self.news(item, watched)
            except FraguaError as exc:
                self.notify(f"No pude mirar el PR de {watched.name}#{item.key.issue}: {exc}")
                continue
            if news and self.integrate(item, watched):
                return marking_of(watched.name, item)
        return None

    def _ignore(self, marking: Marking, repo: RepoEntry) -> None:
        if not self.state.first_time(marking.event_id, self.clock()):
            return
        run = self.new_run(repo, marking.number)
        run.emit("ignored_actor", {"event": marking.event_id, "actor": marking.actor})
        self.notify(
            f"Ignoré {repo.name}#{marking.number}: lo marcó {marking.actor}, que no está entre "
            f"quienes pueden marcar issues. Para habilitarlo: "
            f"fragua connect {repo.name} --allow {marking.actor}, y volvé a marcar el issue"
        )
