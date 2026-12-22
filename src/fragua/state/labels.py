"""Labels de estado de los issues y los únicos cambios permitidos entre ellas."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from fragua.errors import FraguaError


class Status(StrEnum):
    READY_FOR_SPEC = "ready-for-spec"
    READY_FOR_DEV = "ready-for-dev"
    IN_PROGRESS = "in-progress"
    PAUSED = "paused"
    NEEDS_HUMAN_DECISION = "needs-human-decision"
    NEEDS_HUMAN_APPROVAL = "needs-human-approval"
    DONE = "done"


TRANSITIONS: Final[dict[Status, frozenset[Status]]] = {
    Status.READY_FOR_SPEC: frozenset({Status.READY_FOR_DEV, Status.NEEDS_HUMAN_DECISION}),
    Status.READY_FOR_DEV: frozenset({Status.IN_PROGRESS}),
    Status.IN_PROGRESS: frozenset(
        {Status.NEEDS_HUMAN_APPROVAL, Status.NEEDS_HUMAN_DECISION, Status.PAUSED, Status.DONE}
    ),
    Status.PAUSED: frozenset({Status.IN_PROGRESS, Status.NEEDS_HUMAN_DECISION, Status.DONE}),
    Status.NEEDS_HUMAN_DECISION: frozenset({Status.READY_FOR_DEV, Status.DONE}),
    Status.NEEDS_HUMAN_APPROVAL: frozenset({Status.IN_PROGRESS, Status.DONE}),
    Status.DONE: frozenset(),
}


class InvalidTransition(FraguaError):
    pass


def check_transition(current: Status, target: Status) -> None:
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(f"un issue no puede pasar de `{current}` a `{target}`")


@dataclass(frozen=True)
class LabelStyle:
    color: str
    description: str


STYLES: Final[dict[Status, LabelStyle]] = {
    Status.READY_FOR_SPEC: LabelStyle("c5def5", "Fragua: falta especificarlo"),
    Status.READY_FOR_DEV: LabelStyle("0e8a16", "Fragua: listo para que Fragua lo trabaje"),
    Status.IN_PROGRESS: LabelStyle("fbca04", "Fragua lo está trabajando"),
    Status.PAUSED: LabelStyle("d4c5f9", "Fragua lo pausó y lo retoma después"),
    Status.NEEDS_HUMAN_DECISION: LabelStyle("d93f0b", "Fragua necesita que una persona decida"),
    Status.NEEDS_HUMAN_APPROVAL: LabelStyle(
        "1d76db", "PR listo: falta la aprobación de una persona"
    ),
    Status.DONE: LabelStyle("5319e7", "Fragua terminó"),
}
