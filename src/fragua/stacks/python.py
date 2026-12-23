"""Perfil de Python: pytest o unittest; pip, uv o Poetry."""

import configparser
import re
import shlex
import tomllib
from collections.abc import Iterable, Mapping
from typing import Final, cast

from fragua.errors import FraguaError
from fragua.stacks.base import CoverageTool, Detection, InstallPlan, Profile, RepoFiles

NAME: Final = "python"
COMPILE_ONLY: Final = "python -m compileall -q ."
"""Para un repo sin tests: al menos comprueba que el código compile."""
_MANIFESTS: Final = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")
_RUNNERS: Final = (("uv.lock", "uv run "), ("poetry.lock", "poetry run "))
_TEST_GROUPS: Final = ("dev", "develop", "test", "tests", "testing")
_REQUIREMENTS: Final = re.compile(
    r"(requirements/)?(requirements|base|main|(requirements[-_.])?(dev|tests?|testing)"
    r"([-_.]requirements)?)\.txt"
)
_COVERAGE: Final = "/tmp/fragua-coverage"  # noqa: S108 - dentro del sandbox
_COVERAGE_RC: Final = f"{_COVERAGE}.rc"
# Cada proceso de Python lo registra en su archivo; el informe los junta (ver `images/python`).
_MEASURE: Final = CoverageTool(
    prepare=(
        f"rm -rf {_COVERAGE} && mkdir -p {_COVERAGE} && "
        f"printf '[run]\\nparallel = True\\ndata_file = {_COVERAGE}/data\\n' > {_COVERAGE_RC}"
    ),
    environment={"COVERAGE_PROCESS_START": _COVERAGE_RC, "PYTHONPATH": "/opt/fragua-coverage"},
    report=lambda paths: shlex.join(
        ["/usr/local/bin/python3", "/opt/fragua-coverage/coverage_report.py", *paths]
    ),
)
# Con ruta completa: un repo puede traer su propia versión, que quedaría antes en el PATH.
_UV: Final = "/usr/local/bin/uv"
_VENV: Final = "/deps/venv"
_LOCAL: Final = (
    r"/^[[:space:]]*((-e|--editable)[[:space:]]*=?[[:space:]]*)?"
    r"\.{1,2}([\/[]|[[:space:]]|$)/d"
)


def _detect(files: RepoFiles, paths: frozenset[str]) -> Detection:
    prefix = next((command for lock, command in _RUNNERS if lock in paths), "")
    evidence = next((path for path in ("pytest.ini", "conftest.py") if path in paths), None)
    if evidence is None and "tests/conftest.py" in paths:
        evidence = "tests/conftest.py"
    if evidence is None:
        candidates = [path for path in (*_MANIFESTS, "tox.ini") if path in paths]
        candidates += sorted(
            path for path in paths if re.fullmatch(r"(requirements/)?[\w.-]*\.(txt|in)", path)
        )
        evidence = next((p for p in candidates if re.search(r"\bpytest\b", files.read(p))), None)
    if evidence:
        return Detection(NAME, f"{prefix}python -m pytest", f"pytest en {evidence}")
    if any(re.fullmatch(r"(tests?/)?(.*/)?test_\w+\.py", path) for path in paths):
        return Detection(NAME, f"{prefix}python -m unittest", "archivos test_*.py")
    return Detection(
        NAME, COMPILE_ONLY, "no se encontraron tests: solo comprueba que el código compile"
    )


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


def _install(files: RepoFiles, paths: frozenset[str], test_command: str) -> InstallPlan:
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


_REQUIREMENT: Final = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(?:;.*)?"
)


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement(text: str) -> tuple[str, str] | None:
    """`requests>=2 ; python_version>"3"` → (`requests`, `>=2`). None si no es un paquete."""
    line = re.split(r"\s+#", text.strip())[0].strip()
    if not line or line.startswith("-"):
        return None
    found = _REQUIREMENT.fullmatch(line)
    if found is None:
        return None
    # Las opciones de una línea de requirements, como `--hash`, no son parte de la versión.
    version = re.split(r"\s+--", found.group(2))[0].strip()
    return _normalized(found.group(1)), version


def _poetry(value: object) -> str:
    if isinstance(value, str):
        return value
    table = _table(value)
    if isinstance(version := table.get("version"), str):
        return version
    if isinstance(url := table.get("git"), str):
        rev = table.get("rev")
        return f"@ git+{url}" + (f"@{rev}" if isinstance(rev, str) else "")
    if isinstance(path := table.get("path"), str):
        return f"@ file:{path}"
    return ""


def _dependencies(files: RepoFiles, paths: frozenset[str]) -> Mapping[str, str]:
    """Lo que piden los manifiestos de la raíz: requirements, pyproject.toml y setup.cfg."""
    found: dict[str, set[str]] = {}

    def add(name: str, version: str) -> None:
        found.setdefault(name, set()).add(version)

    for path in sorted(p for p in paths if _REQUIREMENTS.fullmatch(p)):
        for line in files.read(path).replace("\\\n", " ").splitlines():
            if item := _requirement(line):
                add(*item)
    if "pyproject.toml" in paths:
        pyproject = _pyproject(files, "pyproject.toml")
        project = _table(pyproject.get("project"))
        listed = _strings(project.get("dependencies"))
        for group in (project.get("optional-dependencies"), pyproject.get("dependency-groups")):
            for items in _table(group).values():
                listed += _strings(items)
        for text in listed:
            if item := _requirement(text):
                add(*item)
        poetry = _table(_table(pyproject.get("tool")).get("poetry"))
        tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
        tables += [_table(g).get("dependencies") for g in _table(poetry.get("group")).values()]
        for table in tables:
            for name, value in _table(table).items():
                if name.lower() != "python":
                    add(_normalized(name), _poetry(value))
    if "setup.cfg" in paths:
        for text in _setup_cfg(files):
            if item := _requirement(text):
                add(*item)
    return {name: " | ".join(sorted(versions)) for name, versions in found.items()}


def _pinned(version: str) -> bool:
    """`==2.31.0` sí; `>=2`, `~=2.31`, `==2.*` o nada, no."""
    for part in version.split(" | "):
        text = part.strip()
        if text.startswith("@"):
            # Una URL: fija si apunta a un commit, trae su hash o es una carpeta local.
            reference = text[1:].strip()
            if not (
                re.search(r"@[0-9a-f]{40}$", reference)
                or re.search(r"#sha256=[0-9a-f]{64}$", reference)
                or reference.startswith("file:")
            ):
                return False
        elif not re.fullmatch(r"(===?\s*)?\d+(\.\d+)*([a-z0-9.+-]*)", text):
            return False
    return True


PROFILE: Final = Profile(
    name=NAME,
    recognizes=lambda paths: any(manifest in paths for manifest in _MANIFESTS),
    detect=_detect,
    install=_install,
    registries=("pypi.org:443", "files.pythonhosted.org:443"),
    code=re.compile(r"\.py$"),
    tests=re.compile(r"(^|/)tests?/|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$"),
    data=re.compile(r"(^|/)(migrations|alembic|fixtures)/|\.sql$|(^|/)alembic\.ini$"),
    failures=(
        re.compile(r"^(?:FAILED|ERROR) (?!\()(.+?)(?: - .*)?$", re.MULTILINE),  # pytest
        re.compile(r"^(?:FAIL|ERROR): (.+)$", re.MULTILINE),  # unittest
        re.compile(r"^\*\*\* Error compiling '(.+?)'", re.MULTILINE),  # compileall
    ),
    # Lo que dice `python -m algo` si no está; un import que falla en los tests se ve distinto.
    missing_tool=re.compile(r"\S*python[\d.]*: No module named \S+"),
    proxy_environment={"UV_OFFLINE": "0"},
    # Sin `.git`, las herramientas que calculan la versión necesitan una.
    offline_environment={"SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0"},
    assertion=re.compile(
        r"^\s*(assert\b|self\.(assert\w*|fail)\s*\(|with\s+(pytest|self)\.(raises|warns|assert\w*)\b"
        r"|pytest\.(raises|warns|fail)\b|\w+\.assert_\w+\s*\()"
    ),
    dependencies=_dependencies,
    pinned=_pinned,
    lockfiles=("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock"),
    coverage=_MEASURE,
)
