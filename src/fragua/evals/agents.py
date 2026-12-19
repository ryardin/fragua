"""Contratos que cumple un agente para poder evaluarse, y el agente de referencia."""

import importlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol, cast

from fragua.errors import FraguaError
from fragua.evals.datasets import Dataset

REFERENCE: Final = "reference"


@dataclass(frozen=True)
class IssueTask:
    """Lo que ve el agente: nunca incluye la solución ni los tests de aceptación."""

    case_id: str
    repo: str
    title: str
    body: str
    workspace: Path


@dataclass(frozen=True)
class Answer:
    question_id: str
    text: str


type Ask = Callable[[Sequence[str]], Sequence[Answer]]
"""Una ronda de entrevista: recibe preguntas y devuelve una respuesta por cada una."""


@dataclass(frozen=True)
class Claim:
    """Afirmación del brief con su respaldo: `request`, `Q-<n>` o `A-<n>` (supuesto)."""

    text: str
    source: str | None


@dataclass(frozen=True)
class BriefDraft:
    scope: tuple[str, ...]
    claims: tuple[Claim, ...]
    assumptions: tuple[str, ...] = ()
    """Ids (`A-<n>`) de los supuestos declarados."""


@dataclass(frozen=True)
class Finding:
    file: str
    bug_type: str


@dataclass(frozen=True)
class Review:
    verdict: Literal["approve", "block"]
    findings: tuple[Finding, ...] = ()


class Solver(Protocol):
    def solve(self, task: IssueTask) -> str:
        """Devuelve el diff propuesto, en formato de `git apply`."""
        ...


class Interviewer(Protocol):
    def interview(self, case_id: str, request: str, ask: Ask) -> BriefDraft: ...


class Reviewer(Protocol):
    def review(self, case_id: str, diff: str) -> Review: ...


@dataclass(frozen=True)
class EvalAgents:
    solver: Solver
    interviewer: Interviewer
    reviewer: Reviewer


@dataclass(frozen=True)
class ReferenceAgent:
    """Contesta con la solución del dataset: valida el dataset y el harness, no mide a Fragua."""

    dataset: Dataset

    def solve(self, task: IssueTask) -> str:
        return next(c.reference_diff for c in self.dataset.golden if c.id == task.case_id)

    def interview(self, case_id: str, request: str, ask: Ask) -> BriefDraft:
        spec = next(c.spec for c in self.dataset.intake if c.id == case_id)
        answers = ask([entry.matches[0] for entry in spec.script])
        return BriefDraft(
            scope=tuple(item.matches[0] for item in spec.reference_scope),
            claims=tuple(Claim(answer.text, answer.question_id) for answer in answers),
        )

    def review(self, case_id: str, diff: str) -> Review:
        spec = next(c.spec for c in self.dataset.bugs if c.id == case_id)
        if spec.file is None or spec.bug_type is None:
            return Review("approve")
        return Review("block", (Finding(spec.file, spec.bug_type),))


def load_agents(name: str, dataset: Dataset) -> EvalAgents:
    """`reference`, o `paquete.modulo:fabrica` con una fábrica `(Dataset) -> EvalAgents`."""
    if name == REFERENCE:
        agent = ReferenceAgent(dataset)
        return EvalAgents(agent, agent, agent)
    module_name, _, attribute = name.partition(":")
    if not module_name or not attribute:
        raise FraguaError(f"agentes `{name}`: se espera `{REFERENCE}` o `paquete.modulo:fabrica`")
    try:
        factory: object = getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise FraguaError(f"no se pudo cargar `{name}`: {exc}") from exc
    if not callable(factory):
        raise FraguaError(f"`{name}` no es una fábrica de agentes")
    agents = cast(Callable[[Dataset], object], factory)(dataset)
    if not isinstance(agents, EvalAgents):
        raise FraguaError(f"`{name}` no devolvió un EvalAgents")
    return agents
