import getpass
import json
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from typer.testing import CliRunner

from fragua.app import manifest
from fragua.app.create import exchange, manifest_server
from fragua.app.credentials import FILE, AppCredentials, load, save
from fragua.app.protection import Protection, describe, read_protection
from fragua.app.tokens import GitHubApp, Installation
from fragua.cli import main as cli
from fragua.errors import FraguaError
from fragua.github import GitHubError
from fragua.home import Home
from fragua.obs.redact import redact_text
from tests.fakes import FakeClock

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
).decode()
TOKEN = "ghs_1234_eyJhbGciOiJ.eyJzdWIiOiJ0ZXN0.firmadeprueba"
APP_URL = "https://github.com/apps/fragua-prueba"


def credentials() -> AppCredentials:
    return AppCredentials(
        id=42,
        slug="fragua-prueba",
        client_id="Iv1.prueba",
        owner="ana",
        html_url=APP_URL,
        pem=SecretStr(PEM),
    )


def conversion() -> dict[str, object]:
    return {
        "id": 42,
        "slug": "fragua-prueba",
        "client_id": "Iv1.prueba",
        "client_secret": "secreto-que-no-se-guarda",
        "webhook_secret": None,
        "html_url": APP_URL,
        "owner": {"login": "ana", "type": "User"},
        "pem": PEM,
        "permissions": manifest.PERMISSIONS,
    }


def installation(permissions: dict[str, str] | None = None) -> dict[str, object]:
    return {
        "id": 7,
        "account": {"login": "org"},
        "permissions": manifest.PERMISSIONS if permissions is None else permissions,
    }


type Reply = httpx.Response | Callable[[httpx.Request], httpx.Response]


@dataclass
class FakeApi:
    """GitHub simulado: una respuesta por método y ruta, y registro de lo pedido."""

    routes: dict[tuple[str, str], Reply] = field(default_factory=dict[tuple[str, str], Reply])
    seen: list[httpx.Request] = field(default_factory=list[httpx.Request])

    def on(self, method: str, path: str, reply: Reply) -> None:
        self.routes[(method, path.lower())] = reply

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        # Como GitHub, no distingue mayúsculas en owner/repo.
        reply = self.routes.get((request.method, request.url.path.lower()))
        if reply is None:
            return httpx.Response(404, json={"message": "Not Found"})
        return reply(request) if callable(reply) else reply

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def calls(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.seen]


def ready_api(**extra: Reply) -> FakeApi:
    api = FakeApi()
    api.on("GET", "/repos/org/tienda/installation", httpx.Response(200, json=installation()))
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    api.on(
        "POST",
        "/app/installations/7/access_tokens",
        httpx.Response(201, json={"token": TOKEN, "expires_at": expires}),
    )
    api.on("DELETE", "/installation/token", httpx.Response(204))
    for key, reply in extra.items():
        method, path = key.split(" ", 1)
        api.on(method, path, reply)
    return api


# Manifiesto


@pytest.mark.scenario("APP-002-S1")
def test_manifest_asks_only_for_what_fragua_uses() -> None:
    document = manifest.build("Fragua", "http://127.0.0.1:5000/callback")
    permissions = document["default_permissions"]
    assert isinstance(permissions, dict)
    assert "workflows" not in permissions
    assert "administration" not in permissions
    assert permissions == {
        "contents": "write",
        "pull_requests": "write",
        "issues": "write",
        "checks": "write",
        "actions": "read",
        "statuses": "read",
        "metadata": "read",
    }
    assert document["hook_attributes"] == {"url": manifest.HOMEPAGE, "active": False}
    assert document["default_events"] == []
    assert document["public"] is False
    assert document["redirect_url"] == "http://127.0.0.1:5000/callback"


def test_creation_page_for_a_person_or_an_organization() -> None:
    assert manifest.creation_url("abc") == "https://github.com/settings/apps/new?state=abc"
    assert (
        manifest.creation_url("a b", "mi-org")
        == "https://github.com/organizations/mi-org/settings/apps/new?state=a+b"
    )
    for wrong in ("", "mi org", "../x", "-org", "a" * 40):
        with pytest.raises(ValueError, match="organización"):
            manifest.creation_url("abc", wrong)
    for wrong in ("", " ", "a" * 35):
        with pytest.raises(ValueError, match="nombre"):
            manifest.build(wrong, "http://127.0.0.1/callback")


class _Form(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: dict[str, str] = {}
        self.action = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "form":
            self.action = values["action"]
        if tag == "input":
            self.inputs[values["name"]] = values["value"]


def read_form(page: str) -> _Form:
    form = _Form()
    form.feed(page)
    return form


def test_start_page_carries_the_manifest_intact() -> None:
    name = '"><script>alert(1)</script>'
    document = manifest.build(name, "http://127.0.0.1:1/callback")
    page = manifest.start_page(document, "https://github.com/settings/apps/new?state=a&b=<c>")
    assert "<script>alert" not in page
    form = read_form(page)
    assert json.loads(form.inputs["manifest"]) == document
    assert form.action == "https://github.com/settings/apps/new?state=a&b=<c>"


# Creación


def callback(server_url: str, **query: str) -> httpx.Response:
    return httpx.get(f"{server_url}callback", params=query)


def state_of(server_url: str) -> str:
    action = read_form(httpx.get(server_url).text).action
    found = re.search(r"state=([^&]+)", action)
    assert found is not None
    return found[1]


@pytest.mark.scenario("APP-001-S2")
def test_server_accepts_only_its_own_state_once() -> None:
    with manifest_server("Fragua prueba", "mi-org") as server:
        assert server.url.startswith("http://127.0.0.1:")
        page = httpx.get(server.url).text
        assert "https://github.com/organizations/mi-org/settings/apps/new?state=" in page
        state = state_of(server.url)
        assert len(state) >= 40

        assert callback(server.url, code="abc", state="otro").status_code == 400
        assert callback(server.url, code="abc").status_code == 400
        assert callback(server.url, code="a/b", state=state).status_code == 400
        assert server.rejected == 3
        with pytest.raises(GitHubError, match="a tiempo"):
            server.wait(0.01)

        assert callback(server.url, code="codigo-1", state=state).status_code == 200
        assert callback(server.url, code="codigo-2", state=state).status_code == 400
        assert server.wait(1) == "codigo-1"
        assert httpx.get(f"{server.url}otra").status_code == 404


@pytest.mark.scenario("APP-001-S1")
def test_exchange_turns_the_code_into_credentials() -> None:
    api = FakeApi()
    api.on("POST", "/app-manifests/codigo/conversions", httpx.Response(201, json=conversion()))
    found = exchange(api.client(), "codigo")
    assert found == credentials()
    assert "authorization" not in api.seen[0].headers
    assert found.install_url == f"{APP_URL}/installations/new"


@pytest.mark.parametrize(
    ("code", "response", "message"),
    [
        ("codigo", httpx.Response(404), "venció"),
        ("codigo", httpx.Response(500), "500"),
        ("codigo", httpx.Response(201, json={"id": 1}), "inesperada"),
        ("../app", httpx.Response(201, json=conversion()), "inesperado"),
    ],
)
def test_exchange_errors(code: str, response: httpx.Response, message: str) -> None:
    api = FakeApi()
    api.on("POST", "/app-manifests/codigo/conversions", response)
    with pytest.raises(GitHubError, match=message):
        exchange(api.client(), code)


def browser_that_confirms(code: str = "codigo") -> Callable[[str], bool]:
    """Hace lo que haría el usuario: abre la página y GitHub vuelve con el código."""

    def open_page(url: str) -> bool:
        assert callback(url, code=code, state=state_of(url)).status_code == 200
        return True

    return open_page


@pytest.mark.scenario("APP-001-S1")
@pytest.mark.scenario("APP-003-S1")
def test_create_saves_the_app_for_this_user_only(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeApi()
    api.on("POST", "/app-manifests/codigo/conversions", httpx.Response(201, json=conversion()))
    monkeypatch.setattr(cli.webbrowser, "open", browser_that_confirms())
    monkeypatch.setattr(cli, "_http", api.client)

    result = CliRunner().invoke(cli.app, ["app", "create"])
    assert result.exit_code == 0, result.output
    assert "App fragua-prueba creada en la cuenta ana" in result.output
    assert f"{APP_URL}/installations/new" in result.output
    assert "PRIVATE KEY" not in result.output
    assert load(home.secrets) == credentials()
    saved = json.loads((home.secrets / FILE).read_text(encoding="utf-8"))
    assert "client_secret" not in saved
    assert "webhook_secret" not in saved
    assert PEM not in repr(credentials())
    assert_only_user_can_read(home.secrets)

    result = CliRunner().invoke(cli.app, ["app", "create"])
    assert result.exit_code != 0
    assert "--replace" in f"{result.output}{result.exception}"


def assert_only_user_can_read(folder: Path) -> None:
    if sys.platform != "win32":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE((folder / FILE).stat().st_mode) == 0o600
        return
    user = getpass.getuser().lower()
    for path, inherited in ((folder, False), (folder / FILE, True)):
        listing = subprocess.run(
            ["icacls", str(path)], capture_output=True, text=True, check=True
        ).stdout
        entries = re.findall(r"(\S+):\((?:[A-Z]+\)\()*[A-Z]+\)", listing.replace(str(path), ""))
        assert [entry.lower().rsplit("\\", 1)[-1] for entry in entries] == [user], listing
        assert ("(I)" in listing) is inherited, listing


def test_replace_keeps_a_note_about_the_old_app(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    save(home.secrets, credentials().model_copy(update={"slug": "vieja"}))
    api = FakeApi()
    api.on("POST", "/app-manifests/codigo/conversions", httpx.Response(201, json=conversion()))
    monkeypatch.setattr(cli.webbrowser, "open", browser_that_confirms())
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["app", "create", "--replace", "--name", "Mía"])
    assert result.exit_code == 0, result.output
    assert "La App anterior, vieja, sigue en GitHub" in result.output
    assert load(home.secrets) == credentials()


def test_invalid_organization_is_explained(home: Home) -> None:
    result = CliRunner().invoke(cli.app, ["app", "create", "--org", "mi org"])
    assert result.exit_code != 0
    assert "organización" in f"{result.output}{result.exception}"


def test_damaged_credentials_are_explained(home: Home) -> None:
    home.secrets.mkdir(parents=True)
    (home.secrets / FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(FraguaError, match="dañado"):
        load(home.secrets)
    assert load(home.secrets.parent / "otra") is None


def test_show_checks_the_key(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert result.exit_code != 0
    assert "fragua app create" in f"{result.output}{result.exception}"

    save(home.secrets, credentials())
    api = FakeApi()
    api.on("GET", "/app", httpx.Response(200, json=conversion()))
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert result.exit_code == 0, result.output
    assert "GitHub acepta su clave" in result.output
    assert "renombró" not in result.output
    assert api.seen[-1].headers["authorization"].startswith("Bearer eyJ")

    api.on("GET", "/app", httpx.Response(401))
    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert result.exit_code != 0
    assert "--replace" in f"{result.output}{result.exception}"


def test_show_follows_a_rename_made_in_github(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    save(home.secrets, credentials())
    renamed = {
        **conversion(),
        "slug": "fragua-de-ana",
        "html_url": "https://github.com/apps/fragua-de-ana",
    }
    api = FakeApi()
    api.on("GET", "/app", httpx.Response(200, json=renamed))
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert result.exit_code == 0, result.output
    assert "antes era fragua-prueba" in result.output
    assert "https://github.com/apps/fragua-de-ana/installations/new" in result.output
    updated = load(home.secrets)
    assert updated is not None
    assert updated.slug == "fragua-de-ana"
    assert updated.pem == credentials().pem
    assert_only_user_can_read(home.secrets)

    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert "renombró" not in result.output


def test_show_rejects_data_of_another_app(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    save(home.secrets, credentials())
    api = FakeApi()
    api.on("GET", "/app", httpx.Response(200, json={**conversion(), "id": 99}))
    monkeypatch.setattr(cli, "_http", api.client)
    result = CliRunner().invoke(cli.app, ["app", "show"])
    assert result.exit_code != 0
    assert "otra App" in f"{result.output}{result.exception}"
    assert load(home.secrets) == credentials()


# Tokens


def test_app_jwt_is_short_and_signed_with_the_key() -> None:
    clock = FakeClock()
    token = GitHubApp(FakeApi().client(), credentials(), clock).app_jwt()
    claims = jwt.decode(
        token, KEY.public_key(), algorithms=["RS256"], options={"verify_exp": False}
    )
    assert claims["iss"] == "Iv1.prueba"
    assert claims["iat"] < clock.now.timestamp()
    assert claims["exp"] > clock.now.timestamp()
    assert claims["exp"] - claims["iat"] <= 600


def test_invalid_key_is_explained() -> None:
    wrong = credentials().model_copy(update={"pem": SecretStr("no es una clave")})
    with pytest.raises(GitHubError, match="--replace"):
        GitHubApp(FakeApi().client(), wrong).app_jwt()


def test_run_token_is_limited_to_the_repo_and_revoked() -> None:
    api = ready_api()
    github = GitHubApp(api.client(), credentials())
    with github.run_token("org/tienda") as token:
        assert token.token.get_secret_value() == TOKEN
    assert api.calls() == [
        "GET /repos/org/tienda/installation",
        "POST /app/installations/7/access_tokens",
        "DELETE /installation/token",
    ]
    assert api.seen[0].headers["authorization"].startswith("Bearer eyJ")
    assert json.loads(api.seen[1].content) == {
        "repositories": ["tienda"],
        "permissions": manifest.PERMISSIONS,
    }
    assert api.seen[2].headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in repr(token)


@pytest.mark.scenario("SBX-002-S1")
def test_run_token_is_revoked_when_the_run_fails() -> None:
    api = ready_api()
    github = GitHubApp(api.client(), credentials())
    with pytest.raises(RuntimeError, match="falló"), github.run_token("org/tienda"):
        raise RuntimeError("falló")
    assert api.calls()[-1] == "DELETE /installation/token"

    api.on("DELETE", "/installation/token", httpx.Response(500))
    with pytest.raises(RuntimeError, match="falló") as caught, github.run_token("org/tienda"):
        raise RuntimeError("falló")
    assert any("no se pudo revocar" in note for note in caught.value.__notes__)

    with pytest.raises(GitHubError, match="500"), github.run_token("org/tienda"):
        pass


def test_expired_token_counts_as_revoked() -> None:
    api = ready_api(**{"DELETE /installation/token": httpx.Response(401)})
    with GitHubApp(api.client(), credentials()).run_token("org/tienda"):
        pass


def test_run_token_needs_the_app_installed_with_its_permissions() -> None:
    api = FakeApi()
    github = GitHubApp(api.client(), credentials())
    with pytest.raises(GitHubError, match="installations/new"), github.run_token("org/tienda"):
        pass

    reduced = installation({**manifest.PERMISSIONS, "contents": "read"})
    api.on("GET", "/repos/org/tienda/installation", httpx.Response(200, json=reduced))
    with (
        pytest.raises(GitHubError, match=r"contenido \(escritura\)"),
        github.run_token("org/tienda"),
    ):
        pass
    assert "POST /app/installations/7/access_tokens" not in api.calls()


def test_missing_permissions() -> None:
    def missing(permissions: dict[str, str]) -> dict[str, str]:
        return Installation.model_validate(installation(permissions)).missing_permissions()

    assert missing(manifest.PERMISSIONS) == {}
    assert missing({**manifest.PERMISSIONS, "workflows": "write"}) == {}
    assert missing({**manifest.PERMISSIONS, "actions": "write"}) == {}
    assert missing({**manifest.PERMISSIONS, "issues": "read"}) == {"issues": "write"}
    without = dict(manifest.PERMISSIONS)
    del without["checks"]
    assert missing(without) == {"checks": "write"}


@pytest.mark.parametrize(
    ("status", "message"), [(401, "--replace"), (403, "permisos"), (422, "permisos"), (502, "502")]
)
def test_token_errors_are_explained(status: int, message: str) -> None:
    api = ready_api(
        **{"POST /app/installations/7/access_tokens": httpx.Response(status, text=TOKEN)}
    )
    github = GitHubApp(api.client(), credentials())
    with pytest.raises(GitHubError, match=message) as caught, github.run_token("org/tienda"):
        pass
    assert TOKEN not in str(caught.value)


def test_network_errors_are_explained() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sin red", request=request)

    api = FakeApi()
    api.on("GET", "/repos/org/tienda/installation", fail)
    with pytest.raises(GitHubError, match="ConnectError"):
        GitHubApp(api.client(), credentials()).installation("org/tienda")


@pytest.mark.scenario("APP-003-S1")
def test_traces_mask_app_secrets() -> None:
    text, found = redact_text(f"clave {PEM} token {TOKEN}")
    assert PEM not in text
    assert TOKEN not in text
    assert set(found) >= {"private_key", "github_token"}


# Protección de la rama


def protection_api(protected: bool, rules: list[dict[str, object]]) -> FakeApi:
    api = FakeApi()
    api.on(
        "GET", "/repos/org/tienda/branches/main", httpx.Response(200, json={"protected": protected})
    )
    api.on("GET", "/repos/org/tienda/rules/branches/main", httpx.Response(200, json=rules))
    return api


def read(protected: bool, *rules: dict[str, object]) -> Protection:
    return read_protection(
        protection_api(protected, list(rules)).client(), TOKEN, "org/tienda", "main"
    )


def pull_request(approvals: int, dismiss: bool) -> dict[str, object]:
    return {
        "type": "pull_request",
        "parameters": {
            "required_approving_review_count": approvals,
            "dismiss_stale_reviews_on_push": dismiss,
        },
    }


CHECKS: dict[str, object] = {"type": "required_status_checks", "parameters": {}}


@pytest.mark.scenario("MRG-004-S1")
def test_missing_protections_are_listed() -> None:
    unprotected = read(False)
    assert not unprotected.protected
    assert unprotected.missing() == (
        "exigir que la CI pase antes de integrar",
        "exigir la aprobación de una persona",
    )
    lines = describe(unprotected, "main")
    assert "A la rama main le falta" in lines[0]
    assert "nunca va a integrar sin aprobación" in lines[1]

    stale = read(True, CHECKS, pull_request(1, dismiss=False))
    assert stale.missing() == ("descartar las aprobaciones cuando cambia el código del PR",)

    complete = read(True, CHECKS, pull_request(2, dismiss=True), {"type": "merge_queue"})
    assert complete.missing() == ()
    assert complete.merge_queue
    assert describe(complete, "main") == (
        "La rama main usa merge queue: Fragua va a integrar por ahí.",
        "La rama main exige la CI, una aprobación y descarta las viejas.",
    )

    zero = read(True, CHECKS, pull_request(0, dismiss=True))
    assert "exigir la aprobación de una persona" in zero.missing()


def test_classic_protection_is_not_guessed() -> None:
    classic = read(True)
    assert classic.classic_only
    assert classic.missing() == ()
    assert "protección clásica" in describe(classic, "main")[0]
    assert not read(True, CHECKS).classic_only


def test_branch_names_are_escaped_and_errors_explained() -> None:
    api = FakeApi()
    with pytest.raises(GitHubError, match="404"):
        read_protection(api.client(), None, "org/tienda", "feature/x")
    assert api.seen[0].url.raw_path == b"/repos/org/tienda/branches/feature%2Fx"

    api = protection_api(True, [])
    api.on("GET", "/repos/org/tienda/rules/branches/main", httpx.Response(200, json={}))
    with pytest.raises(GitHubError, match="inesperada"):
        read_protection(api.client(), TOKEN, "org/tienda", "main")
