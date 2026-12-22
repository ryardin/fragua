"""La App frente a GitHub: su instalación en cada repo y los tokens de cada corrida.

Un token de instalación vale una hora y solo para el repo de la corrida. Se revoca al terminar,
salga bien o mal. Nunca entra al sandbox: lo usa Fragua desde afuera.
"""

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Final

import httpx
import jwt
from pydantic import BaseModel, SecretStr, ValidationError

from fragua.app.credentials import AppCredentials
from fragua.app.manifest import PERMISSIONS
from fragua.clock import utc_now
from fragua.github import API, GitHubError, api_headers

_LEVELS: Final = {"read": 1, "write": 2}
_CLOCK_SKEW: Final = timedelta(seconds=60)
_JWT_LIFE: Final = timedelta(minutes=9)


class _Account(BaseModel):
    login: str


class Installation(BaseModel):
    id: int
    account: _Account
    permissions: dict[str, str]

    def missing_permissions(self) -> dict[str, str]:
        """Permisos que Fragua necesita y la instalación no tiene, con el nivel que falta."""
        return {
            name: level
            for name, level in PERMISSIONS.items()
            if _LEVELS.get(self.permissions.get(name, ""), 0) < _LEVELS[level]
        }


class _AppData(BaseModel):
    id: int
    slug: str
    html_url: str
    owner: _Account


class InstallationToken(BaseModel):
    token: SecretStr
    expires_at: datetime


@dataclass(frozen=True)
class GitHubApp:
    client: httpx.Client
    credentials: AppCredentials
    now: Callable[[], datetime] = utc_now

    def app_jwt(self) -> str:
        """Identifica a la App, no a una instalación. GitHub acepta hasta 10 minutos."""
        issued = self.now() - _CLOCK_SKEW
        claims = {
            "iat": int(issued.timestamp()),
            "exp": int((issued + _JWT_LIFE).timestamp()),
            "iss": self.credentials.client_id,
        }
        try:
            return jwt.encode(claims, self.credentials.pem.get_secret_value(), algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError) as exc:
            raise GitHubError(
                "la clave privada de la App no es válida. Creá la App de nuevo con "
                "`fragua app create --replace`"
            ) from exc

    def current(self) -> AppCredentials:
        """Comprueba que GitHub acepta la clave y trae el nombre y la dirección actuales.

        El usuario puede renombrar la App en GitHub, y con el nombre cambia su dirección.
        """
        response = self._request("GET", "/app", self.app_jwt(), {HTTPStatus.OK})
        found = _parse(_AppData, response)
        if found.id != self.credentials.id:
            raise GitHubError("GitHub devolvió los datos de otra App")
        return self.credentials.model_copy(
            update={"slug": found.slug, "html_url": found.html_url, "owner": found.owner.login}
        )

    def installation(self, repo: str) -> Installation | None:
        """La instalación de la App en el repo, o None si no está instalada ahí."""
        response = self._request(
            "GET",
            f"/repos/{repo}/installation",
            self.app_jwt(),
            {HTTPStatus.OK, HTTPStatus.NOT_FOUND},
        )
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None
        return _parse(Installation, response)

    def issue_token(self, installation: Installation, repo: str) -> InstallationToken:
        """Token de una hora, limitado al repo y a los permisos de Fragua."""
        body = {"repositories": [repo.split("/", 1)[1]], "permissions": dict(PERMISSIONS)}
        response = self._request(
            "POST",
            f"/app/installations/{installation.id}/access_tokens",
            self.app_jwt(),
            {HTTPStatus.CREATED},
            body,
        )
        return _parse(InstallationToken, response)

    def revoke(self, token: InstallationToken) -> None:
        # 401: ya venció o ya estaba revocado. Para lo que importa, es lo mismo.
        self._request(
            "DELETE",
            "/installation/token",
            token.token.get_secret_value(),
            {HTTPStatus.NO_CONTENT, HTTPStatus.UNAUTHORIZED},
        )

    @contextmanager
    def run_token(self, repo: str) -> Generator[InstallationToken]:
        """Token para una corrida, revocado al salir del bloque aunque falle."""
        installation = self.installation(repo)
        if installation is None:
            raise GitHubError(
                f"la App {self.credentials.slug} no está instalada en {repo}. "
                f"Instalala desde {self.credentials.install_url}"
            )
        if missing := installation.missing_permissions():
            raise GitHubError(
                f"a la App {self.credentials.slug} le faltan permisos en {repo}: "
                f"{describe_permissions(missing)}. Aceptalos en {self.credentials.html_url}"
            )
        token = self.issue_token(installation, repo)
        try:
            yield token
        except BaseException as exc:
            try:
                self.revoke(token)
            except GitHubError as revoke_error:
                exc.add_note(f"Además, no se pudo revocar el token: {revoke_error}")
            raise
        else:
            self.revoke(token)

    def _request(
        self,
        method: str,
        path: str,
        token: str,
        expected: set[HTTPStatus],
        body: Mapping[str, object] | None = None,
    ) -> httpx.Response:
        try:
            response = self.client.request(
                method, f"{API}{path}", headers=api_headers(token), json=body
            )
        except httpx.HTTPError as exc:
            raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc
        if response.status_code in expected:
            return response
        match response.status_code:
            case 401:
                raise GitHubError(
                    f"GitHub rechazó la clave de la App {self.credentials.slug}: se borró la "
                    "App o se cambió su clave. Creala de nuevo con `fragua app create --replace`"
                )
            case 403 | 422 if "access_tokens" in path:
                raise GitHubError(
                    f"GitHub no dio un token para {path}: revisá que la App tenga los permisos "
                    f"que pide Fragua en {self.credentials.html_url}"
                )
            case status:
                raise GitHubError(f"GitHub respondió {status} a {method} {path}")


_NAMES: Final = {
    "contents": "contenido",
    "pull_requests": "pull requests",
    "issues": "issues",
    "checks": "checks",
    "actions": "Actions",
    "statuses": "estados de commits",
    "metadata": "metadatos",
}
_LEVEL_NAMES: Final = {"read": "lectura", "write": "escritura"}


def describe_permissions(permissions: dict[str, str]) -> str:
    return ", ".join(
        f"{_NAMES.get(name, name)} ({_LEVEL_NAMES.get(level, level)})"
        for name, level in permissions.items()
    )


def _parse[T: BaseModel](model: type[T], response: httpx.Response) -> T:
    try:
        return model.model_validate_json(response.content)
    except ValidationError as exc:
        raise GitHubError("GitHub devolvió una respuesta inesperada") from exc


_REFRESH_BEFORE: Final = timedelta(minutes=5)


@dataclass
class TokenCache:
    """Tokens de instalación para consultar, uno por repo, reusados mientras les quede vida.

    Al cerrar se revocan todos. Las escrituras de una corrida usan `run_token`, aparte.
    """

    app: GitHubApp
    _tokens: dict[str, InstallationToken] = field(default_factory=dict[str, InstallationToken])

    def __call__(self, repo: str) -> str:
        key = repo.lower()
        current = self._tokens.get(key)
        if current is None or current.expires_at - _REFRESH_BEFORE <= self.app.now():
            installation = self.app.installation(repo)
            if installation is None:
                raise GitHubError(
                    f"la App {self.app.credentials.slug} no está instalada en {repo}. "
                    f"Instalala desde {self.app.credentials.install_url}"
                )
            if current is not None:
                self._revoke(current)
            current = self.app.issue_token(installation, repo)
            self._tokens[key] = current
        return current.token.get_secret_value()

    def close(self) -> None:
        for token in self._tokens.values():
            self._revoke(token)
        self._tokens.clear()

    def _revoke(self, token: InstallationToken) -> None:
        with suppress(GitHubError):  # Si falla, vence sola en menos de una hora.
            self.app.revoke(token)
