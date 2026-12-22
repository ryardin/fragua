"""`fragua run`: mientras está abierto, toma de a uno los issues que una persona marcó.

Cada vuelta mira los issues con `ready-for-dev` de los repos en modo normal. Ignora los que
marcó alguien que no está en `allowed_users`, y si el freno o el presupuesto lo impiden no toma
ninguno. Si puede, toma el marcado hace más tiempo: lease, label `in-progress` y a trabajar.
"""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from pydantic import JsonValue

from fragua.app.issues import Marking
from fragua.config.models import RepoEntry
from fragua.errors import FraguaError
from fragua.modes.guard import Effect, EffectKind, Proposed, WriteGuard
from fragua.obs.trace import RunContext
from fragua.state.labels import Status
from fragua.state.store import Item, Key, Lease, WorkState, fenced

LEASE_TTL: Final = timedelta(minutes=15)


class Markings(Protocol):
    def marked(self, repo: str) -> list[Marking] | None: ...


class IssueWriter(Protocol):
    def ensure_labels(self, repo: str) -> None: ...

    def move(self, repo: str, number: int, current: Status, target: Status) -> None: ...

    def comment(self, repo: str, number: int, body: str) -> None: ...


class NotWriting(FraguaError):
    """El repo dejó de estar en modo normal: la escritura quedó como propuesta."""


@dataclass(frozen=True)
class GuardedIssue:
    """Escrituras sobre un issue: pasan por el modo, el freno y el lease de la corrida."""

    writer: IssueWriter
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

    def comment(self, body: str) -> None:
        self._write(
            EffectKind.COMMENT,
            f"comentario en #{self.number}",
            lambda: self.writer.comment(self.repo, self.number, body),
            body,
        )

    def save(self, status: Status, data: dict[str, JsonValue]) -> Item:
        key = self.lease.key
        current = self.state.item(key)
        version = current.version if current is not None else 0
        return self.state.save(self.lease, status.value, data, version, self.clock())

    def _write(
        self, kind: EffectKind, summary: str, action: Callable[[], None], artifact: str = ""
    ) -> None:
        effect = Effect(kind, self.repo, summary, artifact or summary)
        result = self.guard.execute(
            self.run,
            effect,
            lambda: fenced(self.state, self.lease, self.run, self.clock(), action),
        )
        if isinstance(result, Proposed):
            raise NotWriting(f"{self.repo} ya no está en modo normal: no se escribió en GitHub")


@dataclass(frozen=True)
class Job:
    marking: Marking
    repo: RepoEntry
    issue: GuardedIssue


class Worker(Protocol):
    def work(self, job: Job) -> None: ...


NOT_YET: Final = (
    "Fragua tomó este issue, pero todavía no sabe resolverlo sola. Lo deja para que decida una "
    "persona. Para ver una propuesta de cambio: `fragua try {repo}#{number}`."
)


@dataclass(frozen=True)
class NotYet:
    """Hasta que Fragua sepa trabajar issues sola: avisa en el issue y lo deja a una persona."""

    def work(self, job: Job) -> None:
        job.issue.comment(NOT_YET.format(repo=job.repo.name, number=job.marking.number))
        job.issue.move(Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION)
        job.issue.save(Status.NEEDS_HUMAN_DECISION, {"reason": "not_yet"})


@dataclass(frozen=True)
class Taker:
    """Toma un issue: lease, label `in-progress`, trabajo y liberación del lease."""

    state: WorkState
    writer_for: Callable[[str], AbstractContextManager[IssueWriter]]
    """Escritor con un token propio de la corrida, revocado al salir."""
    guard: WriteGuard
    worker: Worker
    new_run: Callable[[RepoEntry, int], RunContext]
    clock: Callable[[], datetime]
    owner: str
    notify: Callable[[str], None]

    def __call__(self, marking: Marking, repo: RepoEntry) -> bool:
        lease = self.state.acquire(
            Key.of(repo.name, marking.number), self.owner, LEASE_TTL, self.clock()
        )
        if lease is None:
            self.notify(f"{repo.name}#{marking.number} ya lo está trabajando otra corrida.")
            return False
        run = self.new_run(repo, marking.number)
        run.emit("issue_taken", {"event": marking.event_id, "actor": marking.actor})
        self.notify(f"Tomé {repo.name}#{marking.number}: {marking.title}")
        try:
            with self.writer_for(repo.name) as writer:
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
                issue.move(Status.READY_FOR_DEV, Status.IN_PROGRESS)
                issue.save(Status.IN_PROGRESS, {"event": marking.event_id})
                self.state.first_time(marking.event_id, self.clock())
                self.worker.work(Job(marking, repo, issue))
        finally:
            self.state.release(lease)
        return True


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
    _pending: dict[str, list[Marking]] = field(default_factory=dict[str, list[Marking]])

    def tick(self, repos: Sequence[RepoEntry]) -> Marking | None:
        """Una vuelta: devuelve el issue que tomó, si tomó alguno."""
        for repo in repos:
            found = self.markings.marked(repo.name)
            if found is not None:
                self._pending[repo.name.lower()] = found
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
