"""Lectura de GitHub. Este módulo no tiene ninguna operación de escritura."""

import base64
import re
from dataclasses import dataclass
from typing import Final, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from fragua.config.models import RepoName
from fragua.errors import FraguaError

API: Final = "https://api.github.com"
TOKEN_VARIABLE: Final = "FRAGUA_GITHUB_TOKEN"  # noqa: S105 - es el nombre de la variable


class GitHubError(FraguaError):
    pass


class RepoInfo(BaseModel):
    full_name: RepoName
    default_branch: str
    private: bool
    archived: bool


class GitHubReader(Protocol):
    def repo(self, name: str) -> RepoInfo: ...


def parse_repo_name(text: str) -> str:
    """Acepta `owner/repo` o la dirección del repo en GitHub."""
    name = re.sub(r"^(https://github\.com/|git@github\.com:)", "", text.strip())
    name = name.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", name) or name.endswith(("/.", "/..")):
        raise GitHubError(f"`{text}` no es un repo de GitHub: se espera owner/repo")
    return name


@dataclass(frozen=True)
class HttpGitHub:
    client: httpx.Client
    token: str | None = None

    def repo(self, name: str) -> RepoInfo:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "fragua",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.client.get(
                f"{API}/repos/{name}", headers=headers, follow_redirects=True
            )
        except httpx.HTTPError as exc:
            raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise GitHubError(self._explain(name, response))
        try:
            return RepoInfo.model_validate_json(response.content)
        except ValidationError as exc:
            raise GitHubError("GitHub devolvió una respuesta inesperada") from exc

    def _explain(self, name: str, response: httpx.Response) -> str:
        match response.status_code:
            case 401:
                return f"GitHub rechazó el token de {TOKEN_VARIABLE}: venció o es incorrecto"
            case 404 if self.token:
                return f"`{name}` no existe o el token no tiene acceso a ese repo"
            case 404:
                return (
                    f"`{name}` no existe o es privado. Si es privado, creá un token de solo "
                    f"lectura para ese repo y guardalo en la variable {TOKEN_VARIABLE}"
                )
            case 403 | 429 if response.headers.get("x-ratelimit-remaining") == "0":
                return "se alcanzó el límite de consultas de GitHub; probá más tarde" + (
                    "" if self.token else f" o definí {TOKEN_VARIABLE}, que lo amplía"
                )
            case status:
                return f"GitHub respondió {status} al consultar `{name}`"


def clone_url(name: str) -> str:
    return f"https://github.com/{name}.git"


def git_credentials(token: str | None) -> dict[str, str]:
    """Entorno para que git use solo este token, sin escribirlo en disco ni en los argumentos."""
    settings = [("credential.helper", "")]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        header = f"Authorization: Basic {basic}"
        settings.append(("http.https://github.com/.extraHeader", header))
    env = {"GIT_CONFIG_COUNT": str(len(settings))}
    for index, (key, value) in enumerate(settings):
        env |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    return env
