"""Lectura de GitHub. Este módulo no tiene ninguna operación de escritura."""

import base64
import re
from dataclasses import dataclass
from typing import Final, Protocol

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from fragua.config.models import RepoName
from fragua.errors import FraguaError

API: Final = "https://api.github.com"
_MAX_COMMENTS: Final = 100
_MAX_BODY: Final = 60_000
TOKEN_VARIABLE: Final = "FRAGUA_GITHUB_TOKEN"  # noqa: S105 - es el nombre de la variable


class GitHubError(FraguaError):
    pass


class RepoOwner(BaseModel):
    login: str
    type: str
    """`User` o `Organization`."""


class RepoInfo(BaseModel):
    full_name: RepoName
    default_branch: str
    private: bool
    archived: bool
    owner: RepoOwner | None = None

    @property
    def personal_owner(self) -> str | None:
        """La cuenta dueña del repo, si es de una persona y no de una organización."""
        return self.owner.login if self.owner and self.owner.type == "User" else None


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    """Descripción y comentarios."""
    closed: bool


class GitHubReader(Protocol):
    def repo(self, name: str) -> RepoInfo: ...


class _User(BaseModel):
    login: str


class _IssueData(BaseModel):
    title: str
    body: str | None
    state: str
    comments: int
    pull_request: dict[str, object] | None = None


class _Comment(BaseModel):
    user: _User | None
    body: str | None


def api_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "fragua",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def parse_repo_name(text: str) -> str:
    """Acepta `owner/repo` o la dirección del repo en GitHub."""
    name = re.sub(r"^(https://github\.com/|git@github\.com:)", "", text.strip())
    name = name.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", name) or name.endswith(("/.", "/..")):
        raise GitHubError(f"`{text}` no es un repo de GitHub: se espera owner/repo")
    return name


def parse_issue(text: str) -> tuple[str, int]:
    """Acepta `owner/repo#12` o la dirección del issue en GitHub."""
    match = re.fullmatch(r"(.+?)(?:#|/issues/)([1-9][0-9]{0,9})/?(?:[?#].*)?", text.strip())
    if match is None:
        raise GitHubError(f"`{text}` no es un issue: se espera owner/repo#12")
    return parse_repo_name(match[1]), int(match[2])


@dataclass(frozen=True)
class HttpGitHub:
    client: httpx.Client
    token: str | None = None

    def repo(self, name: str) -> RepoInfo:
        return self._get(TypeAdapter(RepoInfo), name)

    def issue(self, name: str, number: int) -> Issue:
        path = f"/issues/{number}"
        data = self._get(TypeAdapter(_IssueData), name, path)
        if data.pull_request is not None:
            raise GitHubError(f"{name}#{number} es un pull request, no un issue")
        parts = [data.body or ""]
        if data.comments:
            adapter = TypeAdapter(list[_Comment])
            comments = self._get(adapter, name, f"{path}/comments?per_page={_MAX_COMMENTS}")
            parts += [
                f"Comentario de {item.user.login if item.user else 'usuario borrado'}:\n{item.body}"
                for item in comments
            ]
        body = "\n\n".join(part for part in parts if part).replace("\r\n", "\n")
        if len(body) > _MAX_BODY or data.comments > _MAX_COMMENTS:
            body = f"{body[:_MAX_BODY]}\n[la conversación sigue, pero es demasiado larga]"
        return Issue(number, data.title, body, data.state == "closed")

    def _get[T](self, adapter: TypeAdapter[T], name: str, path: str = "") -> T:
        headers = api_headers(self.token)
        try:
            response = self.client.get(
                f"{API}/repos/{name}{path}", headers=headers, follow_redirects=True
            )
        except httpx.HTTPError as exc:
            raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise GitHubError(self._explain(name, path, response))
        try:
            return adapter.validate_json(response.content)
        except ValidationError as exc:
            raise GitHubError("GitHub devolvió una respuesta inesperada") from exc

    def _explain(self, name: str, path: str, response: httpx.Response) -> str:
        match response.status_code:
            case 404 | 410 if path:
                number = path.split("/")[2]
                return f"`{name}` no tiene un issue #{number}, o es privado y falta un token" + (
                    " con permiso de lectura sobre Issues" if self.token else ""
                )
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
