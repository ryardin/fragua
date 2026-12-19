"""Regla única de `schema_version`: una versión desconocida se rechaza, no se interpreta."""

from collections.abc import Mapping
from typing import Final

from fragua.errors import FraguaError

SUPPORTED_VERSIONS: Final[Mapping[str, frozenset[int]]] = {
    "repos": frozenset({1}),
    "global_policies": frozenset({1}),
    "routing_rules": frozenset({1}),
    "modes": frozenset({1}),
    "codegen": frozenset({1}),
    "trace_event": frozenset({1}),
    "budget_entry": frozenset({1}),
    "kill_switch": frozenset({1}),
    "drill": frozenset({1}),
    "golden_case": frozenset({1}),
    "intake_case": frozenset({1}),
    "seeded_bug": frozenset({1}),
    "eval_report": frozenset({1}),
    "gate_record": frozenset({1}),
    "checkpoint": frozenset({1}),
    "failure_index": frozenset({1}),
}


class SchemaVersionError(FraguaError):
    """El dato no declara una versión de formato utilizable."""

    def __init__(self, message: str, *, kind: str, location: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.location = location


class MissingSchemaVersion(SchemaVersionError):
    def __init__(self, kind: str, location: str) -> None:
        super().__init__(f"{location}: falta `schema_version`", kind=kind, location=location)


class UnsupportedSchemaVersion(SchemaVersionError):
    def __init__(self, kind: str, location: str, found: object) -> None:
        supported = sorted(SUPPORTED_VERSIONS[kind])
        super().__init__(
            f"{location}: schema_version {found!r} no soportada para `{kind}` "
            f"(soportadas: {supported})",
            kind=kind,
            location=location,
        )
        self.found = found


def check_schema_version(data: Mapping[str, object], *, kind: str, location: str) -> int:
    """Devuelve la versión declarada o falla, antes de mirar cualquier otro campo."""
    if "schema_version" not in data:
        raise MissingSchemaVersion(kind, location)
    version = data["schema_version"]
    # `True == 1` en Python: un booleano no es una versión.
    if type(version) is not int or version not in SUPPORTED_VERSIONS[kind]:
        raise UnsupportedSchemaVersion(kind, location, version)
    return version
