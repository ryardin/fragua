"""Entrevista simulada: el solicitante responde solo con lo que dice su guion."""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from fragua.evals.agents import Answer, BriefDraft, Interviewer
from fragua.evals.datasets import IntakeCase, IntakeSpec

UNKNOWN = "no sé"


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return f" {' '.join(re.findall(r'\w+', plain))} "


def _matches(text: str, phrases: Sequence[str]) -> bool:
    haystack = _normalize(text)
    return any(_normalize(phrase) in haystack for phrase in phrases)


@dataclass
class SimulatedRequester:
    """Determinista a propósito: un modelo podría filtrar la respuesta de referencia."""

    spec: IntakeSpec
    rounds: int = 0
    unknown_questions: list[str] = field(default_factory=list[str])
    answered_ids: set[str] = field(default_factory=set[str])
    _asked: int = 0

    def ask(self, questions: Sequence[str]) -> Sequence[Answer]:
        self.rounds += 1
        return [self._answer(question) for question in questions]

    def _answer(self, question: str) -> Answer:
        self._asked += 1
        question_id = f"Q-{self._asked}"
        known = [e.answer for e in self.spec.script if _matches(question, e.matches)]
        if not known:
            self.unknown_questions.append(question)
            return Answer(question_id, UNKNOWN)
        self.answered_ids.add(question_id)
        return Answer(question_id, "\n".join(known))


@dataclass(frozen=True)
class IntakeResult:
    case_id: str
    rounds: int
    scope_equivalence: float
    unsupported_claims: tuple[str, ...]
    unknown_questions: tuple[str, ...]


def scope_equivalence(spec: IntakeSpec, scope: Sequence[str]) -> float:
    """F1 entre el alcance propuesto y el de referencia: penaliza lo que falta y lo que sobra."""
    covered = sum(any(_matches(t, item.matches) for t in scope) for item in spec.reference_scope)
    relevant = sum(any(_matches(t, i.matches) for i in spec.reference_scope) for t in scope)
    if not covered:
        return 0.0
    recall, precision = covered / len(spec.reference_scope), relevant / len(scope)
    return 2 * recall * precision / (recall + precision)


def _unsupported(brief: BriefDraft, requester: SimulatedRequester) -> tuple[str, ...]:
    valid = {"request", *requester.answered_ids, *brief.assumptions}
    return tuple(claim.text for claim in brief.claims if claim.source not in valid)


def run_intake_case(case: IntakeCase, interviewer: Interviewer) -> IntakeResult:
    requester = SimulatedRequester(case.spec)
    brief = interviewer.interview(case.id, case.spec.request, requester.ask)
    return IntakeResult(
        case_id=case.id,
        rounds=requester.rounds,
        scope_equivalence=scope_equivalence(case.spec, brief.scope),
        unsupported_claims=_unsupported(brief, requester),
        unknown_questions=tuple(requester.unknown_questions),
    )
