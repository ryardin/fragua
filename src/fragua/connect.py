"""Conecta un repo: baja una copia propia y lo registra en la configuración del usuario."""

import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ruamel.yaml import YAML

from fragua.config.loader import REPOS, DirectoryTree, load_tree
from fragua.config.models import RepoEntry, Stack
from fragua.detect import Detection, detect
from fragua.errors import FraguaError
from fragua.github import GitHubReader, RepoInfo
from fragua.gitio import GitError, commit, git, remove_tree
from fragua.home import Home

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


def require_config(home: Home) -> None:
    """Comprueba que haya una configuración válida y guardada antes de bajar o registrar nada."""
    if not (home.config / REPOS).is_file():
        raise FraguaError("todavía no hay configuración: ejecutá primero `fragua init`")
    if git(home.config, "status", "--porcelain", "--", REPOS).strip():
        raise FraguaError(
            f"{home.config / REPOS} tiene cambios sin commitear: guardalos o descartalos primero"
        )
    load_tree(DirectoryTree(home.config))


def register(home: Home, info: RepoInfo, stack: Stack, test_command: str) -> RepoEntry:
    """Agrega o actualiza el repo en `repos.yaml` y guarda la versión, sin tocar lo demás."""
    require_config(home)
    path = home.config / REPOS
    original = path.read_bytes()
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)  # pyright: ignore[reportUnknownMemberType]
    document = cast(dict[str, object], yaml.load(original.decode()))  # pyright: ignore[reportUnknownMemberType]
    repos = cast(list[dict[str, object]], document["repos"])
    values: dict[str, object] = {
        "name": info.full_name,
        "stack": stack.value,
        "base_branch": info.default_branch,
        "test_command": test_command,
    }
    for entry in repos:
        if str(entry["name"]).lower() == info.full_name.lower():
            entry.update(values)
            break
    else:
        if repos:
            repos.append(values)
        else:
            # La plantilla trae `repos: []`; una lista nueva se escribe en bloque.
            document["repos"] = [values]
    output = io.StringIO()
    yaml.dump(document, output)  # pyright: ignore[reportUnknownMemberType]
    path.write_text(output.getvalue(), encoding="utf-8", newline="\n")
    try:
        registered = load_tree(DirectoryTree(home.config)).repo(info.full_name)
        if git(home.config, "status", "--porcelain", "--", REPOS).strip():
            commit(home.config, f"Conectar {info.full_name}", REPOS)
    except BaseException:
        path.write_bytes(original)
        raise
    return registered
