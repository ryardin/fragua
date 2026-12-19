"""Proxy que solo deja pasar a los destinos permitidos. Corre solo, en su propio contenedor.

Uso: `python egress_proxy.py <segundos de vida> <host:puerto>...`
Escribe en la salida una línea JSON por cada destino bloqueado. Solo usa la biblioteca estándar.
"""

import asyncio
import json
import sys
from collections.abc import Callable
from urllib.parse import urlsplit

PORT = 8080
READY = "listo"
_MAX_REPORTED = 100


def destination(request_line: str) -> tuple[str, str]:
    """`(método, host:puerto)` de la primera línea de un pedido al proxy."""
    method, target, _ = request_line.split(" ")
    if method != "CONNECT":
        url = urlsplit(target)
        target = f"{url.hostname}:{url.port or 80}"
    return method, target.lower()[:255]


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        # Solo termina este sentido: la respuesta puede estar todavía en camino.
        writer.write_eof()
    except OSError:
        writer.close()


class Proxy:
    def __init__(self, allowed: frozenset[str], report: Callable[[str], None]) -> None:
        self._allowed = allowed
        self._report = report
        self._reported: set[str] = set()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        remote: asyncio.StreamWriter | None = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            method, target = destination(head.split(b"\r\n", 1)[0].decode("latin-1"))
            if method != "CONNECT" or target not in self._allowed:
                self._block(target)
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            host, _, port = target.rpartition(":")
            remote_reader, remote = await asyncio.open_connection(host, int(port))
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await asyncio.gather(_copy(reader, remote), _copy(remote_reader, writer))
        except (OSError, ValueError, EOFError, asyncio.LimitOverrunError):
            pass
        finally:
            if remote:
                remote.close()
            writer.close()

    def _block(self, target: str) -> None:
        if target not in self._reported and len(self._reported) < _MAX_REPORTED:
            self._reported.add(target)
            self._report(target)


async def serve(lifetime: float, allowed: frozenset[str]) -> None:
    proxy = Proxy(allowed, lambda target: print(json.dumps({"blocked": target}), flush=True))
    server = await asyncio.start_server(proxy.handle, "0.0.0.0", PORT)  # noqa: S104
    print(READY, flush=True)
    async with server:
        await asyncio.sleep(lifetime)


if __name__ == "__main__":
    asyncio.run(serve(float(sys.argv[1]), frozenset(sys.argv[2:])))
