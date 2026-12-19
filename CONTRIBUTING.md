# Desarrollo de Fragua

Requiere Python 3.13, git y [uv](https://docs.astral.sh/uv/). Los tests del sandbox necesitan Docker en ejecución; sin él se saltean.

```sh
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run pyright
uv run pytest --cov
```

`mutmut` no funciona en Windows: se instala solo en Linux y macOS.

Los ids de `@pytest.mark.scenario("CFG-001-S1")` identifican el comportamiento que cubre cada test. No se reutilizan.
