"""Prepara un sandbox con el código y las dependencias de un repo, listo para usar sin red."""

import json
import re
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Final, Protocol, cast

from fragua.config.models import Stack
from fragua.connect import BareRepoFiles
from fragua.dependencies import REGISTRIES, plan_install
from fragua.egress_proxy import PORT, READY
from fragua.sandbox import (
    HARDENING,
    LABEL,
    Limits,
    Sandbox,
    SandboxError,
    docker,
    ensure_image,
    open_sandbox,
    remove_container,
)

_INSTALL_TIMEOUT: Final = 900
_PROXY_START_TIMEOUT: Final = 20


class InstallError(SandboxError):
    pass


class BlockedReporter(Protocol):
    def __call__(self, destination: str, /) -> None: ...


@dataclass(frozen=True)
class Egress:
    """Red interna cuya única salida es un proxy hacia los destinos permitidos."""

    network: str
    proxy: str
    address: str

    def environment(self) -> dict[str, str]:
        url = f"http://{self.address}:{PORT}"
        names = ("HTTP_PROXY", "HTTPS_PROXY", "YARN_HTTP_PROXY", "YARN_HTTPS_PROXY")
        return {name: url for base in names for name in (base, base.lower())} | {
            "NODE_USE_ENV_PROXY": "1",
            "UV_OFFLINE": "0",
        }

    def blocked(self) -> tuple[str, ...]:
        found: list[str] = []
        for line in docker("logs", self.proxy).stdout.splitlines():
            if line.startswith("{"):
                found.append(str(cast(dict[str, object], json.loads(line))["blocked"]))
        return tuple(found)


def _checked(*args: str) -> str:
    result = docker(*args)
    if result.returncode != 0:
        raise SandboxError(f"no se pudo preparar la red del sandbox: {result.stderr.strip()}")
    return result.stdout.strip()


@contextmanager
def open_egress(allowed: tuple[str, ...], lifetime: int) -> Generator[Egress]:
    # Restos de cierres abruptos. Las redes en uso, o de corridas que recién empiezan, no se tocan.
    docker("network", "prune", "--force", "--filter", f"label={LABEL}", "--filter", "until=2h")
    image = ensure_image(Stack.PYTHON)
    name = f"fragua-{uuid.uuid4().hex[:12]}"
    proxy = f"{name}-proxy"
    script = resources.files("fragua").joinpath("egress_proxy.py").read_text(encoding="utf-8")
    try:
        _checked(
            *("network", "create", "--internal", "--label", LABEL),
            # Sin esto, en Linux la red interna llega a los servicios de la propia máquina.
            *("--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated", name),
        )
        _checked(
            *("run", "--detach", "--rm", "--init", "--pull", "never", *HARDENING),
            *("--name", proxy, "--label", LABEL, "--user", "1000:1000"),
            *("--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64"),
            *("--log-driver", "json-file", "--log-opt", "max-size=1m"),
            *("--entrypoint", "/usr/local/bin/python", image, "-c", script),
            *(str(lifetime), *allowed),
        )
        _checked("network", "connect", name, proxy)
        template = f'{{{{(index .NetworkSettings.Networks "{name}").IPAddress}}}}'
        address = _checked("inspect", "--format", template, proxy)
        deadline = time.monotonic() + _PROXY_START_TIMEOUT
        while READY not in _checked("logs", proxy):
            if time.monotonic() > deadline:
                raise SandboxError("el proxy del sandbox no arrancó")
            time.sleep(0.1)
        yield Egress(name, proxy, address)
    finally:
        remove_container(proxy)
        docker("network", "rm", name)


def _run_all(
    sandbox: Sandbox, commands: tuple[str, ...], environment: dict[str, str], egress: Egress | None
) -> None:
    for command in commands:
        result = sandbox.run(command, _INSTALL_TIMEOUT, environment)
        if result.exit_code == 0:
            continue
        cause = "tardó demasiado" if result.timed_out else "falló"
        detail = re.sub(r"\x1b\[[0-9;]*m", "", result.output).strip()[-3000:]
        message = f"no se pudieron instalar las dependencias: {cause} `{command}`\n{detail}"
        if egress and (blocked := egress.blocked()):
            message += f"\nDestinos bloqueados: {', '.join(blocked)}"
        raise InstallError(message)


@contextmanager
def open_workspace(
    stack: Stack,
    source: Path,
    commit: str,
    test_command: str,
    on_blocked: BlockedReporter,
    limits: Limits | None = None,
    folder: str = "repo",
) -> Generator[Sandbox]:
    """El código del repo entra recién cuando el sandbox ya no tiene red."""
    limits = limits or Limits()
    plan = plan_install(stack, BareRepoFiles(source, commit), test_command)
    with (
        open_egress(REGISTRIES[stack], limits.lifetime_seconds) as egress,
        open_sandbox(ensure_image(stack), limits, network=egress.network, folder=folder) as sandbox,
    ):
        try:
            if plan.manifests:
                sandbox.load(source, commit, plan.manifests)
            _run_all(sandbox, plan.online, egress.environment(), egress)
        finally:
            for destination in egress.blocked():
                on_blocked(destination)
        sandbox.disconnect(egress.network)
        sandbox.load(source, commit)
        # Sin `.git`, las herramientas que calculan la versión necesitan una.
        _run_all(sandbox, plan.offline, {"SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0"}, None)
        yield sandbox
