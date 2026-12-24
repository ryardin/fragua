"""El paquete de decisión: lo que necesita una persona para aprobar o rechazar el PR.

Se arma solo con lo que Fragua ya sabe del PR, sin un modelo: el nivel de riesgo y sus motivos,
qué cambia, qué dijeron los controles, la CI y el Reviewer, cómo se deshace y cuánto costó.
Las reglas y las señales van por separado, para que se vea qué exige una persona y qué solo
lo sugiere.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from fragua.controls import Finding
from fragua.policy import Classification, Reason
from fragua.review import Review

TITLE: Final = "## Paquete de decisión"
_LISTED: Final = 20
_NONE: Final = "- Ninguna."
# Reglas cuyo efecto no se deshace revirtiendo el código.
_OUTSIDE: Final = {
    "infrastructure": (
        "Cambia la infraestructura: si ya se aplicó, revertir el commit no la deshace; "
        "hay que volver a aplicar la versión anterior."
    ),
    "contract": "Cambia la CI o la configuración del repo: revertir vuelve a la anterior.",
    "new-dependencies": (
        "Agrega o actualiza dependencias: revertir las saca del lockfile, pero no de los "
        "entornos donde ya se instalaron."
    ),
}


@dataclass(frozen=True)
class FileStat:
    path: str
    added: int | None
    """Líneas agregadas; `None` si el archivo es binario."""
    removed: int | None


@dataclass(frozen=True)
class Package:
    """Todo lo que entra en el paquete. Inmutable: el mismo PR da el mismo texto."""

    issue: int
    title: str
    level: Classification
    files: tuple[FileStat, ...]
    """Vacía si no se pudo leer la copia del repo."""
    controls: tuple[Finding, ...]
    ci: str
    """Cómo terminó la CI del repo, en una frase que lo dice."""
    review: Review | str | None
    """La revisión del Reviewer, el motivo por el que no revisó, o `None` si no hay Reviewer."""
    cost: Decimal | None
    """Lo gastado en el issue; `None` si no se pudo leer."""


def _reasons(reasons: tuple[Reason, ...]) -> list[str]:
    return [f"- {reason.text}" for reason in reasons] or [_NONE]


def _files(files: tuple[FileStat, ...]) -> list[str]:
    if not files:
        return ["**Qué cambia:** no se pudo leer la lista de archivos; miralos en el PR."]
    added = sum(item.added or 0 for item in files)
    removed = sum(item.removed or 0 for item in files)
    count = f"{len(files)} {'archivo' if len(files) == 1 else 'archivos'}"
    lines = [f"**Qué cambia:** {count}, +{added} −{removed}."]
    for item in files[:_LISTED]:
        lines.append(
            f"- `{item.path}` (binario)"
            if item.added is None or item.removed is None
            else f"- `{item.path}` (+{item.added} −{item.removed})"
        )
    if len(files) > _LISTED:
        lines.append(f"- Y {len(files) - _LISTED} más.")
    return lines


def _review(review: Review | str | None) -> str:
    match review:
        case Review():
            blocks, risks = len(review.blocks), len(review.risks)
            if blocks:
                found = f"{blocks} {'bloqueo' if blocks == 1 else 'bloqueos'} sin corregir"
            elif risks:
                found = f"sin bloqueos; {risks} {'riesgo' if risks == 1 else 'riesgos'}"
            else:
                found = "sin bloqueos ni riesgos"
            return f"**Revisión del Reviewer:** {found}. El detalle está en su review del PR."
        case str():
            return f"**Revisión del Reviewer:** no pudo terminar ({review})."
        case None:
            return "**Revisión del Reviewer:** no hubo; no hay un Reviewer configurado."


def _undo(level: Classification) -> list[str]:
    lines = [
        "**Cómo se deshace:** si después de integrarlo hace falta volver atrás, se revierte "
        "el commit de integración (`git revert`) y se abre un PR con eso."
    ]
    rules = {reason.rule for reason in level.gates}
    lines += [f"- {text}" for rule, text in _OUTSIDE.items() if rule in rules]
    return lines


def render(package: Package, text: Callable[[str], str] = lambda value: value) -> str:
    """El comentario en markdown. `text` limpia lo que viene de afuera (título, modelos)."""
    level = package.level
    cost = (
        "no se pudo leer el registro de gastos"
        if package.cost is None
        else f"{package.cost:.4f} USD en este issue hasta ahora"
    )
    lines = [
        TITLE,
        "",
        f"**{level.title}.**",
        "",
        f"**Por qué:** resuelve el issue #{package.issue}, «{text(package.title)}».",
        "",
        *(text(line) for line in _files(package.files)),
        "",
        "**Reglas que exigen una persona:**",
        *(text(line) for line in _reasons(level.gates)),
        "",
        "**Señales que subieron el nivel:**",
        *(text(line) for line in _reasons(level.signals)),
        "",
        "**Verificación:**",
        f"- {package.ci}",
        *(text(f"- `{item.name}`: {item.verdict}. {item.title}.") for item in package.controls),
        "",
        text(_review(package.review)),
        "",
        "**QA:** no aplica todavía; Fragua no prueba la aplicación andando.",
        "",
        *_undo(level),
        "",
        f"**Costo:** {cost}.",
    ]
    return "\n".join(lines)
