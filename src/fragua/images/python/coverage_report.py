"""Fragua: qué líneas son código en cada archivo y cuáles no corrieron con los tests.

Recibe las rutas relativas a la carpeta del repo e imprime una sola línea JSON:
`{"ruta": {"statements": [...], "missing": [...]}}`, o `null` si no se registró nada.
"""

import json
import os
import sys

sys.path.append("/opt/coverage")

import coverage

FOLDER = "/tmp/fragua-coverage"  # noqa: S108 - dentro del sandbox


def main(paths: list[str]) -> None:
    measured = coverage.Coverage(data_file=os.path.join(FOLDER, "data"), config_file=False)
    try:
        measured.combine(data_paths=[FOLDER], strict=True)
    except coverage.CoverageException:
        print(json.dumps(None))
        return
    measured.load()
    found: dict[str, dict[str, list[int]]] = {}
    for path in paths:
        try:
            _, statements, _, missing, _ = measured.analysis2(os.path.abspath(path))
        except Exception:  # noqa: BLE001, S112 - un archivo que no se puede analizar no se cuenta
            continue
        found[path] = {"statements": list(statements), "missing": list(missing)}
    print(json.dumps(found))


if __name__ == "__main__":
    main(sys.argv[1:])
