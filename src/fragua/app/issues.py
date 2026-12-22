"""Issues de GitHub, con el token de la App: cuáles están marcados, quién los marcó y sus labels."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from typing import Final
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from fragua.github import API, GitHubError, api_headers
from fragua.state.labels import STYLES, Status, check_transition

_PAGE: Final = 100
_MAX_PAGES: Final = 10
_NEXT: Final = re.compile(r'<([^>]+)>;\s*rel="next"')


@dataclass(frozen=True)
class Marking:
    """Un issue marcado para Fragua, con quién y cuándo lo marcó."""

    repo: str
    number: int
    title: str
    event_id: str
    actor: str
    at: datetime


class _Issue(BaseModel):
    number: int
    title: str
    pull_request: dict[str, object] | None = None


class _Actor(BaseModel):
    login: str


class _Label(BaseModel):
    name: str


class _Event(BaseModel):
    id: int
    event: str
    actor: _Actor | None = None
    label: _Label | None = None
    created_at: datetime


@dataclass
class IssueClient:
    """Lo que Fragua lee y escribe en los issues de un repo.

    `token` da el token de instalación vigente para el repo. Las consultas de issues marcados
    usan ETag: si nada cambió, GitHub responde 304 y no descuenta cuota.
    """

    client: httpx.Client
    token: Callable[[str], str]
    _etags: dict[str, str] = field(default_factory=dict[str, str])

    def marked(self, repo: str) -> list[Marking] | None:
        """Issues abiertos con `ready-for-dev`, o None si nada cambió desde la última consulta."""
        path = (
            f"/repos/{repo}/issues?labels={Status.READY_FOR_DEV}&state=open"
            f"&per_page={_PAGE}&sort=created&direction=asc"
        )
        headers = api_headers(self.token(repo))
        if previous := self._etags.get(repo):
            headers["If-None-Match"] = previous
        response = self._send("GET", path, headers)
        if response.status_code == HTTPStatus.NOT_MODIFIED:
            return None
        self._expect(response, HTTPStatus.OK, f"leer los issues de {repo}")
        issues = _parse(TypeAdapter(list[_Issue]), response.content)
        markings: list[Marking] = []
        for issue in issues:
            if issue.pull_request is not None:
                continue
            marking = self._last_marking(repo, issue)
            if marking is not None:
                markings.append(marking)
        if etag := response.headers.get("etag"):
            self._etags[repo] = etag
        return markings

    def _last_marking(self, repo: str, issue: _Issue) -> Marking | None:
        """La última vez que alguien puso `ready-for-dev` en el issue."""
        url = f"{API}/repos/{repo}/issues/{issue.number}/events?per_page={_PAGE}"
        last: _Event | None = None
        for _ in range(_MAX_PAGES):
            response = self._send("GET", url, api_headers(self.token(repo)), absolute=True)
            self._expect(response, HTTPStatus.OK, f"leer el historial de {repo}#{issue.number}")
            for event in _parse(TypeAdapter(list[_Event]), response.content):
                if (
                    event.event == "labeled"
                    and event.label is not None
                    and event.label.name == Status.READY_FOR_DEV
                ):
                    last = event
            found = _NEXT.search(response.headers.get("link", ""))
            if found is None or not found[1].startswith(f"{API}/"):
                break
            url = found[1]
        if last is None or last.actor is None:
            return None
        return Marking(
            repo,
            issue.number,
            issue.title,
            f"issue-event:{last.id}",
            last.actor.login,
            last.created_at,
        )

    def ensure_labels(self, repo: str) -> None:
        """Crea las labels de estado que le falten al repo."""
        response = self._send(
            "GET", f"/repos/{repo}/labels?per_page={_PAGE}", api_headers(self.token(repo))
        )
        self._expect(response, HTTPStatus.OK, f"leer las labels de {repo}")
        existing = {
            label.name.lower() for label in _parse(TypeAdapter(list[_Label]), response.content)
        }
        for status, style in STYLES.items():
            if status.value in existing:
                continue
            created = self._send(
                "POST",
                f"/repos/{repo}/labels",
                api_headers(self.token(repo)),
                {"name": status.value, "color": style.color, "description": style.description},
            )
            # 422: otro la creó en el medio.
            if created.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
                self._expect(created, HTTPStatus.CREATED, f"crear la label {status} en {repo}")

    def move(self, repo: str, number: int, current: Status, target: Status) -> None:
        """Cambia la label de estado. Primero pone la nueva, para que nunca quede sin ninguna."""
        check_transition(current, target)
        headers = api_headers(self.token(repo))
        added = self._send(
            "POST", f"/repos/{repo}/issues/{number}/labels", headers, {"labels": [target.value]}
        )
        self._expect(added, HTTPStatus.OK, f"poner la label {target} en {repo}#{number}")
        removed = self._send(
            "DELETE", f"/repos/{repo}/issues/{number}/labels/{quote(current.value)}", headers
        )
        # 404: alguien ya la sacó.
        if removed.status_code != HTTPStatus.NOT_FOUND:
            self._expect(removed, HTTPStatus.OK, f"sacar la label {current} de {repo}#{number}")

    def comment(self, repo: str, number: int, body: str) -> None:
        response = self._send(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            api_headers(self.token(repo)),
            {"body": body},
        )
        self._expect(response, HTTPStatus.CREATED, f"comentar en {repo}#{number}")

    def _send(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
        *,
        absolute: bool = False,
    ) -> httpx.Response:
        try:
            return self.client.request(
                method, path if absolute else f"{API}{path}", headers=headers, json=body
            )
        except httpx.HTTPError as exc:
            raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc

    @staticmethod
    def _expect(response: httpx.Response, status: HTTPStatus, what: str) -> None:
        if response.status_code == status:
            return
        if response.status_code in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS) and (
            response.headers.get("x-ratelimit-remaining") == "0"
        ):
            raise GitHubError(f"no se pudo {what}: se alcanzó el límite de consultas de GitHub")
        raise GitHubError(f"no se pudo {what}: GitHub respondió {response.status_code}")


def _parse[T](adapter: TypeAdapter[T], data: bytes) -> T:
    try:
        return adapter.validate_json(data)
    except ValidationError as exc:
        raise GitHubError("GitHub devolvió una respuesta inesperada") from exc
