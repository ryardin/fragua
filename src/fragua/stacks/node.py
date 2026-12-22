"""Perfil de Node: el script `test` de package.json; npm, pnpm o Yarn."""

import json
import re
from collections.abc import Mapping
from typing import Final, cast

from fragua.errors import FraguaError
from fragua.stacks.base import Detection, InstallPlan, Profile, RepoFiles

NAME: Final = "node"
_RUNNERS: Final = (
    ("pnpm-lock.yaml", "pnpm test"),
    ("yarn.lock", "yarn test"),
    ("package-lock.json", "npm test"),
)


def _table(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, dict) else {}


def _detect(files: RepoFiles, paths: frozenset[str]) -> Detection:
    try:
        manifest: object = json.loads(files.read("package.json"))
    except ValueError:
        return Detection(NAME, None, "package.json no se puede leer")
    scripts: object = (
        cast(Mapping[str, object], manifest).get("scripts") if isinstance(manifest, dict) else None
    )
    test: object = (
        cast(Mapping[str, object], scripts).get("test") if isinstance(scripts, dict) else None
    )
    # `npm init` deja un script `test` que siempre falla.
    if not isinstance(test, str) or not test.strip() or "no test specified" in test:
        return Detection(NAME, None, "package.json no define un script `test`")
    for lockfile, command in _RUNNERS:
        if lockfile in paths:
            return Detection(NAME, command, f"script `test` de package.json y {lockfile}")
    return Detection(NAME, "npm test", "script `test` de package.json")


def _install(files: RepoFiles, paths: frozenset[str], test_command: str) -> InstallPlan:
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


PROFILE: Final = Profile(
    name=NAME,
    recognizes=lambda paths: "package.json" in paths,
    detect=_detect,
    install=_install,
    registries=("registry.npmjs.org:443", "registry.yarnpkg.com:443"),
    code=re.compile(r"\.[cm]?[jt]sx?$"),
    tests=re.compile(r"(^|/)(tests?|__tests__|specs?)/|\.(test|spec)\.[cm]?[jt]sx?$"),
    data=re.compile(r"(^|/)(migrations|seeds?|prisma)/|\.sql$|(^|/)schema\.prisma$"),
    failures=(
        re.compile(r"^\s*✖ (.+?) \([\d.]+ms\)$", re.MULTILINE),  # node --test
        re.compile(r"^\s*not ok \d+ -? ?(.+)$", re.MULTILINE),  # TAP
        re.compile(r"^\s+● (.+)$", re.MULTILINE),  # jest
        re.compile(r"^\s*FAIL\s+(.+)$", re.MULTILINE),  # vitest
        re.compile(r"^\s+\d+\) (.+)$", re.MULTILINE),  # mocha
    ),
    proxy_variables=("YARN_HTTP_PROXY", "YARN_HTTPS_PROXY"),
    proxy_environment={"NODE_USE_ENV_PROXY": "1"},
)
