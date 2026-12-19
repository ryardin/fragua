"""Carga de `sf-config` fijada a un commit."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sf.config.models import (
    GlobalPoliciesFile,
    ModesFile,
    RepoEntry,
    ReposFile,
    RoutingRulesFile,
)
from sf.config.yamlio import ConfigError, ConfigIssue, parse_yaml
from sf.errors import SfError
from sf.gitio import GitError, git
from sf.schema import SchemaVersionError

REPOS = "repos.yaml"
POLICIES = "global_policies.yaml"
ROUTING = "routing_rules.yaml"
MODES = "modes.yaml"


class ConfigRefError(SfError):
    pass


class UnregisteredRepo(SfError):
    pass


class InvalidConfig(SfError):
    """Junta los errores de todos los archivos, para corregirlos de una vez."""

    def __init__(self, errors: list[SfError]) -> None:
        super().__init__("\n".join(str(error) for error in errors))
        self.errors = tuple(errors)


class ConfigTree(Protocol):
    def read(self, name: str) -> str: ...


@dataclass(frozen=True)
class DirectoryTree:
    """Árbol de trabajo: solo para validar, nunca para arrancar una instancia."""

    root: Path

    def read(self, name: str) -> str:
        try:
            return (self.root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError([ConfigIssue(name, "", 1, f"no se puede leer: {exc}")]) from exc


@dataclass(frozen=True)
class GitTree:
    repo: Path
    sha: str

    def read(self, name: str) -> str:
        try:
            return git(self.repo, "show", f"{self.sha}:{name}")
        except GitError as exc:
            raise ConfigError([ConfigIssue(name, "", 1, f"no se puede leer: {exc}")]) from exc


@dataclass(frozen=True)
class SfConfig:
    repos: ReposFile
    policies: GlobalPoliciesFile
    routing: RoutingRulesFile
    modes: ModesFile

    def repo(self, name: str) -> RepoEntry:
        for entry in self.repos.repos:
            if entry.name.lower() == name.lower():
                return entry
        raise UnregisteredRepo(f"el repo `{name}` no está registrado en {REPOS}")


@dataclass(frozen=True)
class PinnedConfig:
    ref: str
    sha: str
    config: SfConfig


def load_tree(tree: ConfigTree) -> SfConfig:
    errors: list[SfError] = []

    def load[M: (ReposFile, GlobalPoliciesFile, RoutingRulesFile, ModesFile)](
        name: str, model: type[M]
    ) -> M | None:
        try:
            return parse_yaml(tree.read(name), model, kind=name.removesuffix(".yaml"), file=name)
        except (ConfigError, SchemaVersionError) as exc:
            errors.append(exc)
            return None

    repos = load(REPOS, ReposFile)
    policies = load(POLICIES, GlobalPoliciesFile)
    routing = load(ROUTING, RoutingRulesFile)
    modes = load(MODES, ModesFile)
    if repos is None or policies is None or routing is None or modes is None:
        raise InvalidConfig(errors)
    return SfConfig(repos, policies, routing, modes)


def resolve_tag(repo: Path, tag: str) -> str:
    """SHA del commit de un tag. Una rama o un SHA suelto no sirven para arrancar."""
    try:
        return git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").strip()
    except GitError as exc:
        raise ConfigRefError(f"`{tag}` no es un tag de {repo}") from exc


def resolve_candidate(repo: Path, ref: str) -> str:
    """Tag o SHA completo. Solo para evals: el gate corre antes de que exista el tag."""
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        try:
            return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        except GitError as exc:
            raise ConfigRefError(f"el commit {ref} no existe en {repo}") from exc
    return resolve_tag(repo, ref)


def load_pinned(repo: Path, tag: str) -> PinnedConfig:
    sha = resolve_tag(repo, tag)
    return PinnedConfig(tag, sha, load_tree(GitTree(repo, sha)))


def load_candidate(repo: Path, ref: str) -> PinnedConfig:
    sha = resolve_candidate(repo, ref)
    return PinnedConfig(ref, sha, load_tree(GitTree(repo, sha)))
