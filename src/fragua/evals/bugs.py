"""Mide al Reviewer con bugs sembrados y diffs limpios."""

from dataclasses import dataclass

from fragua.evals.agents import Finding, Reviewer
from fragua.evals.datasets import SeededBugCase


@dataclass(frozen=True)
class BugResult:
    case_id: str
    seeded: bool
    blocked: bool
    detected: bool


def run_bug_case(case: SeededBugCase, reviewer: Reviewer) -> BugResult:
    """Detectar es bloquear señalando el archivo y el tipo correctos, no solo bloquear."""
    review = reviewer.review(case.id, case.diff)
    blocked = review.verdict == "block"
    spec = case.spec
    detected = (
        blocked
        and spec.file is not None
        and spec.bug_type is not None
        and Finding(spec.file, spec.bug_type) in review.findings
    )
    return BugResult(case.id, spec.kind == "seeded", blocked, detected)
