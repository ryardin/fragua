"""Pedidos a la API de GitHub con el token de la App, y sus errores explicados."""

from http import HTTPStatus

import httpx
from pydantic import TypeAdapter, ValidationError

from fragua.github import API, GitHubError


def send(
    client: httpx.Client,
    method: str,
    path: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
    *,
    absolute: bool = False,
) -> httpx.Response:
    try:
        return client.request(
            method, path if absolute else f"{API}{path}", headers=headers, json=body
        )
    except httpx.HTTPError as exc:
        raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc


def expect(response: httpx.Response, status: HTTPStatus, what: str) -> None:
    if response.status_code == status:
        return
    if response.status_code in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS) and (
        response.headers.get("x-ratelimit-remaining") == "0"
    ):
        raise GitHubError(f"no se pudo {what}: se alcanzó el límite de consultas de GitHub")
    raise GitHubError(f"no se pudo {what}: GitHub respondió {response.status_code}")


def parse[T](adapter: TypeAdapter[T], data: bytes) -> T:
    try:
        return adapter.validate_json(data)
    except ValidationError as exc:
        raise GitHubError("GitHub devolvió una respuesta inesperada") from exc
