"""Manifiesto de la GitHub App de cada usuario: nombre, permisos y a dónde vuelve GitHub."""

import html
import json
import re
from typing import Final
from urllib.parse import quote, urlencode

HOMEPAGE: Final = "https://github.com/ryardin/fragua"

PERMISSIONS: Final[dict[str, str]] = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "write",
    "actions": "read",
    "statuses": "read",
    "metadata": "read",
}
"""Lo mínimo para abrir PRs y seguir su CI.

Sin `workflows`, GitHub rechaza cualquier cambio en `.github/workflows`: Fragua no puede tocar
la CI del repo. Sin `administration`, no puede cambiar la configuración del repo.
"""

_MAX_NAME: Final = 34


def check_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > _MAX_NAME:
        raise ValueError(f"el nombre de la App debe tener entre 1 y {_MAX_NAME} caracteres")
    return name


def check_organization(login: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login):
        raise ValueError(f"`{login}` no es un nombre de organización de GitHub")
    return login


def build(name: str, redirect_url: str) -> dict[str, object]:
    return {
        "name": check_name(name),
        "url": HOMEPAGE,
        # GitHub exige una dirección aunque la App no reciba webhooks: quedan apagados.
        "hook_attributes": {"url": HOMEPAGE, "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(PERMISSIONS),
        "default_events": [],
    }


def creation_url(state: str, organization: str | None = None) -> str:
    """Página de GitHub que recibe el manifiesto, en la cuenta personal o en una organización."""
    if organization is None:
        base = "https://github.com/settings/apps/new"
    else:
        base = f"https://github.com/organizations/{quote(check_organization(organization))}"
        base += "/settings/apps/new"
    return f"{base}?{urlencode({'state': state})}"


def start_page(manifest: dict[str, object], action: str) -> str:
    """Formulario que el navegador envía a GitHub: el manifiesto viaja por POST, no en la URL."""
    value = html.escape(json.dumps(manifest), quote=True)
    target = html.escape(action, quote=True)
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>Fragua</title></head>
<body>
<form id="manifest" method="post" action="{target}">
<input type="hidden" name="manifest" value="{value}">
<p>Fragua va a crear tu GitHub App. Si la página no avanza sola:</p>
<button type="submit">Seguir en GitHub</button>
</form>
<script>document.getElementById("manifest").submit();</script>
</body></html>
"""
