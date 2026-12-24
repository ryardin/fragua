"""Rama, commit y PR en borrador, con el token de la App.

El commit se arma con la API de git de GitHub, no con `git push`: así GitHub lo firma y queda
"Verified", que muchos repos exigen. Solo se suben los archivos que cambian; el resto lo pone
GitHub desde la versión base.
"""

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import Final
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from fragua.app.issues import IssueClient
from fragua.app.rest import expect, parse, send
from fragua.github import GitHubError, api_headers
from fragua.state.labels import Status

_DRAFT_NOT_SUPPORTED: Final = "draft"


@dataclass(frozen=True)
class FileChange:
    path: str
    mode: str
    """Como en git: `100644`, o `100755` si es ejecutable."""
    content: bytes | None
    """`None` si el archivo se borra."""


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    draft: bool
    reused: bool = False
    """Ya estaba abierto para la rama: se actualizó en vez de abrir otro."""


@dataclass(frozen=True)
class LineComment:
    """Comentario de una review sobre una línea del archivo nuevo."""

    path: str
    line: int
    body: str


class PullState(StrEnum):
    OPEN = "abierto"
    CLOSED = "cerrado"
    MERGED = "integrado"


class _Sha(BaseModel):
    sha: str


class _Pull(BaseModel):
    number: int
    html_url: str
    draft: bool = False


class _PullState(BaseModel):
    state: str
    merged: bool = False


class _Head(BaseModel):
    sha: str


class _PullDetails(BaseModel):
    node_id: str
    state: str
    merged: bool = False
    draft: bool = False
    head: _Head


@dataclass(frozen=True)
class PullDetails:
    state: "PullState"
    head: str
    """El último commit del PR."""
    draft: bool


class _Reviewer(BaseModel):
    login: str


class _Review(BaseModel):
    id: int
    user: _Reviewer | None = None
    state: str
    commit_id: str | None = None


@dataclass(frozen=True)
class PullReview:
    """Una review del PR, en el orden en que se publicó."""

    id: int
    user: str
    state: str
    """`APPROVED`, `CHANGES_REQUESTED`, `COMMENTED`, `DISMISSED`..."""
    commit: str
    """El commit que se revisó."""


class Merge(StrEnum):
    MERGED = "integrado"
    QUEUED = "en la cola"
    MOVED = "movido"
    """La punta del PR ya no es el commit indicado: hay que volver a mirar."""
    REFUSED = "rechazado"


@dataclass(frozen=True)
class Merged:
    result: Merge
    message: str = ""
    """Lo que dijo GitHub si no integró."""


def _graph_error(response: httpx.Response) -> str | None:
    """El primer error de una respuesta de GraphQL, o None si no hubo."""
    try:
        errors = TypeAdapter(_GraphErrors).validate_json(response.content).errors
    except ValidationError:
        return "respuesta inesperada"
    if not errors:
        return None
    return errors[0].message or "error sin detalle"


class _MergeReply(BaseModel):
    message: str = ""


@dataclass(frozen=True)
class Queue:
    """La merge queue de la rama base del PR, vista desde el PR."""

    enabled: bool
    queued: bool
    """El PR está en la cola ahora."""
    removed: str | None = None
    """Por qué salió de la cola la última vez, si salió alguna vez."""


class _Removed(BaseModel):
    reason: str | None = None


class _Timeline(BaseModel):
    nodes: list[_Removed]


class _QueuePull(BaseModel):
    isMergeQueueEnabled: bool
    isInMergeQueue: bool
    timelineItems: _Timeline


class _QueueRepo(BaseModel):
    pullRequest: _QueuePull


class _QueueData(BaseModel):
    repository: _QueueRepo


class _QueueReply(BaseModel):
    data: _QueueData


_QUEUE: Final = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, "
    "name: $name) { pullRequest(number: $number) { isMergeQueueEnabled isInMergeQueue "
    "timelineItems(last: 1, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) "
    "{ nodes { ... on RemovedFromMergeQueueEvent { reason } } } } } }"
)
_ENQUEUE: Final = (
    "mutation($id: ID!, $head: GitObjectID!) { enqueuePullRequest(input: "
    "{pullRequestId: $id, expectedHeadOid: $head}) { mergeQueueEntry { state } } }"
)


class _GraphError(BaseModel):
    message: str = ""


class _GraphErrors(BaseModel):
    errors: list[_GraphError] | None = None


_READY: Final = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)


class _BranchPull(BaseModel):
    state: str
    merged_at: str | None = None


class _Ref(BaseModel):
    ref: str


class _Login(BaseModel):
    login: str


class _Commit(BaseModel):
    author: _Login | None = None


class _Comparison(BaseModel):
    total_commits: int
    commits: list[_Commit]


_MAX_TITLE: Final = 255
_MAX_SUMMARY: Final = 60_000
AGENT_PREFIX: Final = "agent/"
"""Las ramas que crea Fragua."""


@dataclass(frozen=True)
class PullClient:
    client: httpx.Client
    token: Callable[[str], str]

    def push(
        self,
        repo: str,
        branch: str,
        base_commit: str,
        base_tree: str,
        message: str,
        changes: Sequence[FileChange],
        merge: str | None = None,
    ) -> str:
        """Deja la rama apuntando a un commit nuevo sobre `base_commit`. Devuelve su sha.

        `base_commit` es el padre: la base del repo, o el commit anterior del PR. Con `merge`, el
        commit también tiene de padre a ese commit de la base: así el PR se pone al día con ella.
        `base_tree` es el árbol sobre el que se aplican los cambios.
        """
        entries: list[dict[str, object]] = []
        for change in changes:
            sha: str | None = None
            if change.content is not None:
                sha = self._post(
                    repo,
                    "git/blobs",
                    {"content": base64.b64encode(change.content).decode(), "encoding": "base64"},
                    f"subir {change.path}",
                )
            entries.append({"path": change.path, "mode": change.mode, "type": "blob", "sha": sha})
        # Sin cambios (para volver a correr la CI), el commit reusa el árbol de la base.
        tree = (
            self._post(
                repo, "git/trees", {"base_tree": base_tree, "tree": entries}, "armar el árbol"
            )
            if entries
            else base_tree
        )
        commit = self._post(
            repo,
            "git/commits",
            {"message": message, "tree": tree, "parents": [base_commit, *filter(None, [merge])]},
            "crear el commit",
        )
        self._point(repo, branch, commit)
        return commit

    def open_draft(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        """Abre el PR en borrador, o actualiza el que ya esté abierto para esa rama."""
        owner = repo.split("/")[0]
        found = self._request(
            "GET", f"/repos/{repo}/pulls?head={quote(f'{owner}:{branch}')}&state=open", repo
        )
        expect(found, HTTPStatus.OK, f"buscar el PR de {branch}")
        existing = parse(TypeAdapter(list[_Pull]), found.content)
        if existing:
            pull = existing[0]
            updated = self._request(
                "PATCH", f"/repos/{repo}/pulls/{pull.number}", repo, {"title": title, "body": body}
            )
            expect(updated, HTTPStatus.OK, f"actualizar el PR #{pull.number}")
            return PullRequest(pull.number, pull.html_url, pull.draft, reused=True)
        fields: dict[str, object] = {"title": title, "head": branch, "base": base, "body": body}
        created = self._request("POST", f"/repos/{repo}/pulls", repo, {**fields, "draft": True})
        if (
            created.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
            and _DRAFT_NOT_SUPPORTED in created.text.lower()
        ):
            # Los repos privados de cuentas gratuitas no tienen PRs en borrador.
            created = self._request("POST", f"/repos/{repo}/pulls", repo, fields)
        expect(created, HTTPStatus.CREATED, f"abrir el PR de {branch}")
        pull = parse(TypeAdapter(_Pull), created.content)
        return PullRequest(pull.number, pull.html_url, pull.draft)

    def state(self, repo: str, number: int) -> PullState:
        found = self._request("GET", f"/repos/{repo}/pulls/{number}", repo)
        expect(found, HTTPStatus.OK, f"leer el PR #{number}")
        pull = parse(TypeAdapter(_PullState), found.content)
        if pull.merged:
            return PullState.MERGED
        return PullState.OPEN if pull.state == "open" else PullState.CLOSED

    def details(self, repo: str, number: int) -> PullDetails:
        return self._details(repo, number)[0]

    def _details(self, repo: str, number: int) -> tuple[PullDetails, str]:
        found = self._request("GET", f"/repos/{repo}/pulls/{number}", repo)
        expect(found, HTTPStatus.OK, f"leer el PR #{number}")
        pull = parse(TypeAdapter(_PullDetails), found.content)
        state = (
            PullState.MERGED
            if pull.merged
            else PullState.OPEN
            if pull.state == "open"
            else PullState.CLOSED
        )
        return PullDetails(state, pull.head.sha, pull.draft), pull.node_id

    def reviews(self, repo: str, number: int) -> list[PullReview]:
        """Las reviews del PR, de la más vieja a la más nueva (hasta 100)."""
        found = self._request("GET", f"/repos/{repo}/pulls/{number}/reviews?per_page=100", repo)
        expect(found, HTTPStatus.OK, f"leer las revisiones del PR #{number}")
        return [
            PullReview(review.id, review.user.login, review.state, review.commit_id)
            for review in parse(TypeAdapter(list[_Review]), found.content)
            if review.user is not None and review.commit_id is not None
        ]

    def ready(self, repo: str, number: int) -> None:
        """Saca el PR de borrador. La API REST no lo permite: va por GraphQL."""
        details, node = self._details(repo, number)
        if not details.draft:
            return
        response = send(
            self.client,
            "POST",
            "/graphql",
            api_headers(self.token(repo)),
            {"query": _READY, "variables": {"id": node}},
        )
        expect(response, HTTPStatus.OK, f"sacar de borrador el PR #{number}")
        if _graph_error(response) is not None:
            raise GitHubError(f"no se pudo sacar de borrador el PR #{number}")

    def queue(self, repo: str, number: int) -> Queue:
        """Si la rama base tiene merge queue, si el PR está en ella y por qué salió."""
        owner, name = repo.split("/", 1)
        variables: dict[str, object] = {"owner": owner, "name": name, "number": number}
        response = self._graph({"query": _QUEUE, "variables": variables}, repo)
        expect(response, HTTPStatus.OK, f"leer la merge queue del PR #{number}")
        if _graph_error(response) is not None:
            raise GitHubError(f"no se pudo leer la merge queue del PR #{number}")
        pull = parse(TypeAdapter(_QueueReply), response.content).data.repository.pullRequest
        removed = pull.timelineItems.nodes
        reason = (removed[-1].reason or "sin motivo") if removed else None
        return Queue(pull.isMergeQueueEnabled, pull.isInMergeQueue, reason)

    def enqueue(self, repo: str, number: int, sha: str) -> Merged:
        """Pone el PR en la merge queue, solo si su punta sigue siendo `sha`."""
        _, node = self._details(repo, number)
        variables: dict[str, object] = {"id": node, "head": sha}
        response = self._graph({"query": _ENQUEUE, "variables": variables}, repo)
        expect(response, HTTPStatus.OK, f"poner el PR #{number} en la merge queue")
        if (error := _graph_error(response)) is not None:
            return Merged(Merge.REFUSED, error[:_MAX_TITLE])
        return Merged(Merge.QUEUED)

    def _graph(self, body: dict[str, object], repo: str) -> httpx.Response:
        return send(self.client, "POST", "/graphql", api_headers(self.token(repo)), body)

    def merge(self, repo: str, number: int, sha: str, title: str) -> Merged:
        """Integra con squash, solo si la punta del PR sigue siendo `sha`."""
        body: dict[str, object] = {
            "sha": sha,
            "merge_method": "squash",
            "commit_title": title[:_MAX_TITLE],
        }
        response = self._request("PUT", f"/repos/{repo}/pulls/{number}/merge", repo, body)
        if response.status_code == HTTPStatus.OK:
            return Merged(Merge.MERGED)
        if response.status_code == HTTPStatus.CONFLICT:
            return Merged(Merge.MOVED)
        if response.status_code in (HTTPStatus.METHOD_NOT_ALLOWED, HTTPStatus.UNPROCESSABLE_ENTITY):
            try:
                message = TypeAdapter(_MergeReply).validate_json(response.content).message
            except ValidationError:
                message = ""
            return Merged(Merge.REFUSED, message[:_MAX_TITLE])
        expect(response, HTTPStatus.OK, f"integrar el PR #{number}")
        return Merged(Merge.REFUSED)

    def check_run(
        self, repo: str, sha: str, name: str, conclusion: str, title: str, summary: str
    ) -> None:
        """Publica un check ya terminado sobre el commit: así se ve en el PR."""
        body: dict[str, object] = {
            "name": name,
            "head_sha": sha,
            "status": "completed",
            "conclusion": conclusion,
            "output": {"title": title[:_MAX_TITLE], "summary": summary[:_MAX_SUMMARY]},
        }
        response = self._request("POST", f"/repos/{repo}/check-runs", repo, body)
        expect(response, HTTPStatus.CREATED, f"publicar el check {name}")

    def review(
        self, repo: str, number: int, sha: str, body: str, comments: Sequence[LineComment]
    ) -> None:
        """Publica una review de tipo comentario: nunca aprueba ni pide cambios."""
        fields: dict[str, object] = {
            "commit_id": sha,
            "event": "COMMENT",
            "body": body[:_MAX_SUMMARY],
        }
        inline = [
            {"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body[:_MAX_SUMMARY]}
            for c in comments
        ]
        path = f"/repos/{repo}/pulls/{number}/reviews"
        response = self._request("POST", path, repo, {**fields, "comments": inline})
        if response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY and inline:
            # GitHub rechaza toda la review si una línea no está en el diff: van en el cuerpo.
            listed = "\n\n".join(f"`{c.path}:{c.line}` {c.body}" for c in comments)
            fields["body"] = f"{body}\n\n{listed}"[:_MAX_SUMMARY]
            response = self._request("POST", path, repo, fields)
        expect(response, HTTPStatus.OK, f"publicar la revisión del PR #{number}")

    def agent_branches(self, repo: str) -> list[str]:
        """Las ramas `agent/...` del repo (hasta 100)."""
        found = self._request(
            "GET", f"/repos/{repo}/git/matching-refs/heads/{AGENT_PREFIX}?per_page=100", repo
        )
        expect(found, HTTPStatus.OK, f"listar las ramas de Fragua en {repo}")
        refs = parse(TypeAdapter(list[_Ref]), found.content)
        return [ref.ref.removeprefix("refs/heads/") for ref in refs]

    def pulls_of(self, repo: str, branch: str) -> list[PullState]:
        """El estado de cada PR que salió de la rama, abierto o no."""
        owner = repo.split("/")[0]
        found = self._request(
            "GET", f"/repos/{repo}/pulls?head={quote(f'{owner}:{branch}')}&state=all", repo
        )
        expect(found, HTTPStatus.OK, f"buscar los PRs de {branch}")
        return [
            PullState.MERGED
            if pull.merged_at
            else PullState.OPEN
            if pull.state == "open"
            else PullState.CLOSED
            for pull in parse(TypeAdapter(list[_BranchPull]), found.content)
        ]

    def authors(self, repo: str, base: str, branch: str) -> list[str | None] | None:
        """Quién hizo cada commit de la rama que no está en la base. None si no se sabe."""
        found = self._request("GET", f"/repos/{repo}/compare/{quote(base)}...{quote(branch)}", repo)
        if found.status_code == HTTPStatus.NOT_FOUND:
            return None
        expect(found, HTTPStatus.OK, f"comparar {branch} con {base}")
        comparison = parse(TypeAdapter(_Comparison), found.content)
        if comparison.total_commits != len(comparison.commits):
            return None
        return [commit.author.login if commit.author else None for commit in comparison.commits]

    def delete_branch(self, repo: str, branch: str) -> None:
        deleted = self._request("DELETE", f"/repos/{repo}/git/refs/heads/{quote(branch)}", repo)
        # 422: ya no estaba.
        if deleted.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
            expect(deleted, HTTPStatus.NO_CONTENT, f"borrar la rama {branch}")

    def _point(self, repo: str, branch: str, commit: str) -> None:
        created = self._request(
            "POST", f"/repos/{repo}/git/refs", repo, {"ref": f"refs/heads/{branch}", "sha": commit}
        )
        if created.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
            expect(created, HTTPStatus.CREATED, f"crear la rama {branch}")
            return
        # La rama ya existía, de un intento anterior: es de Fragua y se reemplaza.
        moved = self._request(
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{quote(branch)}",
            repo,
            {"sha": commit, "force": True},
        )
        expect(moved, HTTPStatus.OK, f"actualizar la rama {branch}")

    def _post(self, repo: str, what: str, body: dict[str, object], action: str) -> str:
        response = self._request("POST", f"/repos/{repo}/{what}", repo, body)
        expect(response, HTTPStatus.CREATED, f"{action} en {repo}")
        return parse(TypeAdapter(_Sha), response.content).sha

    def _request(
        self, method: str, path: str, repo: str, body: dict[str, object] | None = None
    ) -> httpx.Response:
        return send(self.client, method, path, api_headers(self.token(repo)), body)


@dataclass(frozen=True)
class RepoWriter:
    """Todo lo que una corrida escribe en un repo: labels y comentarios del issue, rama y PR."""

    issues: IssueClient
    pulls: PullClient

    def ensure_labels(self, repo: str) -> None:
        self.issues.ensure_labels(repo)

    def move(self, repo: str, number: int, current: Status, target: Status) -> None:
        self.issues.move(repo, number, current, target)

    def comment(self, repo: str, number: int, body: str) -> None:
        self.issues.comment(repo, number, body)

    def push(
        self,
        repo: str,
        branch: str,
        base_commit: str,
        base_tree: str,
        message: str,
        changes: Sequence[FileChange],
        merge: str | None = None,
    ) -> str:
        return self.pulls.push(repo, branch, base_commit, base_tree, message, changes, merge)

    def open_draft(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        return self.pulls.open_draft(repo, branch, base, title, body)

    def pull_state(self, repo: str, number: int) -> PullState:
        return self.pulls.state(repo, number)

    def issue_open(self, repo: str, number: int) -> bool:
        return self.issues.is_open(repo, number)

    def check_run(
        self, repo: str, sha: str, name: str, conclusion: str, title: str, summary: str
    ) -> None:
        self.pulls.check_run(repo, sha, name, conclusion, title, summary)

    def review(
        self, repo: str, number: int, sha: str, body: str, comments: Sequence[LineComment]
    ) -> None:
        self.pulls.review(repo, number, sha, body, comments)

    def agent_branches(self, repo: str) -> list[str]:
        return self.pulls.agent_branches(repo)

    def pulls_of(self, repo: str, branch: str) -> list[PullState]:
        return self.pulls.pulls_of(repo, branch)

    def authors(self, repo: str, base: str, branch: str) -> list[str | None] | None:
        return self.pulls.authors(repo, base, branch)

    def delete_branch(self, repo: str, branch: str) -> None:
        self.pulls.delete_branch(repo, branch)

    def pull_details(self, repo: str, number: int) -> PullDetails:
        return self.pulls.details(repo, number)

    def reviews(self, repo: str, number: int) -> list[PullReview]:
        return self.pulls.reviews(repo, number)

    def ready(self, repo: str, number: int) -> None:
        self.pulls.ready(repo, number)

    def merge(self, repo: str, number: int, sha: str, title: str) -> Merged:
        return self.pulls.merge(repo, number, sha, title)

    def queue(self, repo: str, number: int) -> Queue:
        return self.pulls.queue(repo, number)

    def enqueue(self, repo: str, number: int, sha: str) -> Merged:
        return self.pulls.enqueue(repo, number, sha)
