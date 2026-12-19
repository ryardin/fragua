import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fragua import sandbox as sandbox_module
from fragua.cli import main as cli
from fragua.config.models import Stack
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.sandbox import (
    IMAGES,
    LABEL,
    Limits,
    Sandbox,
    SandboxError,
    check_docker,
    explain,
    has_image,
    open_sandbox,
    pull_image,
)
from tests.conftest import commit_all, init_repo

IMAGE = IMAGES[Stack.PYTHON]


def exists(name: str) -> bool:
    command = ["docker", "ps", "--all", "--quiet", "--filter", f"name={name}"]
    return bool(subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip())


@pytest.fixture(scope="module")
def docker() -> None:
    try:
        check_docker()
    except SandboxError as exc:
        # En CI Docker tiene que estar: saltear estos tests ocultaría un sandbox sin probar.
        if os.environ.get("CI"):
            raise
        pytest.skip(str(exc))
    if not has_image(IMAGE):
        pull_image(IMAGE)


@pytest.fixture(scope="module")
def box(docker: None) -> Iterator[Sandbox]:
    with open_sandbox(IMAGE) as sandbox:
        yield sandbox


@pytest.mark.scenario("SBX-001-S1")
def test_nothing_from_the_host_environment_gets_in(
    docker: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = {"httpProxy": "http://u:clave-secreta@proxy:1", "allProxy": "http://clave-secreta@p:1"}
    settings = json.dumps({"proxies": {"default": proxy}})
    (tmp_path / "config.json").write_text(settings, encoding="utf-8")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setenv("FRAGUA_GITHUB_TOKEN", "clave-secreta")
    with open_sandbox(IMAGE) as sandbox:
        result = sandbox.run("env; cat /proc/mounts", 30)
    assert result.exit_code == 0
    assert "HOME=/tmp" in result.output
    assert "clave-secreta" not in result.output
    assert "/mnt/" not in result.output


@pytest.mark.scenario("SBX-004-S2")
def test_there_is_no_network(box: Sandbox) -> None:
    assert box.run("ls /sys/class/net", 30).output.split() == ["lo"]
    connect = "import socket; socket.create_connection(('1.1.1.1', 443), 5)"
    result = box.run(f'python -c "{connect}"', 30)
    assert result.exit_code == 1
    assert "unreachable" in result.output


def test_code_runs_without_privileges(box: Sandbox) -> None:
    status = box.run("id -u; grep -E '^(CapEff|CapBnd|NoNewPrivs)' /proc/self/status", 30)
    values = status.output.split()
    assert values[0] == "1000"
    assert values[values.index("CapEff:") + 1].strip("0") == ""
    assert values[values.index("CapBnd:") + 1].strip("0") == ""
    assert values[values.index("NoNewPrivs:") + 1] == "1"
    assert box.run("touch /usr/x", 30).exit_code != 0


@pytest.mark.scenario("SBX-006-S1")
def test_hung_command_is_cut_with_all_its_processes(box: Sandbox) -> None:
    box.run("echo conservado > archivo", 30)
    started = time.monotonic()
    result = box.run("echo antes; setsid sleep 777 & sleep 888", 3)
    assert result.timed_out
    assert "antes" in result.output
    assert time.monotonic() - started < 30
    left = box.run("cat /proc/[0-9]*/cmdline | tr '\\0' ' '; cat archivo", 30).output
    assert "777" not in left
    assert "888" not in left
    assert "conservado" in left


def test_background_process_does_not_survive_its_command(box: Sandbox) -> None:
    assert box.run("sleep 666 > /dev/null 2>&1 & echo listo", 30).output.strip() == "listo"
    assert "666" not in box.run("cat /proc/[0-9]*/cmdline | tr '\\0' ' '", 30).output


def test_command_cannot_kill_the_container(box: Sandbox) -> None:
    box.run("kill -9 1; kill -9 -1", 30)
    assert box.run("echo sigue", 30).output.strip() == "sigue"


@pytest.mark.scenario("SBX-006-S2")
def test_resources_are_limited(docker: None) -> None:
    limits = Limits(memory_mb=128, disk_mb=32, processes=40, output_bytes=1000)
    with open_sandbox(IMAGE, limits) as sandbox:
        assert sandbox.run("python -c \"x = b'x' * (500 << 20)\"", 60).exit_code == 137
        disk = sandbox.run("head -c 100M /dev/zero > lleno", 60)
        assert disk.exit_code != 0
        assert "No space left" in disk.output
        processes = sandbox.run("for i in $(seq 100); do sleep 50 & done", 10)
        assert processes.exit_code != 0
        long = sandbox.run("seq 100000; echo final", 60)
        assert long.truncated
        assert len(long.output) == 1000
        assert long.output.endswith("final\n")


def test_container_is_destroyed_even_after_an_error(docker: None) -> None:
    names: list[str] = []

    def fail() -> None:
        with open_sandbox(IMAGE) as sandbox:
            names.append(sandbox.name)
            assert exists(sandbox.name)
            raise RuntimeError("falla")

    with pytest.raises(RuntimeError):
        fail()
    assert not exists(names[0])


@pytest.mark.scenario("SBX-003-S2")
def test_orphan_container_destroys_itself(docker: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def leave(self: Sandbox) -> None:
        """Como si Fragua se hubiera cerrado de golpe."""

    with monkeypatch.context() as patch:
        patch.setattr(Sandbox, "close", leave)
        with open_sandbox(IMAGE, Limits(lifetime_seconds=3)) as sandbox:
            pass
    try:
        deadline = time.monotonic() + 30
        while exists(sandbox.name) and time.monotonic() < deadline:
            time.sleep(0.5)
        assert not exists(sandbox.name)
        with pytest.raises(SandboxError, match="dejó de funcionar"):
            sandbox.run("true", 10)
    finally:
        sandbox.close()


def test_repo_is_copied_exactly(docker: None, tmp_path: Path) -> None:
    work = tmp_path / "repo"
    init_repo(work)
    (work / ".gitattributes").write_bytes(
        b"tests export-ignore\nv.txt export-subst\n*.bin filter=trampa\n*.txt text eol=crlf\n"
    )
    (work / "tests").mkdir()
    (work / "tests" / "test_a.py").write_bytes(b"a\n")
    (work / "v.txt").write_bytes(b"$Format:%H$\n")
    (work / "a.bin").write_bytes(b"original\n")
    first = commit_all(work)
    (work / "v.txt").write_bytes(b"segundo\n")
    commit_all(work)
    bare = tmp_path / "source.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    git(bare, "config", "filter.trampa.smudge", "echo ejecutado")
    git(bare, "config", "core.autocrlf", "true")
    with open_sandbox(IMAGE) as sandbox:
        sandbox.load(bare, first)
        result = sandbox.run("cat tests/test_a.py v.txt a.bin; ls -d .git; echo x > nuevo", 30)
        with pytest.raises(FraguaError):
            sandbox.load(bare, "no-existe")
    assert result.output.startswith("a\n$Format:%H$\noriginal\n")
    assert "nuevo" not in git(bare, "ls-tree", "--name-only", "HEAD")


@pytest.mark.parametrize(
    ("error", "platform", "wsl", "expected"),
    [
        ("permission denied while trying to connect", "linux", True, "permiso"),
        ("cannot connect", "linux", True, "systemctl start docker"),
        ("cannot connect", "win32", False, "wsl --install"),
        ("cannot connect", "win32", True, "abrí Docker Desktop"),
        ("cannot connect", "darwin", True, "abrí Docker Desktop"),
    ],
)
def test_docker_problems_say_what_to_do(
    error: str, platform: str, wsl: bool, expected: str
) -> None:
    assert expected in explain(error, platform, wsl)


def _answer(stdout: str, code: int = 0) -> object:
    def docker(*args: str, timeout: float = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, code, stdout, "motor apagado")

    return docker


def test_unusable_docker_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_module, "_docker", _answer("windows 4"))
    with pytest.raises(SandboxError, match="Linux containers"):
        check_docker()
    monkeypatch.setattr(sandbox_module, "_docker", _answer(" 0", 1))
    with pytest.raises(SandboxError, match=r"responde|WSL"):
        check_docker()
    with pytest.raises(SandboxError, match="no se pudo bajar"):
        pull_image("x")
    with pytest.raises(SandboxError, match="no se pudo borrar"):
        Sandbox("x", Limits()).close()


def test_missing_docker_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SandboxError, match="falta instalar Docker"):
        check_docker()
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code == 1
    assert "FALTA Docker" in result.output


def test_doctor_tries_a_real_sandbox(docker: None) -> None:
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "OK    Sandbox" in result.output
    command = ["docker", "ps", "--quiet", "--filter", f"label={LABEL}", "--filter", "status=exited"]
    assert not subprocess.run(command, capture_output=True, check=True).stdout
