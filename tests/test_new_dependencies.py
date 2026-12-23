"""Dependencias nuevas: se marcan como riesgo y se consultan en OSV."""

import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from fragua import controls
from fragua.controls import NEW_DEPENDENCIES, Finding, Verdict
from fragua.errors import FraguaError
from fragua.osv import URL, Package, lookup
from tests.test_controls import trees

PENDING = (
    "Todavía no se revisan nombres parecidos a paquetes conocidos, antigüedad, mantenedores "
    "ni licencia"
)


class Recorder:
    """Una consulta a OSV que responde lo indicado y anota lo que se le preguntó."""

    def __init__(self, answers: dict[str, tuple[str, ...]] | None = None) -> None:
        self.answers = answers or {}
        self.asked: list[Package] = []

    def __call__(self, packages: Sequence[Package]) -> list[tuple[str, ...]]:
        self.asked += packages
        return [self.answers.get(p.name, ()) for p in packages]


def found(tmp_path: Path, before: str, after: str, lookup: object) -> Finding:
    repo, base, tree = trees(tmp_path, {"requirements.txt": before}, {"requirements.txt": after})
    return controls.new_dependencies(repo, base, tree, lookup)  # pyright: ignore[reportArgumentType]


def test_without_new_dependencies_it_passes(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"requirements.txt": "a==1\n"}, {"app.py": "x = 1\n"})
    assert controls.new_dependencies(repo, base, tree, Recorder()) == Finding(
        NEW_DEPENDENCIES, Verdict.PASSED, "No agrega ni actualiza dependencias"
    )


@pytest.mark.scenario("SUP-003-S1")
def test_every_new_or_updated_dependency_is_a_risk(tmp_path: Path) -> None:
    asked = Recorder()
    result = found(tmp_path, "requests==2.31.0\n", "requests==2.32.0\nhttpx==0.27.0\n", asked)
    assert result == Finding(
        NEW_DEPENDENCIES,
        Verdict.RISK,
        "Agrega o actualiza 2 dependencias (new-dependency): revisá que sean las correctas",
        (
            "`httpx` 0.27.0: sin vulnerabilidades conocidas en OSV",
            "`requests` 2.32.0: sin vulnerabilidades conocidas en OSV",
            PENDING,
        ),
    )
    assert asked.asked == [
        Package("PyPI", "httpx", "0.27.0"),
        Package("PyPI", "requests", "2.32.0"),
    ]


def test_a_known_vulnerability_fails(tmp_path: Path) -> None:
    ids = tuple(f"GHSA-{n}" for n in range(7))
    result = found(tmp_path, "\n", "viejo==1.0\n", Recorder({"viejo": ids}))
    assert result.verdict is Verdict.FAILED
    assert result.title == (
        "Agrega o actualiza 1 dependencia (new-dependency): 1 tiene vulnerabilidades conocidas. "
        "Elegí una versión sin ellas"
    )
    assert result.details[0] == (
        "`viejo` 1.0: 7 vulnerabilidades conocidas (GHSA-0, GHSA-1, GHSA-2, GHSA-3, GHSA-4 y más)"
    )


def test_one_vulnerability_is_named_in_singular(tmp_path: Path) -> None:
    result = found(tmp_path, "\n", "viejo==1.0\n", Recorder({"viejo": ("PYSEC-1",)}))
    assert result.details[0] == "`viejo` 1.0: 1 vulnerabilidad conocida (PYSEC-1)"


@pytest.mark.parametrize("wanted", [">=2", "~=2.1", "2.*", "@ git+https://x/y.git"])
def test_what_is_not_an_exact_version_is_not_looked_up(tmp_path: Path, wanted: str) -> None:
    asked = Recorder()
    result = found(tmp_path, "\n", f"paquete {wanted}\n", asked)
    assert asked.asked == []
    assert "no se consulta en OSV" in result.details[0]
    assert result.verdict is Verdict.RISK


def test_node_packages_are_looked_up_in_npm(tmp_path: Path) -> None:
    repo, base, tree = trees(
        tmp_path,
        {"package.json": json.dumps({"dependencies": {}})},
        {"package.json": json.dumps({"dependencies": {"@scope/x": "1.2.3"}})},
    )
    asked = Recorder()
    controls.new_dependencies(repo, base, tree, asked)
    assert asked.asked == [Package("npm", "@scope/x", "1.2.3")]


@pytest.mark.parametrize(
    ("lookup", "problem"),
    [(None, "No se consultó OSV"), ("falla", "No se pudo consultar OSV: OSV respondió 503")],
)
def test_when_osv_cannot_be_asked_it_says_so(
    tmp_path: Path, lookup: str | None, problem: str
) -> None:
    def failing(packages: Sequence[Package]) -> list[tuple[str, ...]]:
        raise FraguaError("OSV respondió 503")

    result = found(tmp_path, "\n", "a==1.0\n", failing if lookup else None)
    assert result.verdict is Verdict.RISK
    assert result.details == ("`a` 1.0", problem, PENDING)


def test_unreadable_manifests_are_not_applicable(tmp_path: Path) -> None:
    repo, base, tree = trees(tmp_path, {"package.json": "{}"}, {"package.json": "{ roto"})
    result = controls.new_dependencies(repo, base, tree, Recorder())
    assert result.verdict is Verdict.NOT_APPLICABLE


# La consulta a OSV


def osv_client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler)


def test_osv_is_asked_in_one_batch() -> None:
    seen: list[object] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == URL
        seen.append(json.loads(request.content))
        vulns = [{"id": "GHSA-b"}, {"id": "GHSA-a"}, {"nada": 1}, "raro"]
        return httpx.Response(200, json={"results": [{"vulns": vulns}, {}]})

    packages = [Package("PyPI", "a", "1.0"), Package("npm", "b", "2.0")]
    assert lookup(packages, osv_client(httpx.MockTransport(answer))) == [
        ("GHSA-a", "GHSA-b"),
        (),
    ]
    assert seen == [
        {
            "queries": [
                {"package": {"ecosystem": "PyPI", "name": "a"}, "version": "1.0"},
                {"package": {"ecosystem": "npm", "name": "b"}, "version": "2.0"},
            ]
        }
    ]


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(503), "OSV respondió 503"),
        (httpx.Response(200, text="no es json"), "no se puede leer"),
        (httpx.Response(200, json={"results": []}), "no se puede leer"),
        (httpx.Response(200, json=[1]), "no se puede leer"),
    ],
)
def test_a_bad_answer_from_osv_is_an_error(response: httpx.Response, error: str) -> None:
    client = osv_client(httpx.MockTransport(lambda request: response))
    with pytest.raises(FraguaError, match=error):
        lookup([Package("PyPI", "a", "1.0")], client)


def test_without_network_osv_is_an_error() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sin red")

    with pytest.raises(FraguaError, match="no se pudo consultar OSV"):
        lookup([Package("PyPI", "a", "1.0")], osv_client(httpx.MockTransport(broken)))


def test_large_lists_are_asked_in_batches() -> None:
    sizes: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        queries = json.loads(request.content)["queries"]
        sizes.append(len(queries))
        return httpx.Response(200, json={"results": [{} for _ in queries]})

    packages = [Package("npm", f"p{n}", "1.0.0") for n in range(1500)]
    assert len(lookup(packages, osv_client(httpx.MockTransport(answer)))) == 1500
    assert sizes == [1000, 500]
