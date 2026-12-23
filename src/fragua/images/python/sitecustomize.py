"""Fragua: si se pide con COVERAGE_PROCESS_START, cada proceso de Python registra qué corre.

Solo está en el camino de Python (PYTHONPATH) mientras Fragua mide la cobertura de los tests.
"""

import os
import sys

if os.environ.get("COVERAGE_PROCESS_START"):
    # Al final: si el repo trae su propio coverage, se usa ese.
    sys.path.append("/opt/coverage")
    try:
        import coverage
    except ImportError:
        pass
    else:
        coverage.process_startup()
