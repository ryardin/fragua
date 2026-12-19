"""Decide cómo instalar las dependencias de un repo sin ejecutar código suyo ni de terceros."""

import configparser
import json
import re
import shlex
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, cast

from fragua.config.models import Stack
from fragua.detect import RepoFiles
from fragua.errors import FraguaError

REGISTRIES: Final = {
    Stack.PYTHON: ("pypi.org:443", "files.pythonhosted.org:443"),
    Stack.NODE: ("registry.npmjs.org:443", "registry.yarnpkg.com:443"),
}
_TEST_GROUPS: Final = ("dev", "develop", "test", "tests", "testing")
_REQUIREMENTS: Final = re.compile(
    r"(requirements/)?(requirements|base|main|(requirements[-_.])?(dev|tests?|testing)"
    r"([-_.]requirements)?)\.txt"
)
# Con ruta completa: un repo puede traer su propia versión, que quedaría antes en el PATH.
_UV: Final = "/usr/local/bin/uv"
_VENV: Final = "/deps/venv"
_LOCAL: Final = (
    r"/^[[:space:]]*((-e|--editable)[[:space:]]*=?[[:space:]]*)?"
    r"\.{1,2}([\/[]|[[:space:]]|$)/d"
)


@dataclass(frozen=True)
class InstallPlan:
    manifests: tuple[str, ...]
    """Lo único del repo que entra al sandbox mientras hay red."""
    online: tuple[str, ...]
    """Descargan paquetes ya construidos, con los scripts de instalación deshabilitados."""
    offline: tuple[str, ...]
    """Corren sin red, ya con el código: acá sí puede ejecutarse código del repo."""


def _table(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, dict) else {}


def _strings(value: object) -> list[str]:
    items = cast(list[object], value) if isinstance(value, list) else []
    return [item for item in items if isinstance(item, str)]


def _requirements(items: Iterable[str]) -> list[str]:
    """Descarta lo que no sea el nombre de un paquete: opciones y rutas."""
    return [item.strip() for item in items if re.match(r"\s*[A-Za-z0-9]", item)]


def _pyproject(files: RepoFiles, path: str) -> Mapping[str, object]:
    try:
        return tomllib.loads(files.read(path))
    except tomllib.TOMLDecodeError as exc:
        raise FraguaError(f"{path} no se puede leer: {exc}") from exc


def _build_requirements(files: RepoFiles, paths: frozenset[str]) -> list[str]:
    """Un comando por proyecto que deja en la caché lo necesario para construirlo sin red."""
    commands: list[str] = []
    for path in sorted(p for p in paths if p.split("/")[-1] == "pyproject.toml"):
        try:
            build = _table(_pyproject(files, path).get("build-system"))
        except FraguaError:
            # Los de subcarpetas pueden ser casos de prueba, inválidos a propósito.
            if path == "pyproject.toml":
                raise
            continue
        requires = _requirements(_strings(build.get("requires")))
        if requires or path == "pyproject.toml":
            commands.append(_warm(requires))
    unique = list(dict.fromkeys(commands or [_warm([])]))
    return [*unique, "rm -rf /deps/warm"]


def _warm(requires: list[str]) -> str:
    packages = shlex.join(dict.fromkeys([*requires, "setuptools", "wheel", "editables"]))
    return (
        f"{_UV} pip install --quiet --python /usr/local/bin/python --target /deps/warm "
        f"--only-binary :all: {packages}"
    )


def _uv(pyproject: Mapping[str, object]) -> tuple[str, str]:
    extras = _table(_table(pyproject.get("project")).get("optional-dependencies"))
    groups = _table(pyproject.get("dependency-groups"))
    chosen = [f"--extra {name}" for name in _TEST_GROUPS if name in extras]
    chosen += [f"--group {name}" for name in _TEST_GROUPS if name in groups]
    sync = " ".join([f"{_UV} sync --quiet --frozen", *chosen])
    no_code = "--no-build --no-install-project --no-install-workspace --no-install-local"
    return f"{sync} {no_code}", sync


def _setup_cfg(files: RepoFiles) -> list[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(files.read("setup.cfg"))
    except configparser.Error as exc:
        raise FraguaError(f"setup.cfg no se puede leer: {exc}") from exc
    found = parser.get("options", "install_requires", fallback="").splitlines()
    for group in _TEST_GROUPS:
        found += parser.get("options.extras_require", group, fallback="").splitlines()
    return _requirements(found)


def _declared(files: RepoFiles, paths: frozenset[str], pyproject: Mapping[str, object]) -> str:
    """Argumentos de `uv pip install` para un repo sin lockfile."""
    arguments: list[str] = []
    project = _table(pyproject.get("project"))
    if project and "dependencies" not in _strings(project.get("dynamic")):
        extras = _table(project.get("optional-dependencies"))
        arguments += ["-r", "pyproject.toml"]
        for name in _TEST_GROUPS:
            if name in extras:
                arguments += ["--extra", name]
    for name in _TEST_GROUPS:
        if name in _table(pyproject.get("dependency-groups")):
            arguments += ["--group", name]
    if "setup.cfg" in paths:
        arguments += _setup_cfg(files)
    for path in sorted(paths):
        if _REQUIREMENTS.fullmatch(path):
            arguments += ["-r", path]
    return shlex.join(arguments)


def _python(files: RepoFiles, paths: frozenset[str], test_command: str) -> InstallPlan:
    pyproject = _pyproject(files, "pyproject.toml") if "pyproject.toml" in paths else _table(None)
    manifests = {
        path
        for path in paths
        if path in ("uv.lock", "poetry.lock", "poetry.toml", "setup.cfg")
        or path == "pyproject.toml"
        or ("uv.lock" in paths and path.endswith("/pyproject.toml"))
        or re.fullmatch(r"(requirements/)?[\w.-]+\.(txt|in)", path)
    }
    online = _build_requirements(files, frozenset(manifests))
    offline: list[str] = []
    if "uv.lock" in paths:
        download, sync = _uv(pyproject)
        online.append(download)
        offline.append(sync)
    else:
        online.append(f"{_UV} venv --quiet {_VENV}")
        if "poetry.lock" in paths:
            # Los plugins que pida el repo se ejecutarían durante la descarga.
            online.append("/usr/local/bin/poetry --no-plugins install --no-root --quiet")
        else:
            # Las referencias al propio repo se instalan después, sin red.
            if requirements := sorted(p for p in manifests if p.endswith(".txt")):
                online.append(f"sed -i -E {shlex.quote(_LOCAL)} -- {shlex.join(requirements)}")
            declared = _declared(files, paths, pyproject)
            runner = "pytest" if "pytest" in test_command else ""
            if declared or runner:
                online.append(
                    f"{_UV} pip install --quiet --python {_VENV} --only-binary :all: "
                    f"{declared} {runner}".strip()
                )
        poetry = _table(_table(pyproject.get("tool")).get("poetry"))
        is_package = "build-system" in pyproject or "setup.py" in paths
        if is_package and poetry.get("package-mode") is not False:
            offline.append(
                f"{_UV} pip install --quiet --python {_VENV} --offline --no-deps --editable ."
            )
    offline.append("rm -rf /deps/cache")
    return InstallPlan(tuple(sorted(manifests)), tuple(online), tuple(offline))


def _node(files: RepoFiles, paths: frozenset[str]) -> InstallPlan:
    names = {
        *("package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"),
        *("pnpm-workspace.yaml", "yarn.lock", ".npmrc", ".yarnrc.yml"),
    }
    manifests = {
        path
        for path in paths
        if path.split("/")[-1] in names and "node_modules" not in path.split("/")
    }
    if "pnpm-lock.yaml" in paths:
        install = (
            "pnpm install --frozen-lockfile --ignore-scripts --ignore-pnpmfile "
            "--store-dir /deps/pnpm"
        )
    elif "yarn.lock" in paths:
        manager = _table(json.loads(files.read("package.json"))).get("packageManager")
        modern = isinstance(manager, str) and not manager.startswith("yarn@1.")
        if not modern and ".yarnrc.yml" in paths:
            raise FraguaError(
                "falta `packageManager` en package.json: indica qué versión de Yarn usar"
            )
        install = (
            "YARN_ENABLE_SCRIPTS=false YARN_IGNORE_PATH=1 yarn install --immutable"
            if modern
            else "yarn install --frozen-lockfile --ignore-scripts --non-interactive"
        )
    elif "package-lock.json" in paths or "npm-shrinkwrap.json" in paths:
        install = "npm ci --ignore-scripts --no-audit --no-fund"
    else:
        install = "npm install --ignore-scripts --no-audit --no-fund --no-package-lock"
    cleanup = "rm -rf /deps/pnpm /tmp/.npm /tmp/.cache"
    return InstallPlan(tuple(sorted(manifests)), (install, cleanup), ())


def plan_install(stack: Stack, files: RepoFiles, test_command: str) -> InstallPlan:
    paths = files.paths()
    if stack is Stack.NODE:
        return _node(files, paths)
    return _python(files, paths, test_command)
