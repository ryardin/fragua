"""Limpieza al arrancar `fragua run`: lo que dejaron las corridas anteriores y ya no sirve.

- **Checkpoints:** se borran los de issues cerrados y los que pasaron `checkpoints.purge_days`;
  los archivados, a los `checkpoints.archived_purge_days`. Los de issues a medias no: esos se
  archivan al retomarlos, con un aviso en el issue.
- **Ramas `agent/...`:** se borran las que no tienen un PR abierto, si todos sus commits son de la
  App y nadie trabaja el issue. Pasan por el modo, el freno y un lease, como toda escritura.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from fragua.app.pulls import PullState
from fragua.config.models import CheckpointPolicy, RepoEntry
from fragua.modes.guard import Effect, EffectKind, Proposed, WriteGuard
from fragua.obs.trace import RunContext
from fragua.run import LEASE_TTL
from fragua.state.store import UNFINISHED, Key, WorkState, fenced

_BRANCH: Final = re.compile(r"^agent/(\d+)-")


class Leftovers(Protocol):
    """Lo que la limpieza lee y escribe en GitHub."""

    def issue_open(self, repo: str, number: int) -> bool: ...

    def agent_branches(self, repo: str) -> list[str]: ...

    def pulls_of(self, repo: str, branch: str) -> list[PullState]: ...

    def authors(self, repo: str, base: str, branch: str) -> list[str | None] | None: ...

    def delete_branch(self, repo: str, branch: str) -> None: ...


@dataclass(frozen=True)
class Tidied:
    purged: int = 0
    """Checkpoints borrados por viejos o porque el issue se cerró."""
    branches: int = 0


@dataclass(frozen=True)
class Tidy:
    state: WorkState
    github: Leftovers
    guard: WriteGuard
    new_run: Callable[[RepoEntry, int], RunContext]
    clock: Callable[[], datetime]
    owner: str
    app_login: str
    """Quién figura como autor de los commits de Fragua: `<slug-de-la-App>[bot]`."""
    policy: CheckpointPolicy = field(default_factory=CheckpointPolicy)

    def __call__(self, repos: Sequence[RepoEntry]) -> Tidied:
        now = self.clock()
        purged = self.state.purge(
            now,
            timedelta(days=self.policy.purge_days),
            timedelta(days=self.policy.archived_purge_days),
        )
        watched = {Key.of(repo.name, 0).repo: repo for repo in repos}
        for checkpoint in self.state.checkpoints():
            repo = watched.get(checkpoint.key.repo)
            item = self.state.item(checkpoint.key)
            if repo is None or (item is not None and item.state in UNFINISHED):
                continue
            if not self.github.issue_open(repo.name, checkpoint.key.issue):
                purged += int(self.state.forget(checkpoint.key, self.clock()))
        branches = 0
        for repo in repos:
            for branch in self.github.agent_branches(repo.name):
                branches += self._branch(repo, branch)
        return Tidied(purged, branches)

    def _branch(self, repo: RepoEntry, branch: str) -> bool:
        """Borra la rama si ya no sirve. True si la borró."""
        match = _BRANCH.match(branch)
        if match is None:
            return False
        key = Key.of(repo.name, int(match.group(1)))
        item = self.state.item(key)
        if item is not None and item.state in UNFINISHED:
            return False
        if PullState.OPEN in self.github.pulls_of(repo.name, branch):
            return False
        authors = self.github.authors(repo.name, repo.base_branch, branch)
        # Sin commits propios, o con alguno de otra persona, la rama no es solo de Fragua.
        if not authors or any(author != self.app_login for author in authors):
            return False
        lease = self.state.acquire(key, self.owner, LEASE_TTL, self.clock())
        if lease is None:
            return False
        try:
            run = self.new_run(repo, key.issue)
            summary = f"borrar la rama `{branch}`"
            result = self.guard.execute(
                run,
                Effect(EffectKind.PUSH, repo.name, summary, summary),
                lambda: fenced(
                    self.state,
                    lease,
                    run,
                    self.clock(),
                    lambda: self.github.delete_branch(repo.name, branch),
                ),
            )
        finally:
            self.state.release(lease)
        return not isinstance(result, Proposed)


def describe(done: Tidied) -> list[str]:
    lines: list[str] = []
    if done.purged:
        lines.append(f"Borré {done.purged} checkpoints viejos o de issues cerrados.")
    if done.branches:
        lines.append(f"Borré {done.branches} ramas de Fragua que ya no tenían un PR abierto.")
    return lines
