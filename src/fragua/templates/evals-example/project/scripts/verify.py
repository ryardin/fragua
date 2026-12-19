"""Verificación del proyecto: importa todo y comprueba lo que ya funcionaba."""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pedidos
import precios
import stock
import textos

assert precios.precio_unitario(100, 1) == 100
assert precios.precio_unitario(100, 20) == 90
assert stock.disponible(5, 2) == 3
assert stock.alcanza(5, 2)
assert stock.faltantes({"mate": 1, "yerba": 9}, 5) == ["mate"]
assert pedidos.paginas(4, 2) == 2
assert pedidos.cancelable("pendiente")
assert pedidos.vencido(date(2026, 1, 1), date(2026, 2, 1), 3)
assert textos.slug("Mate Grande") == "mate-grande"
assert textos.iniciales("Ana Paz") == "AP"
