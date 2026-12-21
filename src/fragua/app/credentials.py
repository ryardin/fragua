"""Credenciales de la GitHub App: fuera de la configuración versionada, solo para el usuario."""

import getpass
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from fragua.errors import FraguaError

FILE: Final = "github-app.json"


class AppCredentials(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    slug: str
    client_id: str
    owner: str
    html_url: str
    pem: SecretStr
    """La clave privada. `SecretStr` la oculta al mostrar el objeto."""

    @property
    def install_url(self) -> str:
        return f"{self.html_url}/installations/new"


def _restrict_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        folder.chmod(0o700)
        return
    # En Windows los permisos de archivo de Python no aplican: se quita la herencia y se deja
    # acceso solo al usuario actual.
    user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    account = f"{domain}\\{user}" if domain else user
    result = subprocess.run(
        ["icacls", str(folder), "/inheritance:r", "/grant:r", f"{account}:(OI)(CI)F"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise FraguaError(
            f"no se pudieron restringir los permisos de {folder}: {result.stdout.strip()}"
        )


def save(folder: Path, credentials: AppCredentials) -> Path:
    """Escribe en un archivo aparte y lo mueve al final: nunca queda una clave a medias."""
    _restrict_folder(folder)
    target = folder / FILE
    temporary = folder / f".{FILE}.{uuid.uuid4().hex[:8]}"
    values = credentials.model_dump(mode="json")
    values["pem"] = credentials.pem.get_secret_value()
    data = json.dumps(values, indent=2)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(data)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def load(folder: Path) -> AppCredentials | None:
    path = folder / FILE
    if not path.is_file():
        return None
    try:
        return AppCredentials.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        raise FraguaError(
            f"{path} está dañado. Borralo y creá la App de nuevo con `fragua app create`"
        ) from exc
