"""Qué protecciones tiene la rama base, leídas sin permiso de administración.

Las reglas nuevas de GitHub (rulesets) se leen con permiso de metadatos. La protección clásica
solo se ve con permiso de administración, que la App no pide: de ella se sabe que existe, no
qué exige.
"""

from dataclasses import dataclass
from http import HTTPStatus
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from fragua.github import API, GitHubError, api_headers


class _Branch(BaseModel):
    protected: bool


class _Rule(BaseModel):
    type: str
    parameters: dict[str, object] | None = None


@dataclass(frozen=True)
class Protection:
    protected: bool
    """La rama tiene alguna protección, clásica o con reglas."""
    rule_types: frozenset[str]
    approvals: int
    dismisses_stale: bool

    @property
    def classic_only(self) -> bool:
        return self.protected and not self.rule_types

    @property
    def merge_queue(self) -> bool:
        return "merge_queue" in self.rule_types

    def missing(self) -> tuple[str, ...]:
        """Lo que falta para que GitHub haga cumplir lo que Fragua necesita, en palabras."""
        if self.classic_only:
            return ()
        gaps: list[str] = []
        if "required_status_checks" not in self.rule_types:
            gaps.append("exigir que la CI pase antes de integrar")
        if self.approvals < 1:
            gaps.append("exigir la aprobación de una persona")
        elif not self.dismisses_stale:
            gaps.append("descartar las aprobaciones cuando cambia el código del PR")
        return tuple(gaps)


def _number(value: object) -> int:
    return value if isinstance(value, int) else 0


def read_protection(client: httpx.Client, token: str | None, repo: str, branch: str) -> Protection:
    branch_path = quote(branch, safe="")
    branch_data = _get(client, token, f"/repos/{repo}/branches/{branch_path}")
    rules_data = _get(client, token, f"/repos/{repo}/rules/branches/{branch_path}")
    try:
        protected = _Branch.model_validate_json(branch_data).protected
        rules = TypeAdapter(list[_Rule]).validate_json(rules_data)
    except ValidationError as exc:
        raise GitHubError("GitHub devolvió una respuesta inesperada sobre la rama") from exc
    approvals = 0
    dismisses = False
    for rule in rules:
        if rule.type == "pull_request" and rule.parameters is not None:
            required = _number(rule.parameters.get("required_approving_review_count"))
            approvals = max(approvals, required)
            dismisses = dismisses or rule.parameters.get("dismiss_stale_reviews_on_push") is True
    return Protection(
        protected or bool(rules),
        frozenset(rule.type for rule in rules),
        approvals,
        dismisses,
    )


def _get(client: httpx.Client, token: str | None, path: str) -> bytes:
    try:
        response = client.get(f"{API}{path}", headers=api_headers(token))
    except httpx.HTTPError as exc:
        raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc
    if response.status_code != HTTPStatus.OK:
        raise GitHubError(f"GitHub respondió {response.status_code} al leer las reglas de la rama")
    return response.content


def describe(protection: Protection, branch: str) -> tuple[str, ...]:
    """Qué decirle al usuario sobre la rama base al conectar el repo."""
    if protection.classic_only:
        return (
            f"La rama {branch} tiene protección clásica. Fragua no puede ver qué exige sin "
            "permiso de administración, que no pide: revisá en GitHub que exija la CI en verde, "
            "la aprobación de una persona y que descarte las aprobaciones cuando cambia el código.",
        )
    lines: list[str] = []
    if protection.merge_queue:
        lines.append(f"La rama {branch} usa merge queue: Fragua va a integrar por ahí.")
    if gaps := protection.missing():
        lines.append(f"A la rama {branch} le falta: {'; '.join(gaps)}.")
        lines.append(
            "Fragua puede abrir PRs igual, pero GitHub no impide que alguien integre sin esos "
            "controles, y Fragua nunca va a integrar sin aprobación de una persona."
        )
    else:
        lines.append(f"La rama {branch} exige la CI, una aprobación y descarta las viejas.")
    return tuple(lines)
