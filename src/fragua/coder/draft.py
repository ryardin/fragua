"""Propuesta de cambio de un repo, guardada como objetos de git en su copia.

Nunca se extraen archivos en la máquina ni se lee lo que haya escrito un comando del sandbox: la
propuesta contiene solo lo que pasó por `write` y `delete`.
"""

import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Final

from fragua.config.models import StrictModel
from fragua.config.yamlio import parse_yaml
from fragua.errors import FraguaError
from fragua.gitio import GitError, git, git_bytes

CODEGEN: Final = ".fragua/codegen.yaml"
_MAX_FILE: Final = 1_000_000
_PROTECTED: Final = (".fragua", ".github/workflows", ".github/actions")


class DraftError(FraguaError):
    """Operación inválida; el mensaje le sirve al agente para corregirla."""


class CodegenFile(StrictModel):
    schema_version: int
    command: str
    outputs: tuple[str, ...]
    """Patrones de los archivos generados, como `src/api/**`."""

    def generates(self, path: str) -> bool:
        return any(
            PurePosixPath(path).full_match(output) or fnmatchcase(path, output)
            for output in self.outputs
        )


@dataclass(frozen=True)
class _Entry:
    mode: str
    kind: str
    sha: str


def _clean(path: str) -> str:
    parts = path.split("/")
    if (
        not path
        or re.search(r"[\x00-\x1f\\:]", path)
        or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)
    ):
        raise DraftError(f"ruta inválida: `{path}`. Usá una relativa a la raíz, como `src/a.py`")
    return path


class Draft:
    def __init__(self, source: Path, commit: str, start: str | None = None) -> None:
        """`start`: una propuesta anterior desde la que seguir; sin ella, la versión original."""
        self.source = source
        self.base = git(source, "rev-parse", "--verify", f"{commit}^{{tree}}").strip()
        self.tree = (
            git(source, "rev-parse", "--verify", f"{start}^{{tree}}").strip()
            if start
            else self.base
        )
        self._codegen = self._read_codegen()

    @property
    def codegen(self) -> CodegenFile | None:
        """Lo que el repo declara como código generado, si declara algo."""
        return self._codegen

    def regenerate(self, files: Mapping[str, tuple[bytes, bool]]) -> tuple[str, ...]:
        """Reemplaza el código generado por `files` (`ruta: (contenido, ejecutable)`).

        Lo hace Fragua, no el Coder: con lo que produjo el generador del repo en un sandbox.
        Devuelve los archivos que cambiaron.
        """
        generated = self._codegen
        if generated is None:
            return ()
        before = self.tree
        for path in self.paths():
            if generated.generates(path) and path not in files:
                self._update("-z", "--index-info", stdin=f"0 {'0' * 40}\t{path}\0".encode())
        for path, (data, executable) in sorted(files.items()):
            if not generated.generates(_clean(path)) or path.lower().startswith(_PROTECTED):
                raise DraftError(f"`{path}` no está declarado como código generado")
            self._store_bytes(path, data, "100755" if executable else "100644")
        written, deleted = self.changes(before)
        return tuple(sorted((*written, *deleted)))

    def _read_codegen(self) -> CodegenFile | None:
        if self._entry(CODEGEN) is None:
            return None
        text = self.read(CODEGEN)
        return parse_yaml(text, CodegenFile, kind="codegen", file=CODEGEN)

    def paths(self, pattern: str = "**") -> tuple[str, ...]:
        listing = git(self.source, "ls-tree", "-r", "-z", "--name-only", self.tree)
        found = (path for path in listing.split("\0") if path)
        return tuple(path for path in found if PurePosixPath(path).full_match(pattern))

    def read(self, path: str) -> str:
        """Texto del archivo, con saltos de línea `\\n` aunque use otros."""
        return self._text(path, self._file(path)).replace("\r\n", "\n")

    def search(self, pattern: str, files: str = "**") -> tuple[str, ...]:
        """Líneas `ruta:número:texto` que cumplen una expresión regular extendida."""
        options = ("grep", "-n", "-I", "-E", "--no-color", "--full-name", "-e", pattern)
        try:
            output = git_bytes(
                self.source, *options, self.tree, "--", f":(glob){files}", timeout=30, accept=(0, 1)
            )
        except GitError as exc:
            raise DraftError(f"no se pudo buscar: {exc}") from exc
        lines = output.decode("utf-8", "replace").splitlines()
        return tuple(line.removeprefix(f"{self.tree}:") for line in lines)

    def replace(self, path: str, old: str, new: str) -> None:
        entry = self._editable(path)
        raw = self._text(path, entry)
        text = raw.replace("\r\n", "\n")
        # Si el archivo mezcla saltos de línea, convertirlo tocaría líneas ajenas al cambio.
        crlf = "\r\n" in raw and raw == text.replace("\n", "\r\n")
        if not crlf:
            text = raw
        count = text.count(old) if old else 0
        if count != 1:
            problem = "no aparece" if count == 0 else f"aparece {count} veces"
            raise DraftError(
                f"el texto a reemplazar {problem} en `{path}`: tiene que ser exacto y único"
            )
        result = text.replace(old, new)
        self._store(path, result.replace("\n", "\r\n") if crlf else result, entry.mode)

    def create(self, path: str, text: str) -> None:
        self._check_allowed(path)
        if self._entry(path) is not None:
            raise DraftError(f"`{path}` ya existe: editalo")
        self._store(path, text, "100644")

    def delete(self, path: str) -> None:
        self._text(path, self._editable(path))
        # `--remove` exige un árbol de trabajo; una entrada con modo 0 hace lo mismo sin él.
        self._update("-z", "--index-info", stdin=f"0 {'0' * 40}\t{path}\0".encode())

    def overlay(self, paths: tuple[str, ...]) -> str:
        """Versión original con solo esos archivos tomados de la propuesta."""
        entries = "".join(
            f"{entry.mode} {entry.sha}\t{path}\0"
            for path in paths
            if (entry := self._entry(path)) is not None
        )
        return self._write(self.base, "-z", "--index-info", stdin=entries.encode())

    def diff(self) -> str:
        """Cambio completo, en formato de `git apply`."""
        # Todo explícito: ni la configuración del usuario ni los atributos del repo lo alteran.
        options = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text")
        prefixes = ("--src-prefix=a/", "--dst-prefix=b/")
        trees = (self.base, self.tree)
        return git_bytes(self.source, "diff", *options, *prefixes, *trees, "--").decode()

    def changes(self, since: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """`(escritos, borrados)` respecto de otra versión de la propuesta."""
        options = ("diff-tree", "-r", "-z", "--name-status", "--no-renames")
        parts = git(self.source, *options, since, self.tree).split("\0")[:-1]
        pairs = list(zip(parts[::2], parts[1::2], strict=True))
        written = tuple(path for status, path in pairs if status != "D")
        return written, tuple(path for status, path in pairs if status == "D")

    def _entry(self, path: str) -> _Entry | None:
        options = ("--literal-pathspecs", "ls-tree", "-z", self.tree, "--", _clean(path))
        listing = git(self.source, *options).split("\0")[0]
        return _Entry(*listing.split("\t")[0].split(" ")) if listing else None

    def _file(self, path: str) -> _Entry:
        entry = self._entry(path)
        if entry is None:
            raise DraftError(f"`{path}` no existe")
        if entry.kind != "blob" or entry.mode == "120000":
            raise DraftError(f"`{path}` no es un archivo común")
        return entry

    def _editable(self, path: str) -> _Entry:
        self._check_allowed(path)
        return self._file(path)

    def _check_allowed(self, path: str) -> None:
        folded = _clean(path).lower()
        if any(folded == item or folded.startswith(f"{item}/") for item in _PROTECTED):
            raise DraftError(f"`{path}` define la CI o la configuración de Fragua: no se modifica")
        generated = self._codegen
        if generated and generated.generates(path):
            raise DraftError(
                f"`{path}` es código generado: cambiá su fuente. Fragua lo regenera con "
                f"`{generated.command}` cuando termines"
            )

    def _text(self, path: str, entry: _Entry) -> str:
        if int(git(self.source, "cat-file", "-s", entry.sha)) > _MAX_FILE:
            raise DraftError(f"`{path}` es demasiado grande")
        data = git_bytes(self.source, "cat-file", "blob", entry.sha)
        try:
            text = data.decode()
        except UnicodeDecodeError as exc:
            raise DraftError(f"`{path}` no es texto UTF-8") from exc
        if "\0" in text:
            raise DraftError(f"`{path}` es un archivo binario")
        return text

    def _store(self, path: str, text: str, mode: str) -> None:
        self._store_bytes(path, text.encode(), mode)

    def _store_bytes(self, path: str, data: bytes, mode: str) -> None:
        if len(data) > _MAX_FILE:
            raise DraftError(f"`{path}` quedaría demasiado grande")
        sha = git_bytes(self.source, "hash-object", "-w", "--stdin", stdin=data).decode().strip()
        self._update("--add", "--cacheinfo", f"{mode},{sha},{path}")

    def _update(self, *arguments: str, stdin: bytes = b"") -> None:
        self.tree = self._write(self.tree, *arguments, stdin=stdin)

    def _write(self, start: str, *arguments: str, stdin: bytes = b"") -> str:
        with tempfile.TemporaryDirectory(prefix="fragua-") as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            git(self.source, "read-tree", start, env=env)
            try:
                git_bytes(self.source, "update-index", *arguments, env=env, stdin=stdin)
            except GitError as exc:
                raise DraftError(f"no se pudo guardar el cambio: {exc}") from exc
            return git(self.source, "write-tree", env=env).strip()
