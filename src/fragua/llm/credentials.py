"""Claves de los proveedores: detecta las mal pegadas y explica los rechazos sin mostrarlas."""

import re
from typing import Final

from fragua.llm.messages import ModelError

# Solo los comienzos que identifican a un proveedor sin ambigüedad.
_PREFIXES: Final = {
    "sk-ant-": "anthropic",
    "sk-or-": "openrouter",
    "sk-proj-": "openai",
    "gsk_": "groq",
    "AIza": "gemini",
}
# Cómo avisan los proveedores que la cuenta no tiene saldo o llegó a su tope: Anthropic responde
# 400 con "credit balance", OpenAI y Gemini 429 con "quota", OpenRouter y DeepSeek 402.
_NO_FUNDS: Final = re.compile(
    r"credit balance|insufficient[ _](credits?|balance|quota|funds)|exceeded your current quota"
    r"|billing",
    re.IGNORECASE,
)
_RETRY: Final = (
    "Copiala y cargala de nuevo. Si la terminal no pega bien con Ctrl+V, probá con clic derecho"
)


def clean_key(raw: str | None, variable: str) -> str:
    """La clave sin espacios alrededor, o vacía si falta. Falla si está mal pegada."""
    key = (raw or "").strip()
    half = len(key) // 2
    if not key.isascii() or not key.isprintable():
        problem = "tiene caracteres invisibles o que no van en una clave"
    elif any(character.isspace() for character in key):
        problem = "tiene espacios en el medio"
    elif key[:1] in ("'", '"') or key[-1:] in ("'", '"'):
        problem = "incluye las comillas"
    elif key.startswith(f"{variable}="):
        problem = "incluye el nombre de la variable"
    elif half >= 10 and key[:half] == key[half:]:
        problem = "está pegada dos veces"
    else:
        return key
    raise ModelError(f"la clave de {variable} quedó mal pegada: {problem}. {_RETRY}")


def rejected_key(provider: str, variable: str, key: str) -> str:
    """Qué decir cuando el proveedor no acepta una clave que parece bien escrita."""
    owner = next((name for prefix, name in _PREFIXES.items() if key.startswith(prefix)), provider)
    if owner != provider:
        cause = f"parece una clave de `{owner}`"
    else:
        cause = "puede estar incompleta, vencida, anulada o ser de otro proveedor"
    return (
        f"`{provider}` rechazó la clave de {variable}, de {len(key)} caracteres: {cause}. "
        "Copiala de nuevo o creá otra en la página del proveedor"
    )


def out_of_funds(status: int, detail: str) -> bool:
    """Si el proveedor rechazó el pedido porque la cuenta no tiene saldo o llegó a su tope."""
    return status == 402 or (status in (400, 403, 429) and _NO_FUNDS.search(detail) is not None)


def no_funds(provider: str) -> str:
    """Qué decir cuando la cuenta del proveedor no tiene saldo: reintentar no sirve."""
    return (
        f"tu cuenta de `{provider}` no tiene saldo o llegó a su tope de gasto o de cuota. "
        "Cargá crédito o revisá el plan en la página del proveedor y volvé a intentar; "
        "no es un límite de Fragua"
    )
