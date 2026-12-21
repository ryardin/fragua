"""La ayuda y los errores de uso de la CLI, en castellano.

Typer los trae en inglés y no ofrece traducciones, así que `apply` reemplaza sus textos. La
versión de Typer está fijada; los tests de la CLI avisan si una nueva cambia estos textos.
"""

import re
from collections.abc import Callable
from typing import Any, Final

from typer import core, rich_utils

_HELP: Final = {
    "Show this message and exit.": "Muestra esta ayuda y termina",
    "Install completion for the current shell.": (
        "Instala el autocompletado de comandos en tu terminal"
    ),
    "Show completion for the current shell, to copy it or customize the installation.": (
        "Muestra el autocompletado de comandos, para copiarlo o instalarlo a mano"
    ),
}
_TYPES: Final = {
    "str": "texto",
    "int": "entero",
    "int range": "entero",
    "float": "número",
    "float range": "número",
    "path": "ruta",
}
_USAGE: Final = (
    ("Usage: ", "Uso: "),
    ("[OPTIONS]", "[OPCIONES]"),
    ("COMMAND [ARGS]...", "COMANDO [ARGUMENTOS]..."),
)
# Se aplican en orden sobre el mensaje entero; lo que no coincide queda como está.
_ERRORS: Final = (
    (r"^Missing argument '(.+?)'\.", r"Falta el argumento \1."),
    (r"^Missing option '(.+?)'\.", r"Falta la opción \1."),
    (r"^Missing command\.", "Falta el comando."),
    (r"^No such command '(.+?)'\.", r"No existe el comando \1."),
    (r"^No such option: (\S+)", r"No existe la opción \1."),
    (r"Did you mean (.+?)\?", r"¿Quisiste decir \1?"),
    (r"\(Possible options: (.+?)\)", r"(Opciones posibles: \1)"),
    (r"^Got unexpected extra argument\(s\) \((.+)\)$", r"Sobra lo siguiente: \1"),
    (r"^Option '(.+?)' requires an argument\.", r"La opción \1 necesita un valor."),
    (r"^Option '(.+?)' does not take a value\.", r"La opción \1 no lleva valor."),
    (r"^Invalid value for (.+?):", r"Valor inválido para \1:"),
    (r"^Invalid value:", "Valor inválido:"),
    (r": Value error, ", ": "),
    (r"Input should be a valid integer.*$", "tiene que ser un número entero"),
    (r"Input should be a valid number.*$", "tiene que ser un número"),
    (r"Input should be greater than or equal to (\S+)$", r"tiene que ser \1 o más"),
    (r"Input should be greater than (\S+)$", r"tiene que ser más que \1"),
    (r"Input should be less than or equal to (\S+)$", r"tiene que ser \1 o menos"),
    (r"Input should be less than (\S+)$", r"tiene que ser menos que \1"),
    (r"(\S+) is not one of (.+)\.$", r"\1 no es una de estas opciones: \2."),
)


def usage(text: str) -> str:
    for english, spanish in _USAGE:
        text = text.replace(english, spanish)
    return text


def error(message: str) -> str:
    for pattern, replacement in _ERRORS:
        message = re.sub(pattern, replacement, message)
    return message


def apply() -> None:
    """Reemplaza los textos de Typer. Se llama una sola vez, al cargar la CLI."""
    rich_utils.DEFAULT_STRING = "[por defecto: {}]"
    rich_utils.ENVVAR_STRING = "[variable: {}]"
    rich_utils.REQUIRED_LONG_STRING = "[obligatorio]"
    rich_utils.DEPRECATED_STRING = "(obsoleto) "
    rich_utils.ARGUMENTS_PANEL_TITLE = "Argumentos"
    rich_utils.OPTIONS_PANEL_TITLE = "Opciones"
    rich_utils.COMMANDS_PANEL_TITLE = "Comandos"
    rich_utils.ERRORS_PANEL_TITLE = "Error"
    rich_utils.ABORTED_TEXT = "Cancelado."
    rich_utils.RICH_HELP = "Para ver la ayuda: [blue]'{command_path} {help_option}'[/]"
    rich_utils.OptionHighlighter.highlights = [
        pattern.replace("Usage: ", "Uso: ") for pattern in rich_utils.OptionHighlighter.highlights
    ]
    for command in (core.TyperCommand, core.TyperGroup):
        _wrap(command, "get_usage", _usage)
    for parameter in (core.TyperOption, core.TyperArgument):
        _wrap(parameter, "display_type_rich", _display_type)
    _wrap(rich_utils, "rich_format_help", _format_help)
    _wrap(rich_utils, "rich_format_error", _format_error)


def _usage(original: Callable[..., str], self: Any, ctx: Any) -> str:
    return usage(original(self, ctx))


def _display_type(original: Callable[..., str | None], self: Any, ctx: Any) -> str | None:
    if getattr(self, "is_flag", False):
        return None
    shown = original(self, ctx)
    if shown is None:
        return None
    label = shown.removeprefix("<").removesuffix(">")
    return f"<{_TYPES.get(label, label)}>"


def _format_help(original: Callable[..., None], *, obj: Any, ctx: Any, **kwargs: Any) -> None:
    for parameter in obj.get_params(ctx):
        if parameter.help in _HELP:
            parameter.help = _HELP[parameter.help]
    original(obj=obj, ctx=ctx, **kwargs)


def _format_error(original: Callable[..., None], exception: Any) -> None:
    message = error(exception.format_message())
    exception.format_message = lambda: message
    original(exception)


def _wrap(owner: object, name: str, replacement: Callable[..., Any]) -> None:
    """Cambia `owner.name` por `replacement`, que recibe primero la versión de Typer."""
    original = getattr(owner, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return replacement(original, *args, **kwargs)

    setattr(owner, name, wrapper)
