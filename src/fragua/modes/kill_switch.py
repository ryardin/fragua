"""Kill switch global. Ante la duda (fuente ilegible) se considera activo."""

import json
import os
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast

from fragua.config.loader import MODES
from fragua.config.models import ModesFile
from fragua.config.yamlio import parse_yaml
from fragua.errors import FraguaError
from fragua.gitio import git
from fragua.schema import check_schema_version


class KillSwitchActive(FraguaError):
    pass


class KillSwitchSource(Protocol):
    def active_reason(self) -> str | None:
        """Motivo si está activo; `None` si no. Si no puede saberlo, lanza `FraguaError`."""
        ...


@dataclass(frozen=True)
class LocalOverride:
    """Freno de emergencia: un archivo en el directorio de estado que comparten las instancias."""

    path: Path

    def engage(self, reason: str, now: datetime) -> str:
        token = uuid.uuid4().hex
        payload = {"schema_version": 1, "token": token, "reason": reason, "at": now.isoformat()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{token}")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        _replace(temporary, self.path)
        return token

    def release(self, *, only_token: str | None = None) -> bool:
        """Quita el freno. Con `only_token`, solo si nadie lo activó de nuevo mientras tanto."""
        if only_token is not None and self._read().get("token") != only_token:
            return False
        self.path.unlink(missing_ok=True)
        return True

    def active_reason(self) -> str | None:
        data = self._read()
        return str(data.get("reason")) if data else None

    def _read(self) -> dict[str, object]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            raise FraguaError(f"{self.path}: no se puede leer: {exc}") from exc
        try:
            data: object = json.loads(text)
        except ValueError as exc:
            raise FraguaError(f"{self.path}: contenido inválido") from exc
        if not isinstance(data, dict):
            raise FraguaError(f"{self.path}: contenido inválido")
        result = cast(dict[str, object], data)
        check_schema_version(result, kind="kill_switch", location=str(self.path))
        return result


def _replace(source: Path, target: Path) -> None:
    # En Windows el reemplazo falla mientras otro proceso tiene el destino abierto.
    for _ in range(50):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            time.sleep(0.02)
    os.replace(source, target)


@dataclass
class ConfigFlag:
    """Flag `kill_switch` de `modes.yaml`, leído de la rama viva de `fragua-config`.

    El resto de la config está fijada a un tag; este flag no puede estarlo, porque una instancia
    en marcha nunca vería el cambio.
    """

    repo: Path
    branch: str = "main"
    remote: str | None = None
    ttl_seconds: float = 5
    fetch_timeout: float = 3
    monotonic: Callable[[], float] = time.monotonic
    _checked_at: float | None = field(default=None, init=False)
    _reason: str | None = field(default=None, init=False)

    def active_reason(self) -> str | None:
        now = self.monotonic()
        if self._checked_at is None or now - self._checked_at >= self.ttl_seconds:
            self._reason = self._read()
            self._checked_at = now
        return self._reason

    def _read(self) -> str | None:
        ref = f"refs/heads/{self.branch}"
        if self.remote:
            tracking = f"refs/remotes/{self.remote}/{self.branch}"
            git(
                self.repo,
                "fetch",
                "--quiet",
                self.remote,
                f"+{ref}:{tracking}",
                timeout=self.fetch_timeout,
            )
            ref = tracking
        text = git(self.repo, "show", f"{ref}:{MODES}")
        modes = parse_yaml(text, ModesFile, kind="modes", file=f"{ref}:{MODES}")
        return f"flag `kill_switch` en {ref}" if modes.kill_switch else None


@dataclass(frozen=True)
class KillSwitch:
    sources: Sequence[KillSwitchSource]

    def active_reason(self) -> str | None:
        for source in self.sources:
            try:
                reason = source.active_reason()
            except FraguaError as exc:
                return f"no se pudo leer el estado del kill switch: {exc}"
            if reason is not None:
                return reason
        return None

    def ensure_inactive(self) -> None:
        if (reason := self.active_reason()) is not None:
            raise KillSwitchActive(f"kill switch activo: {reason}")
