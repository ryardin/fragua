"""Lectura de repos git locales, sin tocar el árbol de trabajo."""

import os
import subprocess
from pathlib import Path

from fragua.errors import FraguaError


class GitError(FraguaError):
    pass


def git(repo: Path, *args: str, timeout: float = 60) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]} en {repo}: {exc}") from exc
    if result.returncode != 0:
        raise GitError(f"git {args[0]} en {repo}: {result.stderr.strip()}")
    return result.stdout
