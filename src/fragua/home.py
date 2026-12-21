"""Carpeta de datos del usuario: separada del programa y de sus carpetas de trabajo."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Home:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def secrets(self) -> Path:
        """Claves que no van en la configuración versionada. Solo las lee el usuario."""
        return self.root / "secrets"

    @property
    def eval_reports(self) -> Path:
        return self.root / "eval-reports"

    @property
    def proposals(self) -> Path:
        return self.root / "proposals"

    @property
    def measurements(self) -> Path:
        return self.root / "measurements"

    @property
    def example_dataset(self) -> Path:
        return self.root / "example-dataset"

    @property
    def github_example_dataset(self) -> Path:
        return self.root / "example-dataset-github"

    def source_of(self, repo: str) -> Path:
        """Copia del repo conectado. GitHub no distingue mayúsculas en `owner/repo`."""
        return self.root / "repos" / repo.lower().replace("/", "__") / "source.git"


def default_home() -> Home:
    """`FRAGUA_HOME`, o `~/.fragua`."""
    configured = os.environ.get("FRAGUA_HOME")
    return Home(Path(configured).expanduser().absolute() if configured else Path.home() / ".fragua")
