"""La CI de un commit: sus checks, la espera hasta que terminen y el log de los que fallaron.

Cuenta los check runs (GitHub Actions y otras Apps) y los estados de commit (CI externas más
viejas). Ignora los checks propios de Fragua (`fragua/...`): no son la CI del repo.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import Final

import httpx
from pydantic import BaseModel, TypeAdapter

from fragua.app.rest import expect, parse, send
from fragua.github import API, api_headers
from fragua.obs.redact import redact_text

_PAGE: Final = 100
_MAX_PAGES: Final = 5
_ACTIONS: Final = "github-actions"
_OWN_PREFIX: Final = "fragua/"
_MAX_LOG_BYTES: Final = 5_000_000
_EXCERPT_LINES: Final = 150
_EXCERPT_CHARS: Final = 12_000
_PASSED: Final = frozenset({"success", "neutral", "skipped"})


class CheckState(StrEnum):
    PENDING = "pendiente"
    PASSED = "pasó"
    FAILED = "falló"


@dataclass(frozen=True)
class Check:
    name: str
    state: CheckState
    url: str
    """Dónde verlo en GitHub."""
    job: int | None = None
    """Job de GitHub Actions, si lo es: de ahí sale el log."""
    summary: str = ""
    """Lo que el check informa de sí mismo, si no es de Actions."""


class _App(BaseModel):
    slug: str


class _Output(BaseModel):
    title: str | None = None
    summary: str | None = None
    text: str | None = None


class _Run(BaseModel):
    id: int
    name: str
    status: str
    conclusion: str | None = None
    html_url: str | None = None
    details_url: str | None = None
    app: _App | None = None
    output: _Output | None = None


class _Runs(BaseModel):
    check_runs: list[_Run]


class _Status(BaseModel):
    context: str
    state: str
    target_url: str | None = None
    description: str | None = None


class _Combined(BaseModel):
    statuses: list[_Status]


def _from_run(run: _Run) -> Check:
    if run.status != "completed":
        state = CheckState.PENDING
    else:
        state = CheckState.PASSED if run.conclusion in _PASSED else CheckState.FAILED
    actions = run.app is not None and run.app.slug == _ACTIONS
    output = run.output or _Output()
    summary = "\n\n".join(part for part in (output.title, output.summary, output.text) if part)
    return Check(
        run.name,
        state,
        run.html_url or run.details_url or "",
        run.id if actions else None,
        "" if actions else summary,
    )


def _from_status(status: _Status) -> Check:
    states = {"success": CheckState.PASSED, "pending": CheckState.PENDING}
    return Check(
        status.context,
        states.get(status.state, CheckState.FAILED),
        status.target_url or "",
        summary=status.description or "",
    )


@dataclass(frozen=True)
class CheckClient:
    client: httpx.Client
    token: Callable[[str], str]

    def checks(self, repo: str, sha: str) -> tuple[Check, ...]:
        """Los checks de la CI sobre ese commit exacto."""
        found: list[Check] = []
        for page in range(1, _MAX_PAGES + 1):
            response = self._get(
                f"/repos/{repo}/commits/{sha}/check-runs?per_page={_PAGE}&page={page}", repo
            )
            expect(response, HTTPStatus.OK, f"leer los checks de {sha[:12]}")
            runs = parse(TypeAdapter(_Runs), response.content).check_runs
            found += [_from_run(run) for run in runs]
            if len(runs) < _PAGE:
                break
        response = self._get(f"/repos/{repo}/commits/{sha}/status?per_page={_PAGE}", repo)
        expect(response, HTTPStatus.OK, f"leer los estados de {sha[:12]}")
        found += [
            _from_status(item) for item in parse(TypeAdapter(_Combined), response.content).statuses
        ]
        return tuple(check for check in found if not check.name.startswith(_OWN_PREFIX))

    def log(self, repo: str, check: Check) -> str:
        """El log del check que falló, sin secretos visibles ni colores."""
        if check.job is None:
            return excerpt(check.summary)
        # GitHub responde con una redirección a un enlace temporal; httpx no le pasa el token.
        url = f"/repos/{repo}/actions/jobs/{check.job}/logs"
        with self.client.stream(
            "GET",
            f"{API}{url}",
            headers=api_headers(self.token(repo)),
            follow_redirects=True,
        ) as response:
            expect(response, HTTPStatus.OK, f"leer el log de {check.name}")
            data = b""
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) >= _MAX_LOG_BYTES:
                    break
        return excerpt(data.decode("utf-8", "replace"))

    def _get(self, path: str, repo: str) -> httpx.Response:
        return send(self.client, "GET", path, api_headers(self.token(repo)))


_TIMESTAMP: Final = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ", re.MULTILINE)
_COLOR: Final = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_GROUP: Final = "##[group]"


def excerpt(log: str) -> str:
    """Lo que sirve para entender la falla: el paso donde falló, recortado y sin secretos.

    En los logs de GitHub Actions cada paso empieza con `##[group]`. Se toma el que tiene el
    primer `##[error]`, o el último si ninguno lo tiene, y se quedan sus últimas líneas.
    """
    text = _COLOR.sub("", _TIMESTAMP.sub("", log.replace("\r\n", "\n")))
    steps: list[list[str]] = [[]]
    for line in text.split("\n"):
        if line.startswith(_GROUP) and steps[-1]:
            steps.append([])
        steps[-1].append(line)
    chosen = next((step for step in steps if any("##[error]" in line for line in step)), steps[-1])
    head = chosen[0].removeprefix(_GROUP).strip() if chosen and chosen[0].startswith(_GROUP) else ""
    lines = [line for line in chosen[1:] if line.strip()] if head else chosen
    tail = "\n".join(lines[-_EXCERPT_LINES:])[-_EXCERPT_CHARS:]
    clean, _ = redact_text(tail.strip())
    return f"Paso: {head}\n{clean}" if head else clean


class CiResult(StrEnum):
    PASSED = "pasó"
    FAILED = "falló"
    NONE = "sin-ci"
    """No apareció ningún check: el repo no tiene CI para los PRs."""
    TIMEOUT = "sin-terminar"


@dataclass(frozen=True)
class CiRun:
    result: CiResult
    checks: tuple[Check, ...]

    @property
    def failed(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.state is CheckState.FAILED)


@dataclass(frozen=True)
class CiWait:
    """Espera a que termine la CI de un commit, consultando cada `every` segundos."""

    checks: Callable[[str, str], tuple[Check, ...]]
    every: float = 20
    timeout: float = 3600
    grace: float = 180
    """Si en este tiempo no aparece ningún check, el repo no tiene CI para los PRs."""
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic

    def __call__(self, repo: str, sha: str) -> CiRun:
        start = self.monotonic()
        while True:
            found = self.checks(repo, sha)
            elapsed = self.monotonic() - start
            if found and all(check.state is not CheckState.PENDING for check in found):
                failed = any(check.state is CheckState.FAILED for check in found)
                return CiRun(CiResult.FAILED if failed else CiResult.PASSED, found)
            if not found and elapsed >= self.grace:
                return CiRun(CiResult.NONE, ())
            if elapsed >= self.timeout:
                return CiRun(CiResult.TIMEOUT, found)
            self.sleep(self.every)
