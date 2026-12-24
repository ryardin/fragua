"""Cuándo vale una aprobación para integrar un PR.

Vale la aprobación de una persona autorizada, y solo para el código que vio: el diff propio del
PR, medido con `git patch-id` desde donde el PR se separa de la base. Actualizar la rama con la
base no la invalida; cambiar el código del PR, sí.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from fragua.app.pulls import PullDetails, PullReview, PullState, Queue
from fragua.gitio import git, git_bytes

APPROVED: Final = "APPROVED"
CHANGES_REQUESTED: Final = "CHANGES_REQUESTED"
DISMISSED: Final = "DISMISSED"
# Un comentario no cambia lo que una persona decidió antes.
_DECISIONS: Final = frozenset({APPROVED, CHANGES_REQUESTED, DISMISSED})


@dataclass(frozen=True)
class Approval:
    review: int
    user: str
    commit: str
    """El commit que vio quien aprobó."""


def approval(reviews: Sequence[PullReview], allows: Callable[[str], bool]) -> Approval | None:
    """La aprobación vigente, si hay una.

    Cuenta la última decisión de cada persona autorizada. Si alguna pide cambios, no hay
    aprobación aunque otra haya aprobado. Si aprobaron varias, vale la más reciente.
    """
    last: dict[str, PullReview] = {}
    for review in reviews:
        if review.state in _DECISIONS and allows(review.user):
            last[review.user.lower()] = review
    decided = sorted(last.values(), key=lambda review: reviews.index(review))
    if any(review.state == CHANGES_REQUESTED for review in decided):
        return None
    approved = [review for review in decided if review.state == APPROVED]
    if not approved:
        return None
    newest = approved[-1]
    return Approval(newest.id, newest.user, newest.commit)


def has_news(
    details: PullDetails,
    reviews: Sequence[PullReview],
    allows: Callable[[str], bool],
    seen: object,
    queue: Queue | None = None,
) -> bool:
    """Si un PR que espera aprobación cambió de una forma que hay que atender.

    Se integró o se cerró, o tiene una aprobación que todavía no se miró. `seen` es la última
    aprobación que se vio que no valía: no se vuelve a avisar por ella. Si Fragua lo puso en la
    merge queue (`queue`), solo es novedad que salga de ella.
    """
    if details.state is not PullState.OPEN:
        return True
    if queue is not None:
        return not queue.queued
    found = approval(reviews, allows)
    return found is not None and found.review != seen


def own_patch(source: Path, base: str, commit: str) -> str:
    """El `patch-id` del diff propio de `commit`: desde donde se separa de `base`.

    Vacío si el commit no cambia nada respecto de la base.
    """
    fork = git(source, "merge-base", base, commit).strip()
    # En bytes: `git()` normaliza los finales de línea y cambiaría el diff.
    diff = git_bytes(source, "diff", "--no-renames", "--no-color", "--binary", fork, commit)
    found = git_bytes(source, "patch-id", "--stable", stdin=diff)
    return found.decode("ascii").split(" ", 1)[0]


def same_change(source: Path, base: str, approved: str, head: str) -> bool:
    """Si `head` tiene el mismo diff propio que el commit aprobado."""
    return approved == head or own_patch(source, base, approved) == own_patch(source, base, head)
