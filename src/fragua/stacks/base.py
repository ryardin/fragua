"""Lo que un perfil de lenguaje le responde al resto de Fragua."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol


class RepoFiles(Protocol):
    def paths(self) -> frozenset[str]: ...
    def read(self, path: str) -> str: ...


@dataclass(frozen=True)
class Detection:
    stack: str
    test_command: str | None
    """`None` si se reconoce el stack pero no cómo se prueba."""
    reason: str


@dataclass(frozen=True)
class InstallPlan:
    manifests: tuple[str, ...]
    """Lo único del repo que entra al sandbox mientras hay red."""
    online: tuple[str, ...]
    """Descargan paquetes ya construidos, con los scripts de instalación deshabilitados."""
    offline: tuple[str, ...]
    """Corren sin red, ya con el código: acá sí puede ejecutarse código del repo."""


@dataclass(frozen=True)
class CoverageTool:
    """Cómo se mide qué líneas corren los tests, dentro del sandbox."""

    prepare: str
    """Se corre antes de los tests: deja lista la medición."""
    environment: Mapping[str, str]
    """Para correr los tests midiendo, sin cambiar el comando."""
    report: Callable[[tuple[str, ...]], str]
    """Recibe las rutas e imprime, en la última línea, el JSON que lee `fragua.coverage`."""


@dataclass(frozen=True)
class Profile:
    """Todo lo que depende del lenguaje de un repo. El resto de Fragua solo usa esto."""

    name: str
    """Identificador en la configuración; también la carpeta de su imagen en `images/`."""
    recognizes: Callable[[frozenset[str]], bool]
    """Si los archivos de la raíz indican este lenguaje."""
    detect: Callable[[RepoFiles, frozenset[str]], Detection]
    """Cómo se prueba el repo, deducido sin ejecutar nada."""
    install: Callable[[RepoFiles, frozenset[str], str], InstallPlan]
    """Cómo instalar sus dependencias; recibe también el comando de tests."""
    registries: tuple[str, ...]
    """`host:puerto` de los repositorios de paquetes: los únicos destinos con red."""
    code: re.Pattern[str]
    """Archivos de código del lenguaje."""
    tests: re.Pattern[str]
    """Archivos que son tests o los acompañan, como los de una carpeta de tests."""
    data: re.Pattern[str] | None = None
    """Archivos que cambian el esquema o los datos de una base, como las migraciones."""
    failures: tuple[re.Pattern[str], ...] = ()
    """Una falla por coincidencia, en la salida de sus herramientas de tests."""
    missing_tool: re.Pattern[str] | None = None
    """Última línea de un comando que no arrancó porque falta la herramienta."""
    proxy_variables: tuple[str, ...] = ()
    """Variables que reciben la dirección del proxy, además de `HTTP_PROXY` y `HTTPS_PROXY`."""
    proxy_environment: Mapping[str, str] = field(default_factory=dict[str, str])
    """Otras variables para que sus instaladores usen el proxy."""
    offline_environment: Mapping[str, str] = field(default_factory=dict[str, str])
    """Variables para los pasos de instalación sin red."""
    assertion: re.Pattern[str] | None = None
    """Una línea de test que comprueba algo, como `assert x == 1`."""
    dependencies: Callable[[RepoFiles, frozenset[str]], Mapping[str, str]] | None = None
    """Las dependencias que declaran los manifiestos: nombre y versión pedida."""
    pinned: Callable[[str], bool] = lambda version: True
    """Si la versión pedida es una sola, exacta."""
    lockfiles: tuple[str, ...] = ()
    """Archivos que fijan cada dependencia con su versión exacta y su hash."""
    coverage: CoverageTool | None = None
    """None si todavía no se mide la cobertura en este lenguaje."""
    ecosystem: str | None = None
    """Cómo nombra OSV a su registro de paquetes, como `PyPI`. None si no tiene."""
