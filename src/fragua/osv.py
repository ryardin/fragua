"""Vulnerabilidades conocidas de un paquete en una versión, según OSV (https://osv.dev).

La consulta la hace Fragua desde la máquina: solo viajan nombres de paquetes y versiones, nunca
código del repo. OSV es una base pública, común a todos los lenguajes.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final, cast

import httpx

from fragua.errors import FraguaError

URL: Final = "https://api.osv.dev/v1/querybatch"
_BATCH: Final = 1000
_TIMEOUT: Final = 30


@dataclass(frozen=True)
class Package:
    ecosystem: str
    """Como lo nombra OSV; cada perfil da el suyo."""
    name: str
    version: str


def lookup(
    packages: Sequence[Package], client: httpx.Client | None = None
) -> list[tuple[str, ...]]:
    """Los identificadores de las vulnerabilidades de cada paquete, en el mismo orden."""
    own = client is None
    http = client or httpx.Client(timeout=_TIMEOUT, headers={"User-Agent": "fragua"})
    found: list[tuple[str, ...]] = []
    try:
        for start in range(0, len(packages), _BATCH):
            batch = packages[start : start + _BATCH]
            queries = [
                {"package": {"ecosystem": p.ecosystem, "name": p.name}, "version": p.version}
                for p in batch
            ]
            try:
                response = http.post(URL, json={"queries": queries})
            except httpx.HTTPError as exc:
                raise FraguaError(f"no se pudo consultar OSV: {exc}") from exc
            if response.status_code != HTTPStatus.OK:
                raise FraguaError(f"OSV respondió {response.status_code}")
            found += _parse(response, len(batch))
    finally:
        if own:
            http.close()
    return found


def _parse(response: httpx.Response, expected: int) -> list[tuple[str, ...]]:
    try:
        data: object = response.json()
    except ValueError as exc:
        raise FraguaError("OSV respondió algo que no se puede leer") from exc
    results = cast(dict[str, object], data).get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or len(cast(list[object], results)) != expected:
        raise FraguaError("OSV respondió algo que no se puede leer")
    found: list[tuple[str, ...]] = []
    for result in cast(list[object], results):
        vulns = cast(dict[str, object], result).get("vulns") if isinstance(result, dict) else None
        items = cast(list[object], vulns) if isinstance(vulns, list) else []
        ids = (cast(dict[str, object], v).get("id") for v in items if isinstance(v, dict))
        found.append(tuple(sorted(i for i in ids if isinstance(i, str))))
    return found
