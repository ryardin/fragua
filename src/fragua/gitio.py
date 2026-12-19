"""Lectura de repos git locales, sin tocar el árbol de trabajo."""

import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from fragua.errors import FraguaError


class GitError(FraguaError):
    pass


def git(repo: Path, *args: str, timeout: float = 60, env: Mapping[str, str] | None = None) -> str:
    output = git_bytes(repo, *args, timeout=timeout, env=env)
    return output.decode("utf-8", "replace").replace("\r\n", "\n")


def git_bytes(
    repo: Path,
    *args: str,
    timeout: float = 60,
    env: Mapping[str, str] | None = None,
    stdin: bytes = b"",
    accept: tuple[int, ...] = (0,),
) -> bytes:
    """Salida exacta, sin decodificar. `accept` son los códigos que no significan error."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]} en {repo}: {exc}") from exc
    if result.returncode not in accept:
        raise GitError(
            f"git {args[0]} en {repo}: {result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout


def commit(repo: Path, message: str, *paths: str) -> str:
    """Commitea solo `paths` (o todo) con la identidad del usuario, si la tiene configurada."""
    try:
        git(repo, "config", "user.email")
        identity: tuple[str, ...] = ()
    except GitError:
        identity = ("-c", "user.name=fragua", "-c", "user.email=fragua@example.invalid")
    git(repo, "add", "--all", "--", *(paths or (".",)))
    options = ("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", message)
    git(repo, *identity, *options, "--", *paths)
    return git(repo, "rev-parse", "HEAD").strip()


def remove_tree(path: Path) -> None:
    def make_writable_and_retry(function: object, name: str, _: BaseException) -> None:
        # En Windows los objetos de git son de solo lectura.
        os.chmod(name, 0o700)
        if callable(function):
            function(name)

    shutil.rmtree(path, onexc=make_writable_and_retry)
