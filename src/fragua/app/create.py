"""Creación de la GitHub App desde un manifiesto, con un servidor local que recibe la respuesta.

1. El navegador abre el servidor local, que le entrega el manifiesto en un formulario.
2. El usuario confirma en GitHub, que vuelve al servidor local con un código.
3. Fragua cambia el código por las credenciales de la App.

El servidor escucha solo en 127.0.0.1 y acepta una única respuesta, con el `state` que emitió.
"""

import re
import secrets
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Final
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from fragua.app import manifest
from fragua.app.credentials import AppCredentials
from fragua.github import API, GitHubError, api_headers

_CODE: Final = re.compile(r"[A-Za-z0-9_-]{1,100}")
_DONE: Final = "<p>Listo. Volvé a la terminal: Fragua termina de crear tu App.</p>"
_REJECTED: Final = "<p>Fragua no esperaba esta respuesta y la ignoró.</p>"


@dataclass
class _Waiting:
    state: str
    page: str
    code: str | None = None
    rejected: int = 0
    received: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def answer(self, query: str) -> bool:
        """Acepta el código solo una vez y solo con el `state` emitido."""
        values = parse_qs(query)
        state = values.get("state", [""])[0]
        code = values.get("code", [""])[0]
        with self.lock:
            valid = (
                self.code is None
                and secrets.compare_digest(state.encode(), self.state.encode())
                and _CODE.fullmatch(code) is not None
            )
            if not valid:
                self.rejected += 1
                return False
            self.code = code
        self.received.set()
        return True


def _handler(waiting: _Waiting) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/":
                self._reply(HTTPStatus.OK, waiting.page)
            elif url.path == "/callback":
                accepted = waiting.answer(url.query)
                status = HTTPStatus.OK if accepted else HTTPStatus.BAD_REQUEST
                self._reply(status, _DONE if accepted else _REJECTED)
            else:
                self._reply(HTTPStatus.NOT_FOUND, "")

        def _reply(self, status: HTTPStatus, body: str) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            """Sin registro: la consulta lleva el código de un solo uso."""

    return Handler


@dataclass(frozen=True)
class ManifestServer:
    url: str
    """Lo que hay que abrir en el navegador."""
    _waiting: _Waiting

    def wait(self, timeout: float) -> str:
        if not self._waiting.received.wait(timeout):
            raise GitHubError(
                "no llegó la respuesta de GitHub a tiempo. Volvé a correr `fragua app create`"
            )
        code = self._waiting.code
        if code is None:  # no pasa: el aviso se da después de guardar el código
            raise GitHubError("GitHub no devolvió un código")
        return code

    @property
    def rejected(self) -> int:
        return self._waiting.rejected


@contextmanager
def manifest_server(name: str, organization: str | None = None) -> Generator[ManifestServer]:
    state = secrets.token_urlsafe(32)
    waiting = _Waiting(state, "")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(waiting))
    local = f"http://127.0.0.1:{server.server_address[1]}"
    document = manifest.build(name, f"{local}/callback")
    waiting.page = manifest.start_page(document, manifest.creation_url(state, organization))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ManifestServer(f"{local}/", waiting)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class _Owner(BaseModel):
    login: str


class _Conversion(BaseModel):
    id: int
    slug: str
    client_id: str
    html_url: str
    owner: _Owner
    pem: SecretStr


def exchange(client: httpx.Client, code: str) -> AppCredentials:
    """Cambia el código de un solo uso por las credenciales. GitHub no pide token para esto."""
    if _CODE.fullmatch(code) is None:
        raise GitHubError("GitHub devolvió un código inesperado")
    try:
        response = client.post(f"{API}/app-manifests/{code}/conversions", headers=api_headers())
    except httpx.HTTPError as exc:
        raise GitHubError(f"no se pudo consultar GitHub: {type(exc).__name__}") from exc
    if response.status_code == HTTPStatus.NOT_FOUND:
        raise GitHubError(
            "GitHub no reconoció el código: venció (dura una hora) o ya se usó. "
            "Volvé a correr `fragua app create`"
        )
    if response.status_code != HTTPStatus.CREATED:
        raise GitHubError(f"GitHub respondió {response.status_code} al crear la App")
    try:
        data = _Conversion.model_validate_json(response.content)
    except ValidationError as exc:
        raise GitHubError("GitHub devolvió una respuesta inesperada al crear la App") from exc
    return AppCredentials(
        id=data.id,
        slug=data.slug,
        client_id=data.client_id,
        owner=data.owner.login,
        html_url=data.html_url,
        pem=data.pem,
    )
