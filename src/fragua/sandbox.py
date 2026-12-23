"""Contenedor descartable donde corre el código de los repos, aislado de la máquina."""

import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import uuid
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import IO, Final

from fragua import stacks
from fragua.errors import FraguaError
from fragua.gitio import git

LABEL: Final = "fragua.sandbox"
OWNER_LABEL: Final = "fragua.owner"
"""Qué corrida de `fragua run` creó el contenedor o la red: sin ella, se borran al arrancar."""
_OWNER: ContextVar[str] = ContextVar("fragua_sandbox_owner", default="")
INSTALL_URL: Final = "https://docs.docker.com/get-started/get-docker/"
_USER: Final = "1000:1000"
_EXPORT_LIST: Final = "/tmp/fragua-export.list"  # noqa: S108 - dentro del sandbox
_CONTROL_TIMEOUT: Final = 60
_BUILD_TIMEOUT: Final = 1800
HARDENING: Final = (
    *("--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
    *("--hostname", "sandbox"),
)
# Docker copia al contenedor el proxy configurado en la máquina, que puede incluir una clave.
_PROXY_VARIABLES: Final = tuple(
    name
    for base in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "NO_PROXY", "ALL_PROXY")
    for name in (base, base.lower())
)
# El repo no decide qué se copia ni hace correr filtros (como LFS) en la máquina.
_RAW_ATTRIBUTES: Final = (
    "* -text -filter -ident -working-tree-encoding -export-ignore -export-subst\n"
)


class SandboxError(FraguaError):
    pass


@dataclass(frozen=True)
class Limits:
    cpus: float = 2
    memory_mb: int = 4096
    disk_mb: int = 2048
    """El disco del sandbox está en memoria: cuenta dentro de `memory_mb`."""
    processes: int = 512
    lifetime_seconds: int = 3600
    """El contenedor se destruye solo al cumplirse, aunque Fragua ya no esté."""
    output_bytes: int = 1_000_000


# Los códigos de la terminal para "no se puede ejecutar" y "no existe".
_NOT_STARTED: Final = frozenset({126, 127})


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    """`None` si se cortó por tiempo."""
    output: str
    """Salida estándar y de error; si es muy larga, solo el final."""
    truncated: bool

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None

    @property
    def launch_error(self) -> str | None:
        """Por qué el comando ni siquiera arrancó, o `None` si llegó a correr."""
        last = self.output.strip().rpartition("\n")[2].strip()
        missing = self.exit_code == 1 and stacks.missing_tool(last)
        return last if missing or self.exit_code in _NOT_STARTED else None


def cannot_launch(command: str, reason: str, repo: str) -> str:
    return (
        f"el comando de tests `{command}` no puede arrancar en el sandbox: {reason}\n"
        f"Si está mal, corregilo con `fragua connect {repo}`"
    )


def docker(*args: str, timeout: float = _CONTROL_TIMEOUT) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SandboxError(f"falta instalar Docker: {INSTALL_URL}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"Docker no responde: {exc}") from exc


def explain(error: str, platform: str, wsl_installed: bool) -> str:
    """Traduce una falla de Docker a lo que el usuario tiene que hacer."""
    if "permission denied" in error.lower():
        return (
            "tu usuario no tiene permiso para usar Docker: "
            "https://docs.docker.com/engine/install/linux-postinstall/"
        )
    if platform == "win32" and not wsl_installed:
        return (
            "a Docker le falta WSL: ejecutá `wsl --install --no-distribution` como administrador, "
            "reiniciá Windows y abrí Docker Desktop"
        )
    if platform == "linux":
        return (
            f"el motor de Docker no responde: inicialo con `sudo systemctl start docker` ({error})"
        )
    return f"Docker no responde: abrí Docker Desktop y esperá a que inicie ({error})"


def _wsl_installed() -> bool:
    try:
        status = subprocess.run(["wsl", "--status"], capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return status.returncode == 0


def check_docker() -> int:
    """Comprueba que Docker pueda correr el sandbox. Devuelve cuántos procesadores tiene."""
    info = docker("info", "--format", "{{.OSType}} {{.NCPU}}")
    found = re.fullmatch(r"(\w+) (\d+)", info.stdout.strip())
    if info.returncode != 0 or found is None or found[2] == "0":
        wsl = sys.platform != "win32" or _wsl_installed()
        raise SandboxError(explain(info.stderr.strip(), sys.platform, wsl))
    if found[1] != "linux":
        raise SandboxError(
            "Docker está en modo contenedores de Windows: "
            "elegí «Switch to Linux containers» en el menú de Docker Desktop"
        )
    return int(found[2])


def ensure_image(stack: str, on_build: Callable[[], None] = lambda: None) -> str:
    """Imagen con las herramientas del stack. La primera vez se construye en la máquina."""
    folder = resources.files("fragua").joinpath("images", stacks.profile(stack).name)
    digest = hashlib.sha256()
    for item in sorted(folder.iterdir(), key=lambda item: item.name):
        digest.update(item.name.encode() + b"\0" + item.read_bytes().replace(b"\r\n", b"\n"))
    image = f"fragua-{stack}:{digest.hexdigest()[:12]}"
    if docker("image", "inspect", image).returncode != 0:
        on_build()
        with resources.as_file(folder) as context:
            built = docker("build", "--quiet", "--tag", image, str(context), timeout=_BUILD_TIMEOUT)
        if built.returncode != 0:
            raise SandboxError(f"no se pudo armar la imagen {image}: {built.stderr.strip()}")
    return image


@contextmanager
def owned_by(owner: str) -> Generator[None]:
    """Los contenedores y redes que se creen en el bloque llevan la marca de esa corrida."""
    token = _OWNER.set(owner)
    try:
        yield
    finally:
        _OWNER.reset(token)


def labels() -> tuple[str, ...]:
    """Opciones `--label` para todo lo que crea Fragua en Docker."""
    owner = _OWNER.get()
    return ("--label", LABEL, *(("--label", f"{OWNER_LABEL}={owner}") if owner else ()))


def sweep(alive: Collection[str]) -> int:
    """Borra contenedores y redes de corridas que ya no trabajan. Devuelve cuántos borró.

    Solo toca lo que lleva la marca de una corrida de `fragua run`: lo de `try` o de otra
    corrida en curso queda.
    """
    removed = 0
    for kind in ("container", "network"):
        listing = docker(
            kind,
            "ls",
            *(("--all",) if kind == "container" else ()),
            "--filter",
            f"label={OWNER_LABEL}",
            "--format",
            f'{{{{.ID}}}} {{{{.Label "{OWNER_LABEL}"}}}}',
        )
        if listing.returncode != 0:
            raise SandboxError(f"no se pudo revisar Docker: {listing.stderr.strip()}")
        for line in listing.stdout.splitlines():
            name, _, owner = line.strip().partition(" ")
            if not name or owner in alive:
                continue
            if kind == "container":
                remove_container(name)
            else:
                docker("network", "rm", name)
            removed += 1
    return removed


def remove_container(name: str) -> None:
    result = docker("rm", "--force", "--volumes", name)
    gone = ("No such container", "already in progress")
    if result.returncode != 0 and not any(text in result.stderr for text in gone):
        raise SandboxError(f"no se pudo borrar el contenedor {name}: {result.stderr.strip()}")


@dataclass
class _Tail:
    """Guarda el final de la salida, para que un comando no agote la memoria de la máquina."""

    limit: int
    data: bytearray = field(default_factory=lambda: bytearray())
    truncated: bool = False

    def drain(self, stream: IO[bytes]) -> None:
        while chunk := os.read(stream.fileno(), 65536):
            self.data += chunk
            if len(self.data) > 2 * self.limit:
                self._trim()
        self._trim()

    def _trim(self) -> None:
        if len(self.data) > self.limit:
            del self.data[: -self.limit]
            self.truncated = True


@dataclass(frozen=True)
class Sandbox:
    name: str
    limits: Limits

    def run(
        self, command: str, timeout: float, environment: Mapping[str, str] | None = None
    ) -> CommandResult:
        """Corre un comando de shell en la copia del repo. Al volver no queda ningún proceso."""
        return self._exec(command, timeout, None, environment or {})

    def load(self, source: Path, commit: str = "HEAD", paths: tuple[str, ...] = ()) -> None:
        """Copia un commit o árbol (o solo `paths`) tal como está guardado en git."""
        info = source / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text(_RAW_ATTRIBUTES, encoding="utf-8", newline="\n")
        sha = git(source, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{tree}}")
        with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
            archive = Path(folder) / "repo.tar"
            options = ("--literal-pathspecs", "archive", "--format=tar", "-o", str(archive))
            git(source, *options, sha.strip(), "--", *paths, timeout=600)
            with archive.open("rb") as stream:
                result = self._exec("tar -xf - --no-same-owner", 600, stream, {})
        if result.exit_code != 0:
            raise SandboxError(f"no se pudo copiar el repo al sandbox: {result.output.strip()}")

    def export(
        self, paths: Sequence[str], max_bytes: int, timeout: float = 300
    ) -> dict[str, tuple[bytes, bool]]:
        """Lee archivos comunes de la copia: `ruta: (contenido, ejecutable)`.

        No se escribe nada en la máquina: el contenido queda en memoria, con un tope.
        """
        if not paths:
            return {}
        with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
            listing = Path(folder) / "list"
            listing.write_bytes(b"".join(path.encode() + b"\0" for path in paths))
            with listing.open("rb") as stream:
                saved = self._exec(f"cat > {_EXPORT_LIST}", 60, stream, {})
        if saved.exit_code != 0:
            raise SandboxError(f"no se pudo preparar la lectura: {saved.output.strip()}")
        command = ("tar", "--null", "--no-recursion", "-T", _EXPORT_LIST, "-cf", "-")
        process = subprocess.Popen(
            ["docker", "exec", "--user", _USER, self.name, *command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert process.stdout is not None  # noqa: S101 - siempre existe con PIPE
        data = bytearray()
        try:
            while chunk := process.stdout.read(65536):
                data += chunk
                if len(data) > max_bytes:
                    raise SandboxError("los archivos ocupan demasiado")
            exit_code = process.wait(timeout)
        finally:
            process.kill()
            process.wait()
            self._kill_processes()
        if exit_code != 0:
            raise SandboxError("no se pudieron leer los archivos de la copia")
        wanted = set(paths)
        found: dict[str, tuple[bytes, bool]] = {}
        with tarfile.open(fileobj=io.BytesIO(bytes(data)), mode="r:") as archive:
            for member in archive:
                content = archive.extractfile(member) if member.isreg() else None
                if content is None or member.name not in wanted:
                    continue
                found[member.name] = (content.read(), bool(member.mode & 0o111))
        return found

    def close(self) -> None:
        """Destruye el contenedor con todo lo que tenga adentro. Se puede repetir."""
        remove_container(self.name)

    def disconnect(self, network: str) -> None:
        """Quita la única red del contenedor y comprueba que no quede ninguna."""
        docker("network", "disconnect", "--force", network, self.name)
        left = self.run("ls /sys/class/net", 30)
        if left.exit_code != 0 or left.output.split() != ["lo"]:
            raise SandboxError(f"el sandbox no quedó aislado de la red: {left.output.strip()}")

    def _exec(
        self,
        command: str,
        timeout: float,
        stdin: IO[bytes] | None,
        environment: Mapping[str, str],
    ) -> CommandResult:
        interactive = ("--interactive",) if stdin else ()
        variables = [part for item in environment.items() for part in ("--env", "=".join(item))]
        options = [*interactive, *variables, "--user", _USER]
        process = subprocess.Popen(
            ["docker", "exec", *options, self.name, "bash", "-c", command],
            stdin=stdin or subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert process.stdout is not None  # noqa: S101 - siempre existe con PIPE
        tail = _Tail(self.limits.output_bytes)
        reader = threading.Thread(target=tail.drain, args=(process.stdout,), daemon=True)
        reader.start()
        exit_code: int | None = None
        try:
            exit_code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            pass
        finally:
            process.kill()
            process.wait()
        self._kill_processes()
        reader.join(10)
        return CommandResult(exit_code, tail.data.decode("utf-8", "replace"), tail.truncated)

    def _kill_processes(self) -> None:
        """Cortar `docker exec` no detiene lo que corre adentro: hay que matarlo ahí.

        El proceso principal es de root, así que esta señal no lo alcanza.
        """
        kill = "kill -9 -1 2>/dev/null; exit 0"
        result = docker("exec", "--user", _USER, self.name, "sh", "-c", kill)
        if result.returncode != 0:
            raise SandboxError(f"el sandbox dejó de funcionar: {result.stderr.strip()}")


@contextmanager
def open_sandbox(
    image: str, limits: Limits | None = None, network: str = "none", folder: str = "repo"
) -> Generator[Sandbox]:
    """Contenedor nuevo, sin credenciales ni carpetas de la máquina. Se destruye al salir."""
    if not re.fullmatch(r"[\w-][\w.-]*", folder):
        raise SandboxError(f"nombre de carpeta inválido: {folder}")
    limits = limits or Limits()
    # Hay tests que dependen de que la carpeta se llame como el repo.
    work = f"/work/{folder}"
    cpus = min(limits.cpus, check_docker())
    sandbox = Sandbox(f"fragua-{uuid.uuid4().hex[:12]}", limits)
    tmpfs = "rw,exec,nosuid,nodev,uid=1000,gid=1000"
    try:
        started = docker(
            *("run", "--detach", "--rm", "--init", "--pull", "never"),
            *("--name", sandbox.name, *labels(), *HARDENING),
            *("--network", network, "--log-driver", "none"),
            *("--cpus", str(cpus), "--pids-limit", str(limits.processes)),
            *("--memory", f"{limits.memory_mb}m", "--memory-swap", f"{limits.memory_mb}m"),
            *("--tmpfs", f"{work}:{tmpfs},size={limits.disk_mb}m"),
            *("--tmpfs", f"/deps:{tmpfs},size={limits.disk_mb}m"),
            *("--tmpfs", f"/tmp:{tmpfs},size={limits.disk_mb // 4}m"),  # noqa: S108
            *(part for name in _PROXY_VARIABLES for part in ("--env", f"{name}=")),
            *("--env", "HOME=/tmp", "--workdir", work, "--user", "0:0"),
            *("--entrypoint", "sleep", image, str(limits.lifetime_seconds)),
        )
        if started.returncode != 0:
            raise SandboxError(f"no se pudo iniciar el sandbox: {started.stderr.strip()}")
        yield sandbox
    finally:
        sandbox.close()
