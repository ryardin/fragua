"""Cambios hechos por Fragua en la configuración del usuario, sin perder sus comentarios."""

import io
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import cast

from ruamel.yaml import YAML

from fragua.config.loader import REPOS, ROUTING, DirectoryTree, FraguaConfig, load_tree
from fragua.errors import FraguaError
from fragua.gitio import commit, git


def require_config(root: Path, file: str = REPOS) -> None:
    """Comprueba que la configuración sea válida y que `file` no tenga cambios sin guardar."""
    if not (root / file).is_file():
        raise FraguaError("todavía no hay configuración: ejecutá primero `fragua init`")
    if git(root, "status", "--porcelain", "--", file).strip():
        raise FraguaError(
            f"{root / file} tiene cambios sin commitear: guardalos o descartalos primero"
        )
    load_tree(DirectoryTree(root))


def edit_config(
    root: Path, file: str, change: Callable[[dict[str, object]], None], message: str
) -> FraguaConfig:
    """Modifica un solo archivo y guarda la versión. Si queda inválido, lo deja como estaba."""
    require_config(root, file)
    path = root / file
    original = path.read_bytes()
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)  # pyright: ignore[reportUnknownMemberType]
    document = cast(dict[str, object], yaml.load(original.decode()))  # pyright: ignore[reportUnknownMemberType]
    change(document)
    output = io.StringIO()
    yaml.dump(document, output)  # pyright: ignore[reportUnknownMemberType]
    path.write_text(output.getvalue(), encoding="utf-8", newline="\n")
    try:
        config = load_tree(DirectoryTree(root))
        if git(root, "status", "--porcelain", "--", file).strip():
            commit(root, message, file)
    except BaseException:
        path.write_bytes(original)
        raise
    return config


def use_model(
    root: Path,
    role: str,
    provider: str,
    model: str,
    prices: tuple[Decimal, Decimal] | None,
    effort: str | None,
) -> FraguaConfig:
    """Asigna un modelo a un rol. `prices` (entrada, salida) es obligatorio si es nuevo."""

    def change(document: dict[str, object]) -> None:
        models = cast(dict[str, dict[str, object]], document["models"])
        roles = cast(dict[str, dict[str, object]], document["roles"])
        if role not in roles:
            raise FraguaError(f"el rol `{role}` no existe. Roles: {', '.join(roles)}")
        known = models.get(model)
        if prices:
            # Los precios de caché anteriores ya no corresponden.
            models[model] = {
                "provider": provider,
                "input_usd_per_mtok": float(prices[0]),
                "output_usd_per_mtok": float(prices[1]),
            }
        elif known is None or known["provider"] != provider:
            raise FraguaError(
                f"falta el precio de `{model}`, para poder controlar el gasto: indicá "
                "--input-price y --output-price, en USD por millón de tokens"
            )
        route = roles[role]
        route["model"] = model
        # Cada modelo acepta niveles distintos: el anterior podría no servir.
        route.pop("effort", None)
        if effort:
            route["effort"] = effort

    return edit_config(root, ROUTING, change, f"Usar {provider}/{model} en {role}")
