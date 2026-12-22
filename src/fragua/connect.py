"""Conecta un repo: baja una copia propia y lo registra en la configuración del usuario."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from fragua.config.edit import edit_config
from fragua.config.loader import REPOS, DirectoryTree, load_tree
from fragua.config.models import RepoEntry
from fragua.errors import FraguaError
from fragua.github import GitHubReader, RepoInfo
from fragua.gitio import GitError, git, remove_tree
from fragua.home import Home
from fragua.stacks import Detection, detect

_CLONE_TIMEOUT = 1800
_MAX_FILE = 1_000_000


@dataclass(frozen=True)
class BareRepoFiles:
    """Archivos de un commit, leídos de la copia sin extraerlos al disco."""

    source: Path
    commit: str = "HEAD"

    def paths(self) -> frozenset[str]:
        listing = git(self.source, "ls-tree", "-r", "-z", "--name-only", self.commit)
        return frozenset(path for path in listing.split("\0") if path)

    def read(self, path: str) -> str:
        if int(git(self.source, "cat-file", "-s", f"{self.commit}:{path}")) > _MAX_FILE:
            return ""
        return git(self.source, "show", f"{self.commit}:{path}")


@dataclass(frozen=True)
class RepoSource:
    """De dónde se baja un repo y con qué credenciales."""

    url: Callable[[str], str]
    git_env: dict[str, str]


@dataclass(frozen=True)
class Candidate:
    info: RepoInfo
    path: Path
    detections: tuple[Detection, ...]


def fetch_source(target: Path, url: str, branch: str, env: dict[str, str]) -> None:
    """Copia sin archivos de trabajo: nada del repo se ejecuta ni se extrae en el host.

    Se arma aparte y se mueve al final, para no dejar una copia a medias si se corta.
    """
    folder = target.parent
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f"{target.name}.{uuid.uuid4().hex[:8]}"
    old = folder / f"{temporary.name}.old"
    try:
        git(
            folder,
            *("clone", "--quiet", "--bare", "--no-tags", "--single-branch"),
            *("--template=", "--branch", branch, "--", url, str(temporary)),
            timeout=_CLONE_TIMEOUT,
            env=env,
        )
        if target.exists():
            target.rename(old)
        temporary.rename(target)
    except GitError as exc:
        raise FraguaError(f"no se pudo bajar el repo: {exc}") from exc
    finally:
        for leftover in (temporary, old):
            if leftover.exists():
                remove_tree(leftover)


def update_source(source: Path, url: str, branch: str, env: dict[str, str]) -> str:
    """Trae lo último de la rama y devuelve su commit. No molesta a otra corrida en curso."""
    options = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-gc")
    ref = f"refs/heads/{branch}"
    try:
        git(source, "fetch", *options, "--", url, f"+{ref}:{ref}", timeout=_CLONE_TIMEOUT, env=env)
    except GitError as exc:
        raise FraguaError(f"no se pudo actualizar la copia del repo: {exc}") from exc
    return git(source, "rev-parse", ref).strip()


def prepare(name: str, home: Home, github: GitHubReader, source: RepoSource) -> Candidate:
    """Consulta GitHub, baja la copia y detecta cómo se prueba. No registra nada todavía."""
    info = github.repo(name)
    if info.archived:
        raise FraguaError(f"{info.full_name} está archivado: GitHub no acepta cambios")
    path = home.source_of(info.full_name)
    fetch_source(path, source.url(info.full_name), info.default_branch, source.git_env)
    return Candidate(info, path, detect(BareRepoFiles(path)))


def discard(home: Home, candidate: Candidate) -> None:
    """Borra la copia de un repo que al final no se conectó. Si ya estaba conectado, la deja."""
    registered = load_tree(DirectoryTree(home.config)).repos.repos
    if all(repo.name.lower() != candidate.info.full_name.lower() for repo in registered):
        remove_tree(candidate.path.parent)


def register(
    home: Home, info: RepoInfo, stack: str, test_command: str, allow: tuple[str, ...] = ()
) -> RepoEntry:
    """Agrega o actualiza el repo en `repos.yaml` y guarda la versión, sin tocar lo demás.

    Quiénes pueden marcar issues: `allow` se suma a los que ya había. En un repo de una persona
    que nunca tuvo la lista, si no se indica nadie, queda solo esa persona.
    """
    values: dict[str, object] = {
        "name": info.full_name,
        "stack": stack,
        "base_branch": info.default_branch,
        "test_command": test_command,
    }

    def change(document: dict[str, object]) -> None:
        repos = cast(list[dict[str, object]], document["repos"])
        for entry in repos:
            if str(entry["name"]).lower() == info.full_name.lower():
                entry.update(values)
                if allow:
                    entry["allowed_users"] = _merged(entry.get("allowed_users"), allow)
                elif "allowed_users" not in entry and info.personal_owner is not None:
                    entry["allowed_users"] = [info.personal_owner]
                return
        if allow:
            values["allowed_users"] = _merged(None, allow)
        elif info.personal_owner is not None:
            values["allowed_users"] = [info.personal_owner]
        if repos:
            repos.append(values)
        else:
            # La plantilla trae `repos: []`; una lista nueva se escribe en bloque.
            document["repos"] = [values]

    config = edit_config(home.config, REPOS, change, f"Conectar {info.full_name}")
    return config.repo(info.full_name)


def _merged(current: object, added: tuple[str, ...]) -> list[str]:
    users = [str(user) for user in cast(list[object], current or [])]
    known = {user.lower() for user in users}
    for user in added:
        if user.lower() not in known:
            users.append(user)
            known.add(user.lower())
    return users
