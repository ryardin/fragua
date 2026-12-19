"""YAML validado contra pydantic, con errores que señalan archivo, clave y línea."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

import yaml
from pydantic import BaseModel, ValidationError

from fragua.errors import FraguaError
from fragua.schema import MissingSchemaVersion, UnsupportedSchemaVersion, check_schema_version

type KeyPath = tuple[str | int, ...]


@dataclass(frozen=True)
class ConfigIssue:
    file: str
    key: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.key or '(raíz)'}: {self.message}"


class ConfigError(FraguaError):
    def __init__(self, issues: Sequence[ConfigIssue]) -> None:
        super().__init__("\n".join(str(issue) for issue in issues))
        self.issues = tuple(issues)


def _index_lines(
    node: yaml.Node, path: KeyPath, lines: dict[KeyPath, int], duplicates: list[KeyPath]
) -> None:
    lines.setdefault(path, node.start_mark.line + 1)
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            key = str(key_node.value)
            child = (*path, key)
            if key in seen:
                duplicates.append(child)
            seen.add(key)
            lines[child] = key_node.start_mark.line + 1
            _index_lines(value_node, child, lines, duplicates)
    elif isinstance(node, yaml.SequenceNode):
        for index, item in enumerate(node.value):
            _index_lines(item, (*path, index), lines, duplicates)


def _line_of(path: KeyPath, lines: Mapping[KeyPath, int]) -> int:
    """Línea de la clave o, si falta, la de su contenedor más cercano."""
    while path and path not in lines:
        path = path[:-1]
    return lines.get(path, 1)


def _dotted(path: KeyPath) -> str:
    return ".".join(str(part) for part in path)


def parse_yaml[M: BaseModel](text: str, model: type[M], *, kind: str, file: str) -> M:
    lines: dict[KeyPath, int] = {}
    duplicates: list[KeyPath] = []
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        if node is not None:
            _index_lines(node, (), lines, duplicates)
        raw: object = yaml.safe_load(text)
    except yaml.MarkedYAMLError as exc:
        line = exc.problem_mark.line + 1 if exc.problem_mark else 1
        raise ConfigError([ConfigIssue(file, "", line, f"YAML inválido: {exc.problem}")]) from exc
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        raise ConfigError([ConfigIssue(file, "", 1, f"YAML inválido: {exc}")]) from exc

    if not isinstance(raw, dict):
        raise ConfigError([ConfigIssue(file, "", 1, "se esperaba un mapa en la raíz")])
    data = cast(dict[str, object], raw)
    if duplicates:
        raise ConfigError(
            [
                ConfigIssue(file, _dotted(p), _line_of(p, lines), "clave duplicada")
                for p in duplicates
            ]
        )
    try:
        check_schema_version(data, kind=kind, location=file)
    except (MissingSchemaVersion, UnsupportedSchemaVersion) as exc:
        exc.add_note(f"archivo: {file}")
        raise
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        issues = [
            ConfigIssue(
                file,
                _dotted(error["loc"]),
                _line_of(error["loc"], lines),
                "clave desconocida" if error["type"] == "extra_forbidden" else error["msg"],
            )
            for error in exc.errors()
        ]
        raise ConfigError(issues) from exc
