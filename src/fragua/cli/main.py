"""CLI `fragua`."""

import io
import os
import re
import secrets
import sys
import tempfile
import time
import uuid
import webbrowser
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from enum import StrEnum
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Final, cast
from zoneinfo import ZoneInfo

import httpx
import typer

from fragua import osv
from fragua.app.checks import CheckClient, CiWait
from fragua.app.create import exchange, manifest_server
from fragua.app.credentials import AppCredentials
from fragua.app.credentials import load as load_credentials
from fragua.app.credentials import save as save_credentials
from fragua.app.issues import IssueClient
from fragua.app.protection import describe as describe_protection
from fragua.app.protection import read_protection
from fragua.app.pulls import PullClient, PullState, RepoWriter
from fragua.app.tokens import GitHubApp, TokenCache, describe_permissions
from fragua.budget.entries import JsonlBudgetLedger
from fragua.budget.guard import BudgetExceeded, BudgetGuard, WarningLog
from fragua.budget.policy import LEVEL_NAMES, Action, Scope, evaluate
from fragua.cli import spanish
from fragua.clock import utc_now
from fragua.coder.agent import Coder, NewTests, Status, Task
from fragua.coder.propose import Project, check, propose
from fragua.coder.verify import Verification
from fragua.config.edit import edit_config, require_config, use_model
from fragua.config.loader import (
    REPOS,
    ROUTING,
    DirectoryTree,
    FraguaConfig,
    PinnedConfig,
    UnregisteredRepo,
    load_candidate,
    load_pinned,
    load_tree,
    resolve_candidate,
    resolve_tag,
)
from fragua.config.models import Mode, RepoEntry, RoutingRulesFile, ToolName
from fragua.connect import RepoSource, discard, prepare, register, update_source
from fragua.controls import Finding, review
from fragua.errors import FraguaError
from fragua.evals.agents import REFERENCE, load_agents
from fragua.evals.datasets import GoldenCase, SeededBugCase, load_dataset
from fragua.evals.gate import compare, require_gate, revoke_gate, save_gate
from fragua.evals.golden import HostCommandRunner
from fragua.evals.measure import (
    CaseResult,
    CoderRunner,
    MeasureBudget,
    Store,
    Subject,
    fingerprint,
    measure,
    pending,
    with_measured_repos,
)
from fragua.evals.measure import to_markdown as measurement_markdown
from fragua.evals.report import load_report, run_evals, save_report, to_markdown
from fragua.evals.review_measure import (
    ReviewerRunner,
    ReviewResult,
    ReviewStore,
    ReviewSubject,
    measurable,
    measure_reviews,
    pending_reviews,
    review_markdown,
)
from fragua.github import (
    TOKEN_VARIABLE,
    GitHubError,
    HttpGitHub,
    Issue,
    clone_url,
    git_credentials,
    parse_issue,
    parse_repo_name,
)
from fragua.gitio import GitError, git, remove_tree
from fragua.home import default_home
from fragua.llm.claude import NAME as ANTHROPIC
from fragua.llm.compatible import LOCAL
from fragua.llm.providers import build_providers, check_role, endpoints
from fragua.llm.router import ModelRouter, route_for
from fragua.merge import has_news
from fragua.modes.drill import DrillLog, overdue_notice, run_drill
from fragua.modes.guard import ConfigModeStore, FileArtifactStore, WriteGuard
from fragua.modes.kill_switch import ConfigFlag, KillSwitch, LocalOverride
from fragua.obs.events import TraceEvent
from fragua.obs.trace import JsonlTraceSink, RunContext, TraceSink, read_traces
from fragua.proposals import (
    Proposal,
    Saved,
    SavedProposal,
    applied,
    printable,
    render,
    save,
    saved_proposal,
    saved_proposals,
)
from fragua.review import Change, Review, Reviewer, read_only
from fragua.run import GitHubWriter, Job, Runner, Taker
from fragua.sandbox import (
    Limits,
    SandboxError,
    cannot_launch,
    check_docker,
    ensure_image,
    open_sandbox,
    sweep,
)
from fragua.scaffold import create_config, create_example_dataset
from fragua.stacks import PROFILES, RUNTIME, Detection, profile
from fragua.state.store import Item, WorkState
from fragua.tidy import Tidy, describe
from fragua.work import Coding, NoBudget, Retry, Solution, tree_of
from fragua.workspace import open_workspace

spanish.apply()

_OWN_COMMAND = re.compile(r"(?:^|\s)fragua(?:\.exe)?\s+[a-z]")
# Respuestas de quien cree que le preguntan si confirma.
_CONFIRMATIONS: Final = frozenset({"y", "yes", "s", "si", "sí", "n", "no", "ok", "dale"})

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False, help="Fragua")
config_app = typer.Typer(no_args_is_help=True, help="Configuración versionada")
mode_app = typer.Typer(no_args_is_help=True, help="Modos y kill switch")
budget_app = typer.Typer(no_args_is_help=True, help="Presupuesto")
evals_app = typer.Typer(no_args_is_help=True, help="Evals y gate de publicación")
app.add_typer(config_app, name="config")
model_app = typer.Typer(no_args_is_help=True, help="Modelos de IA")
app.add_typer(model_app, name="model")
app.add_typer(mode_app, name="mode")
app.add_typer(budget_app, name="budget")
app.add_typer(evals_app, name="evals")
github_app = typer.Typer(no_args_is_help=True, help="Tu GitHub App: con ella Fragua abre PRs")
app.add_typer(github_app, name="app")


def _show_version(wanted: bool) -> None:
    if wanted:
        typer.echo(f"fragua {version('fragua')}")
        raise typer.Exit


@app.callback()
def options(
    *,
    show_version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_show_version, is_eager=True, help="Muestra la versión y termina"
        ),
    ] = False,
) -> None:
    """Fragua"""


StateDir = Annotated[
    Path,
    typer.Option(
        envvar="FRAGUA_STATE_DIR",
        default_factory=lambda: default_home().state,
        show_default=False,
        help="Estado que comparten las instancias. Por defecto, ~/.fragua/state",
    ),
]
ConfigRepo = Annotated[
    Path,
    typer.Option(
        envvar="FRAGUA_CONFIG_REPO",
        default_factory=lambda: default_home().config,
        show_default=False,
        help="Carpeta de tu configuración. Por defecto, ~/.fragua/config",
    ),
]
ConfigRef = Annotated[
    str | None, typer.Option(help="Tag de la configuración; sin él, el último commit")
]
LiveBranch = Annotated[
    str, typer.Option(envvar="FRAGUA_CONFIG_BRANCH", help="Rama del kill switch")
]
Remote = Annotated[
    str | None,
    typer.Option(envvar="FRAGUA_CONFIG_REMOTE", help="Remoto del que leer el flag (ej. origin)"),
]
InstanceId = Annotated[
    str, typer.Option(envvar="FRAGUA_INSTANCE_ID", help="Nombre de esta instancia de Fragua")
]
Reports = Annotated[
    Path,
    typer.Option(
        default_factory=lambda: default_home().eval_reports,
        show_default=False,
        help="Carpeta de los reportes. Por defecto, ~/.fragua/eval-reports",
    ),
]


@dataclass(frozen=True)
class State:
    root: Path

    @property
    def override(self) -> LocalOverride:
        return LocalOverride(self.root / "kill_switch.json")

    @property
    def drills(self) -> DrillLog:
        return DrillLog(self.root / "drills.jsonl")


_DIFF_LINES = 200
_SLOW_REPLY = 30


def _warn(message: str) -> None:
    typer.echo(message, err=True)


def _switch(state: State, repo: Path, branch: str, remote: str | None) -> KillSwitch:
    return KillSwitch([state.override, ConfigFlag(repo, branch, remote)])


@app.command("init")
def init(
    target: Annotated[
        Path,
        typer.Argument(
            default_factory=lambda: default_home().config,
            show_default=False,
            help="Carpeta nueva. Por defecto, ~/.fragua/config",
        ),
    ],
) -> None:
    """Crea tu configuración: repos, límites de gasto, modelos y modos."""
    create_config(target)
    typer.echo(f"Configuración creada en {target}.")
    typer.echo("Los límites de gasto son de ejemplo: revisalos antes de usarlos.")


def _announce_build() -> None:
    typer.echo("Armando el sandbox. Solo pasa la primera vez y puede tardar unos minutos…")


@app.command("doctor")
def doctor() -> None:
    """Comprueba que esta máquina tenga lo necesario para correr el código de tus repos."""
    try:
        check_docker()
    except FraguaError as exc:
        typer.echo(f"FALTA Docker: {exc}")
        raise typer.Exit(1) from exc
    typer.echo("OK    Docker")
    image = ensure_image(RUNTIME, _announce_build)
    with open_sandbox(image) as sandbox:
        result = sandbox.run("ls /sys/class/net", 30)
    if result.exit_code != 0 or result.output.split() != ["lo"]:
        typer.echo(f"FALLA Sandbox: no quedó aislado de la red: {result.output.strip()}")
        raise typer.Exit(1)
    typer.echo("OK    Sandbox: funciona y no tiene acceso a la red")


def _choose(
    detections: tuple[Detection, ...], stack: str | None, command: str | None, yes: bool
) -> tuple[str, str]:
    """Combina lo detectado con lo que pidió el usuario; pregunta solo lo que falta."""
    if stack is not None:
        stack = profile(stack.lower()).name
    matching = [d for d in detections if stack is None or d.stack == stack]
    if stack is None:
        if not matching:
            raise FraguaError(
                f"no se reconoció el stack. Hay perfiles para: {', '.join(PROFILES)}. "
                "Si es uno de ellos, indicalo con --stack"
            )
        if len(matching) > 1:
            names = " y ".join(d.stack for d in matching)
            raise FraguaError(f"el repo usa {names}: elegí uno con --stack")
        stack = matching[0].stack
    detected = matching[0] if matching else None
    if command is None and detected and detected.test_command:
        typer.echo(f"Stack: {stack}. Tests: `{detected.test_command}` ({detected.reason}).")
        command = detected.test_command
        if not yes:
            command = typer.prompt("Enter para usarlo, o escribí otro comando", default=command)
    elif command is None:
        reason = detected.reason if detected else "no se detectó cómo se prueba"
        if yes:
            raise FraguaError(f"{reason}. Indicá el comando con --test-command")
        typer.echo(f"Stack: {stack}. {reason}.")
        command = typer.prompt("Comando para correr los tests")
    command = (command or "").strip()
    if not command:
        raise FraguaError("el comando de tests no puede estar vacío")
    if command.lower() in _CONFIRMATIONS:
        raise FraguaError(
            f"`{command}` no es un comando de tests. Conectalo de nuevo y, si lo detectado "
            "está bien, apretá Enter; si no, escribí el comando, por ejemplo `make test`"
        )
    if _OWN_COMMAND.search(command):
        # Pasa al pegar varias líneas juntas: la siguiente se toma como respuesta.
        raise FraguaError(
            f"`{command}` es un comando de Fragua, no el que corre los tests del repo. "
            "Conectalo de nuevo y, si lo detectado está bien, apretá Enter"
        )
    return stack, command


@app.command("connect")
def connect_repo(
    repo: Annotated[str, typer.Argument(help="owner/repo, o su dirección en GitHub")],
    stack: Annotated[
        str | None, typer.Option(help=f"Si no se detecta bien: {', '.join(PROFILES)}")
    ] = None,
    test_command: Annotated[str | None, typer.Option(help="Comando para correr los tests")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Aceptar lo detectado sin preguntar")] = False,
    allow: Annotated[
        list[str] | None,
        typer.Option(help="Sumar un usuario de GitHub que puede marcar issues; repetible"),
    ] = None,
) -> None:
    """Conecta un repo de GitHub, solo para lectura."""
    home = default_home()
    require_config(home.config)
    name = parse_repo_name(repo)
    token = os.environ.get(TOKEN_VARIABLE) or None
    typer.echo(f"Bajando una copia de {name}…")
    with httpx.Client(timeout=30) as client:
        candidate = prepare(
            name, home, HttpGitHub(client, token), RepoSource(clone_url, git_credentials(token))
        )
    try:
        chosen = _choose(candidate.detections, stack, test_command, yes)
        entry = register(home, candidate.info, *chosen, _logins(allow or []))
    except BaseException:
        discard(home, candidate)
        raise
    typer.echo(f"{entry.name} conectado en modo {entry.mode}. No se modificó nada en GitHub.")
    typer.echo(f"  Rama base: {entry.base_branch}")
    typer.echo(f"  Tests: {entry.test_command}")
    typer.echo(f"  Copia del código: {candidate.path}")
    if entry.allowed_users:
        typer.echo(f"  Pueden marcar issues para Fragua: {', '.join(entry.allowed_users)}")
    else:
        typer.echo(
            "  Nadie puede marcar issues para Fragua todavía. Para habilitarte: "
            f"fragua connect {entry.name} --allow tu-usuario"
        )
    _report_app(load_credentials(default_home().secrets), entry.name, entry.base_branch)
    typer.echo("Para comprobar si tu máquina puede correr sus tests: fragua doctor")


def _logins(values: list[str]) -> tuple[str, ...]:
    logins = tuple(value.strip().removeprefix("@") for value in values)
    for login in logins:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login):
            raise FraguaError(f"`{login}` no es un usuario de GitHub")
    return logins


def _http() -> httpx.Client:
    return httpx.Client(timeout=30)


def _report_app(credentials: AppCredentials | None, repo: str, branch: str) -> None:
    """Si la App puede trabajar en el repo y qué protecciones le faltan a la rama base."""
    if credentials is None:
        typer.echo("Para que Fragua abra PRs en este repo, creá tu App: fragua app create")
        return
    try:
        with _http() as client:
            github = GitHubApp(client, credentials)
            installation = github.installation(repo)
            if installation is None:
                typer.echo(
                    f"La App {credentials.slug} no está instalada en {repo}. Para que Fragua "
                    f"abra PRs ahí, instalala: {credentials.install_url}"
                )
                return
            if missing := installation.missing_permissions():
                typer.echo(
                    f"A la App {credentials.slug} le faltan permisos en {repo}: "
                    f"{describe_permissions(missing)}. Aceptalos en {credentials.html_url}"
                )
                return
            with github.run_token(repo) as token:
                secret = token.token.get_secret_value()
                protection = read_protection(client, secret, repo, branch)
    except GitHubError as exc:
        _warn(f"No se pudo revisar la App en {repo}: {exc}")
        return
    typer.echo(f"La App {credentials.slug} está instalada en {repo}.")
    for line in describe_protection(protection, branch):
        typer.echo(line)


@app.command("run")
def run_forever(
    *,
    interval: Annotated[
        int, typer.Option(min=10, help="Segundos entre cada consulta a GitHub")
    ] = 60,
    once: Annotated[bool, typer.Option("--once", help="Consultar una vez y terminar")] = False,
    timeout: Annotated[int, typer.Option(min=1, help="Minutos máximos para los tests")] = 15,
    ci_interval: Annotated[
        int, typer.Option(min=5, help="Segundos entre cada consulta a la CI de un PR")
    ] = 20,
    ci_timeout: Annotated[
        int, typer.Option(min=1, help="Minutos máximos de espera a la CI de un PR")
    ] = 60,
    config_repo: ConfigRepo,
    instance_id: InstanceId = "central",
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
) -> None:
    """Toma de a uno los issues marcados con `ready-for-dev`, mientras esté abierto."""
    credentials = load_credentials(default_home().secrets)
    if credentials is None:
        raise FraguaError("para trabajar en GitHub Fragua necesita tu App: fragua app create")
    state = WorkState(state_dir / "work.db")
    switch = _switch(State(state_dir), config_repo, live_branch, remote)
    ledger = JsonlBudgetLedger(state_dir / "ledger", instance_id)
    sink = JsonlTraceSink(state_dir / "traces", instance_id)
    pinned = load_pinned(config_repo)
    # Sin el modelo no podría trabajar ningún issue: mejor no tomarlos.
    providers = build_providers(pinned.config.routing)
    model = check_role(pinned.config.routing, providers, "coder")
    second = check_role(pinned.config.routing, providers, "reviewer")
    typer.echo(f"Modelo: {model}. Reviewer: {second}")

    def new_run(repo: RepoEntry, number: int) -> RunContext:
        return RunContext(
            sink,
            utc_now,
            instance_id,
            pinned.sha,
            f"run-{uuid.uuid4().hex[:12]}",
            "runner",
            repo.name,
            number,
        )

    def blocked(repo: RepoEntry) -> str | None:
        if reason := switch.active_reason():
            return f"el kill switch está activo ({reason})"
        scope = Scope(repo.name, instance_id, None)
        decision = evaluate(ledger.entries(), pinned.config.policies.budget, repo, scope, utc_now())
        return str(BudgetExceeded(decision)) if decision.action is Action.PAUSE else None

    with _http() as client:
        github = GitHubApp(client, credentials)
        tokens = TokenCache(github)
        checks = CheckClient(client, tokens)

        @contextmanager
        def writer_for(repo: str) -> Generator[GitHubWriter]:
            # Tokens propios de la corrida: se renuevan si el trabajo dura más de una hora.
            run_tokens = TokenCache(github)
            try:
                yield RepoWriter(IssueClient(client, run_tokens), PullClient(client, run_tokens))
            finally:
                run_tokens.close()

        def guard() -> WriteGuard:
            return WriteGuard(
                ConfigModeStore(pinned.config), switch, FileArtifactStore(state_dir / "artifacts")
            )

        def taker() -> Taker:
            coding = Coding(
                _solver(client, tokens, config_repo, switch, state_dir, instance_id, timeout),
                _ci_wait(checks, ci_interval, ci_timeout),
                checks.log,
                typer.echo,
                pinned.config.policies.coder.max_pr_retries,
                _latest(tokens, config_repo),
                _verifier(config_repo, sink, instance_id, timeout),
                timedelta(days=pinned.config.policies.checkpoints.max_age_days),
                pinned.config.policies.checkpoints.max_base_commits,
                _controls(config_repo),
                _inspector(client, tokens, config_repo, switch, state_dir, instance_id),
                lambda job: _issue_cost(ledger, job.repo.name, job.issue.number),
                _fetcher(tokens),
            )
            return Taker(
                state,
                writer_for,
                guard(),
                coding,
                new_run,
                utc_now,
                f"{instance_id}-{uuid.uuid4().hex[:8]}",
                typer.echo,
                integrator=coding,
            )

        pulls = PullClient(client, tokens)

        runner = Runner(
            IssueClient(client, tokens),
            state,
            lambda marking, repo: taker()(marking, repo),
            blocked,
            new_run,
            typer.echo,
            utc_now,
            lambda item, repo: taker().resume(item, repo),
            lambda item, repo: _news(pulls, item, repo),
            lambda item, repo: taker().integrate(item, repo),
        )
        _sweep(state)
        _tidy(
            Tidy(
                state,
                RepoWriter(IssueClient(client, tokens), PullClient(client, tokens)),
                guard(),
                new_run,
                utc_now,
                f"{instance_id}-{uuid.uuid4().hex[:8]}",
                f"{credentials.slug}[bot]",
                pinned.config.policies.checkpoints,
            ),
            [r for r in pinned.config.repos.repos if r.mode is Mode.NORMAL],
        )
        watched: tuple[str, ...] = ()
        try:
            while True:
                pinned = load_pinned(config_repo)
                repos = [r for r in pinned.config.repos.repos if r.mode is Mode.NORMAL]
                if not repos:
                    raise FraguaError(
                        "ningún repo está en modo normal. Para que Fragua trabaje en uno: "
                        "fragua mode set owner/repo normal"
                    )
                names = tuple(repo.name for repo in repos)
                if names != watched:
                    watched = names
                    typer.echo(f"Mirando {', '.join(names)} cada {interval} segundos.")
                    typer.echo("Marcá un issue con `ready-for-dev` para que Fragua lo tome.")
                try:
                    runner.tick(repos)
                except GitHubError as exc:
                    _warn(f"Aviso: {exc}. Vuelvo a probar en la próxima consulta.")
                if once:
                    break
                time.sleep(interval)
        except KeyboardInterrupt:
            typer.echo("Fragua se detuvo.")
        finally:
            tokens.close()


def _sweep(state: WorkState) -> None:
    """Borra los contenedores que dejó una corrida que terminó de golpe."""
    try:
        removed = sweep(state.alive(utc_now()))
    except SandboxError as exc:
        _warn(f"Aviso: no pude revisar si quedaron contenedores de otra corrida: {exc}")
        return
    if removed:
        typer.echo(f"Borré {removed} contenedores o redes que quedaron de una corrida anterior.")


def _tidy(tidy: Tidy, repos: list[RepoEntry]) -> None:
    """Borra los checkpoints y las ramas de Fragua que ya no sirven."""
    try:
        done = tidy(repos)
    except FraguaError as exc:
        _warn(f"Aviso: no pude limpiar lo que dejaron otras corridas: {exc}")
        return
    for line in describe(done):
        typer.echo(line)


def _ci_wait(checks: CheckClient, every: int, minutes: int) -> CiWait:
    return CiWait(checks.checks, every=every, timeout=minutes * 60)


def _news(pulls: PullClient, item: Item, repo: RepoEntry) -> bool:
    """Si el PR de un issue que espera aprobación tiene novedades. Solo lee."""
    number = item.data.get("pull")
    if not isinstance(number, int):
        return False
    details = pulls.details(repo.name, number)
    opened = details.state is PullState.OPEN
    reviews = pulls.reviews(repo.name, number) if opened else []
    # En la merge queue lo que importa es si sigue ahí.
    queue = pulls.queue(repo.name, number) if opened and item.data.get("queued") else None
    return has_news(details, reviews, repo.allows, item.data.get("approval_seen"), queue)


def _fetcher(tokens: TokenCache) -> Callable[[Job, Path, tuple[str, ...]], None]:
    """Trae a la copia commits del PR, como el que vio quien aprobó, si no los tiene."""

    def fetch(job: Job, source: Path, commits: tuple[str, ...]) -> None:
        missing = [sha for sha in commits if not _has_commit(source, sha)]
        if not missing:
            return
        env = git_credentials(tokens(job.repo.name))
        options = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-gc")
        try:
            git(source, "fetch", *options, "--", clone_url(job.repo.name), *missing, env=env)
        except GitError as exc:
            raise FraguaError(f"no se pudieron traer los commits del PR: {exc}") from exc

    return fetch


def _has_commit(source: Path, sha: str) -> bool:
    try:
        git(source, "cat-file", "-e", f"{sha}^{{commit}}")
    except GitError:
        return False
    return True


def _issue_cost(ledger: JsonlBudgetLedger, repo: str, number: int) -> Decimal:
    """Lo gastado en un issue, en todas las corridas y todas las instancias."""
    entries = ledger.entries()
    return sum((e.cost_usd for e in entries if e.repo == repo and e.issue == number), Decimal(0))


def _solver(
    client: httpx.Client,
    tokens: TokenCache,
    config_repo: Path,
    switch: KillSwitch,
    state_dir: Path,
    instance_id: str,
    timeout: int,
) -> Callable[[Job, Retry | None], Solution]:
    """Cómo trabaja el Coder un issue tomado por `run`: como en `try`, con el token de la App."""

    def solve(job: Job, retry: Retry | None) -> Solution:
        pinned = load_pinned(config_repo)
        entry = pinned.config.repo(job.repo.name)
        source, command = _connected(entry)
        ledger = JsonlBudgetLedger(state_dir / "ledger", instance_id)
        _remaining(pinned, ledger, entry, job.issue.number, instance_id)
        check_role(pinned.config.routing, build_providers(pinned.config.routing), "coder")
        token = tokens(entry.name)
        found = HttpGitHub(client, token).issue(entry.name, job.issue.number)
        _prepare_docker(entry.stack)
        commit = update_source(
            source, clone_url(entry.name), entry.base_branch, git_credentials(token)
        )
        # Al volver sobre su trabajo, el Coder sigue en la misma versión de la base.
        base = retry.base if retry else commit
        workshop = _Workshop(pinned, ledger, switch, state_dir, instance_id)
        proposal, _ = workshop.propose("run", entry, found, source, base, command, timeout, retry)
        return Solution(proposal, source, entry.base_branch)

    return solve


def _latest(tokens: TokenCache, config_repo: Path) -> Callable[[Job], tuple[Path, str]]:
    """La copia del repo de un issue, al día con su rama base."""

    def latest(job: Job) -> tuple[Path, str]:
        entry = load_pinned(config_repo).config.repo(job.repo.name)
        source, _ = _connected(entry)
        token = tokens(entry.name)
        commit = update_source(
            source, clone_url(entry.name), entry.base_branch, git_credentials(token)
        )
        return source, commit

    return latest


def _verifier(
    config_repo: Path, sink: TraceSink, instance_id: str, timeout: int
) -> Callable[[Job, str, str], Verification]:
    """Verifica una propuesta sobre la base actual, sin el modelo: al retomar un PR."""

    def verify(job: Job, commit: str, tree: str) -> Verification:
        pinned = load_pinned(config_repo)
        entry = pinned.config.repo(job.repo.name)
        source, command = _connected(entry)
        _prepare_docker(entry.stack)
        progress = _Progress(sink)
        run = RunContext(
            sink=progress,
            clock=utc_now,
            instance_id=instance_id,
            config_sha=pinned.sha,
            run_id=f"check-{uuid.uuid4().hex[:12]}",
            role="coder",
            repo=entry.name,
            issue=job.issue.number,
        )
        project = Project(entry.stack, source, commit, entry.name.split("/")[1], timeout * 60)
        return check(run, project, command, tree, progress.notify)

    return verify


def _inspector(
    client: httpx.Client,
    tokens: TokenCache,
    config_repo: Path,
    switch: KillSwitch,
    state_dir: Path,
    instance_id: str,
) -> Callable[[Job, Path, str, str, str], Review]:
    """Cómo revisa el Reviewer un PR de `run`: sin nada del Coder, leyendo la versión base."""

    def inspect(job: Job, source: Path, base: str, diff: str, checks: str) -> Review:
        pinned = load_pinned(config_repo)
        config = pinned.config
        entry = config.repo(job.repo.name)
        ledger = JsonlBudgetLedger(state_dir / "ledger", instance_id)
        _remaining(pinned, ledger, entry, job.issue.number, instance_id)
        route, _ = route_for(config.routing, "reviewer")
        found = HttpGitHub(client, tokens(entry.name)).issue(entry.name, job.issue.number)
        progress = _Progress(JsonlTraceSink(state_dir / "traces", instance_id))
        run = RunContext(
            sink=progress,
            clock=utc_now,
            instance_id=instance_id,
            config_sha=pinned.sha,
            run_id=f"review-{uuid.uuid4().hex[:12]}",
            role="reviewer",
            repo=entry.name,
            issue=found.number,
        )
        guard = BudgetGuard(
            config, ledger, WarningLog(state_dir / "budget-warnings"), progress, _KeepLocal()
        )
        reviewer = Reviewer(
            ModelRouter(config.routing, build_providers(config.routing), guard),
            config.policies.reviewer,
            switch.ensure_inactive,
        )
        change = Change(found.title, found.body, f"issue #{found.number}", diff, checks)
        return reviewer.review(run, change, read_only(source, base, route.tools))

    return inspect


def _controls(
    config_repo: Path,
) -> Callable[[Job, Path, str, str, Verification], tuple[Finding, ...]]:
    """Los controles de Fragua, con el mínimo de cobertura configurado para el repo del issue."""

    def reviewed(
        job: Job, source: Path, base: str, tree: str, verified: Verification
    ) -> tuple[Finding, ...]:
        minimum = load_pinned(config_repo).config.min_diff_coverage(job.repo.name)
        return review(source, base, tree, verified.coverage, minimum, verified.codegen, osv.lookup)

    return reviewed


_WAIT_FOR_GITHUB: Final = 15 * 60


@github_app.command("create")
def app_create(
    organization: Annotated[
        str | None, typer.Option("--org", help="Crearla en esta organización, no en tu cuenta")
    ] = None,
    name: Annotated[
        str | None, typer.Option(help="Nombre de la App; también se puede cambiar en GitHub")
    ] = None,
    replace: Annotated[
        bool, typer.Option("--replace", help="Reemplazar la App que Fragua tiene guardada")
    ] = False,
) -> None:
    """Crea tu GitHub App, con la que Fragua abre PRs sin usar tu cuenta."""
    home = default_home()
    existing = load_credentials(home.secrets)
    if existing is not None and not replace:
        raise FraguaError(
            f"ya tenés la App {existing.slug} ({existing.html_url}). "
            "Para crear otra: fragua app create --replace"
        )
    try:
        with manifest_server(name or f"Fragua {secrets.token_hex(3)}", organization) as server:
            typer.echo(f"Si el navegador no se abre solo, abrí esta dirección: {server.url}")
            webbrowser.open(server.url)
            typer.echo("Confirmá la creación en GitHub. Fragua espera hasta 15 minutos…")
            code = server.wait(_WAIT_FOR_GITHUB)
    except ValueError as exc:
        raise FraguaError(str(exc)) from exc
    with _http() as client:
        credentials = exchange(client, code)
    path = save_credentials(home.secrets, credentials)
    typer.echo(f"App {credentials.slug} creada en la cuenta {credentials.owner}.")
    typer.echo(f"Su clave privada quedó en {path}, solo para tu usuario.")
    typer.echo(f"Instalala en los repos donde Fragua va a trabajar: {credentials.install_url}")
    if existing is not None:
        typer.echo(
            f"La App anterior, {existing.slug}, sigue en GitHub. "
            f"Si ya no la usás, borrala desde {existing.html_url}/advanced"
        )


@github_app.command("show")
def app_show() -> None:
    """Muestra tu GitHub App, comprueba su clave y se pone al día si la renombraste."""
    home = default_home()
    saved = load_credentials(home.secrets)
    if saved is None:
        raise FraguaError("todavía no creaste tu App: fragua app create")
    with _http() as client:
        credentials = GitHubApp(client, saved).current()
    if credentials != saved:
        save_credentials(home.secrets, credentials)
        typer.echo(f"La App se renombró en GitHub: antes era {saved.slug}. Fragua ya lo sabe.")
    typer.echo(f"App {credentials.slug}, en la cuenta {credentials.owner}: {credentials.html_url}")
    typer.echo("GitHub acepta su clave.")
    typer.echo(f"Para instalarla en más repos: {credentials.install_url}")


def _connected(entry: RepoEntry) -> tuple[Path, str]:
    """Copia del código y comando de tests de un repo ya conectado."""
    source = default_home().source_of(entry.name)
    if entry.test_command is None or not source.is_dir():
        raise FraguaError(f"falta completar la conexión: ejecutá `fragua connect {entry.name}`")
    return source, entry.test_command


def _prepare_docker(*stacks: str) -> None:
    check_docker()
    for stack in {RUNTIME, *stacks}:
        ensure_image(stack, _announce_build)


@app.command("test")
def run_repo_tests(
    *,
    repo: Annotated[str, typer.Argument(help="owner/repo, ya conectado")],
    timeout: Annotated[int, typer.Option(min=1, help="Minutos máximos para los tests")] = 15,
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    instance_id: InstanceId = "central",
    state_dir: StateDir,
) -> None:
    """Corre los tests de un repo conectado, aislados de tu máquina."""
    pinned = load_pinned(config_repo, config_ref)
    entry = pinned.config.repo(parse_repo_name(repo))
    source, command = _connected(entry)
    _prepare_docker(entry.stack)
    run = RunContext(
        sink=JsonlTraceSink(state_dir / "traces", instance_id),
        clock=utc_now,
        instance_id=instance_id,
        config_sha=pinned.sha,
        run_id=f"test-{uuid.uuid4().hex[:12]}",
        role="tests",
        repo=entry.name,
    )

    def on_blocked(destination: str) -> None:
        run.emit("egress_blocked", {"destination": destination})
        typer.echo(f"Conexión bloqueada durante la instalación: {destination}")

    commit = git(source, "rev-parse", "HEAD").strip()
    typer.echo(f"Instalando las dependencias de {entry.name} ({commit[:7]})…")
    limits = Limits(lifetime_seconds=3600 + timeout * 60)
    folder = entry.name.split("/")[1]
    with open_workspace(
        entry.stack, source, commit, command, on_blocked, limits, folder
    ) as sandbox:
        typer.echo(f"Corriendo `{command}`…")
        result = sandbox.run(command, timeout * 60)
    run.emit("tests_finished", {"commit": commit, "exit_code": result.exit_code})
    typer.echo(result.output.rstrip())
    if result.timed_out:
        raise FraguaError(f"los tests superaron el límite de {timeout} minutos")
    if reason := result.launch_error:
        raise FraguaError(cannot_launch(command, reason, entry.name))
    if result.exit_code != 0:
        raise FraguaError(f"los tests fallaron (código {result.exit_code})")
    typer.echo("Los tests pasan.")


@config_app.command("validate")
def config_validate(path: Annotated[Path, typer.Argument(help="Árbol de fragua-config")]) -> None:
    """Valida todos los archivos de configuración."""
    load_tree(DirectoryTree(path))
    typer.echo("Configuración válida.")


@config_app.command("show")
def config_show(config_repo: ConfigRepo, config_ref: ConfigRef = None) -> None:
    """Muestra la configuración que usaría Fragua al arrancar."""
    pinned = load_pinned(config_repo, config_ref)
    typer.echo(f"{pinned.ref} → {pinned.sha}")
    for repo in pinned.config.repos.repos:
        typer.echo(f"{repo.name}: modo {repo.mode}, stack {repo.stack}")


@dataclass
class _Progress:
    """Guarda la traza y va contando en la terminal lo que hace el agente."""

    sink: TraceSink
    notices: list[str] = field(default_factory=list[str])

    def emit(self, fields: Mapping[str, object]) -> TraceEvent:
        event = self.sink.emit(fields)
        match event.event:
            case "tool_call":
                target = " ".join(str(event.data["target"]).split())[:90]
                typer.echo(f"  {event.data['tool']} {printable(target)}".rstrip())
            case "model_wait":
                typer.echo(
                    f"  {event.model}: {event.data['reason']}. "
                    f"Reintento en {event.data['seconds']:.0f} s…"
                )
            case "model_answered" if float(str(event.data["seconds"])) >= _SLOW_REPLY:
                typer.echo(f"  {event.model} tardó {event.data['seconds']:.0f} s en responder.")
            case "verification" if event.data["result"] == "failed":
                typer.echo("  La verificación falló.")
            case "injection_suspected":
                self._notice(
                    "Un texto que leyó el Coder parece contener órdenes dirigidas a la IA "
                    f"({printable(str(event.data['origin']))}). Revisá el cambio con más cuidado"
                )
            case "repo_without_tests":
                self._notice(
                    "El repo no tiene tests: la verificación solo corrió "
                    f"`{printable(str(event.data['command']))}`. Revisá el cambio con más cuidado"
                )
            case "new_tests_checked" if event.data["result"] == NewTests.MISS:
                self._notice(
                    "Los tests que agregó o cambió el Coder pasan también sin el resto del cambio: "
                    "no prueban el arreglo"
                )
            case "new_tests_checked" if event.data["result"] == NewTests.UNKNOWN:
                self._notice("No se pudo comprobar si los tests nuevos fallan sin el cambio")
            case "permission_denied":
                self._notice("El Coder pidió una herramienta que no tiene permitida")
            case "egress_blocked":
                destination = printable(str(event.data["destination"]))
                self._notice(f"Se bloqueó una conexión durante la instalación: {destination}")
            case _:
                pass
        return event

    def _notice(self, text: str) -> None:
        if text not in self.notices:
            self.notices.append(text)

    def notify(self, message: str) -> None:
        typer.echo(message)


class _KeepLocal:
    """Al agotarse el presupuesto no se avisa en GitHub: acá no se escribe nada ahí."""

    def pause(self, run: RunContext, reason: str) -> None: ...


def _remaining(
    pinned: PinnedConfig,
    ledger: JsonlBudgetLedger,
    entry: RepoEntry,
    number: int,
    instance_id: str,
) -> Decimal:
    """Lo que queda para gastar en el issue; falla si no queda nada."""
    scope = Scope(entry.name, instance_id, number)
    levels = evaluate(
        ledger.entries(), pinned.config.policies.budget, entry, scope, utc_now()
    ).levels
    remaining = min(level.remaining for level in levels)
    if remaining <= 0:
        raise NoBudget(
            f"no queda presupuesto: mirá `fragua budget status --repo {entry.name} "
            f"--issue {number}`"
        )
    return remaining


@dataclass(frozen=True)
class _Workshop:
    """El Coder trabaja un issue y la propuesta queda guardada. Igual en `try` y en `run`."""

    pinned: PinnedConfig
    ledger: JsonlBudgetLedger
    switch: KillSwitch
    state_dir: Path
    instance_id: str

    def propose(
        self,
        prefix: str,
        entry: RepoEntry,
        found: Issue,
        source: Path,
        commit: str,
        command: str,
        timeout: int,
        retry: Retry | None = None,
    ) -> tuple[Proposal, SavedProposal]:
        """Con `retry`, el Coder vuelve sobre su trabajo anterior: lo corrige o lo sigue."""
        config = self.pinned.config
        progress = _Progress(JsonlTraceSink(self.state_dir / "traces", self.instance_id))
        run = RunContext(
            sink=progress,
            clock=utc_now,
            instance_id=self.instance_id,
            config_sha=self.pinned.sha,
            run_id=f"{prefix}-{uuid.uuid4().hex[:12]}",
            role="coder",
            repo=entry.name,
            issue=found.number,
        )
        guard = BudgetGuard(
            config,
            self.ledger,
            WarningLog(self.state_dir / "budget-warnings"),
            progress,
            _KeepLocal(),
        )
        started = time.monotonic()
        outcome = propose(
            run,
            Coder(
                ModelRouter(config.routing, build_providers(config.routing), guard),
                config.policies.coder,
                self.switch.ensure_inactive,
            ),
            Project(entry.stack, source, commit, entry.name.split("/")[1], timeout * 60),
            Task(
                found.title,
                found.body,
                f"issue #{found.number}",
                command,
                retry.previous if retry else None,
                retry.evidence if retry else "",
            ),
            config.routing.roles["coder"].tools,
            progress.notify,
            retry.tree if retry else None,
        )
        spent = (e.cost_usd for e in self.ledger.entries() if e.run_id == run.run_id)
        findings: tuple[Finding, ...] = ()
        if outcome.status is Status.SOLVED:
            findings = review(
                source,
                tree_of(source, commit),
                outcome.attempts[-1].tree,
                outcome.coverage,
                config.min_diff_coverage(entry.name),
                outcome.codegen,
                osv.lookup,
            )
        proposal = Proposal(
            repo=entry.name,
            issue=found,
            commit=commit,
            outcome=outcome,
            cost_usd=sum(spent, Decimal(0)),
            seconds=time.monotonic() - started,
            notices=tuple(progress.notices),
            controls=findings,
        )
        return proposal, save(default_home().proposals, run.run_id, proposal, utc_now())


@app.command("try")
def try_issue(
    *,
    issue: Annotated[str, typer.Argument(help="owner/repo#12, o la dirección del issue")],
    timeout: Annotated[int, typer.Option(min=1, help="Minutos máximos para los tests")] = 15,
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    instance_id: InstanceId = "central",
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
) -> None:
    """Propone un cambio para un issue y lo prueba. No modifica nada en GitHub."""
    name, number = parse_issue(issue)
    pinned = load_pinned(config_repo, config_ref)
    entry = pinned.config.repo(name)
    source, command = _connected(entry)
    switch = _switch(State(state_dir), config_repo, live_branch, remote)
    switch.ensure_inactive()

    # Primero lo que puede fallar rápido y gratis.
    ledger = JsonlBudgetLedger(state_dir / "ledger", instance_id)
    remaining = _remaining(pinned, ledger, entry, number, instance_id)
    model = check_role(pinned.config.routing, build_providers(pinned.config.routing), "coder")
    token = os.environ.get(TOKEN_VARIABLE) or None
    with httpx.Client(timeout=30) as client:
        found = HttpGitHub(client, token).issue(entry.name, number)
    typer.echo(f"{entry.name}#{number}: {printable(found.title)}")
    if found.closed:
        typer.echo("Aviso: el issue está cerrado.")
    typer.echo(f"Modelo: {model}")
    typer.echo(f"Gasto máximo de esta corrida: {remaining:.2f} USD, según tus límites.")
    _prepare_docker(entry.stack)
    commit = update_source(source, clone_url(entry.name), entry.base_branch, git_credentials(token))
    workshop = _Workshop(pinned, ledger, switch, state_dir, instance_id)
    proposal, saved = workshop.propose("try", entry, found, source, commit, command, timeout)
    outcome = proposal.outcome
    typer.echo(f"\n{render(proposal)}")
    if saved.diff:
        lines = printable(outcome.diff).splitlines()
        typer.echo("\n".join(lines[:_DIFF_LINES]))
        if len(lines) > _DIFF_LINES:
            typer.echo(f"[y {len(lines) - _DIFF_LINES} líneas más en el archivo]")
        typer.echo(f"\nCambio:  {saved.diff}")
        typer.echo(f'Para probarlo, en tu carpeta del proyecto: git apply "{saved.diff}"')
    typer.echo(f"Informe: {saved.report}")
    typer.echo("No se modificó nada en GitHub.")
    if outcome.status is not Status.SOLVED:
        raise typer.Exit(1)


_RESULTS: Final = {
    Status.SOLVED: "lista",
    Status.NO_CHANGES: "sin cambios",
    Status.EXHAUSTED: "no lo logró",
    Status.INTERRUPTED: "interrumpida",
}


@app.command("proposals")
def list_proposals(
    *,
    repo: Annotated[str | None, typer.Argument(help="owner/repo; sin indicarlo, todos")] = None,
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
) -> None:
    """Lista las propuestas guardadas y si el código del repo ya tiene cada cambio."""
    found = saved_proposals(default_home().proposals, repo)
    if not found:
        typer.echo("No hay propuestas guardadas. Se crean con `fragua try owner/repo#12`.")
        return
    config = load_pinned(config_repo, config_ref).config
    token = os.environ.get(TOKEN_VARIABLE) or None
    groups: dict[str, list[Saved]] = {}
    for saved in found:
        groups.setdefault(saved.record.repo.lower(), []).append(saved)
    for items in groups.values():
        try:
            entry = config.repo(items[0].record.repo)
        except UnregisteredRepo:
            entry = None
        current = _current_code(entry, token)
        typer.echo(f"{entry.name if entry else items[0].record.repo}{current[1]}")
        for saved in items:
            record = saved.record
            state = _RESULTS[record.status]
            if saved.discarded:
                state += ", descartada"
            elif record.status is Status.SOLVED and saved.diff is not None:
                state += f", {_applied_state(current[0], saved.diff)}"
            typer.echo(
                f"  #{record.issue}  {record.created:%Y-%m-%d}  {state}  "
                f"{record.cost_usd:.4f} USD  {printable(record.title)}"
            )
            typer.echo(f"      {saved.folder}")
    typer.echo(
        "\naplicada: el código ya tiene el cambio. pendiente: se puede aplicar con `git apply`. "
        "desactualizada: el código cambió; conviene volver a correr `fragua try`. "
        "descartada: la marcaste con `fragua discard`."
    )


@app.command("discard")
def discard_proposal(
    *,
    proposal: Annotated[
        str, typer.Argument(help="owner/repo#12, o la carpeta que muestra `fragua proposals`")
    ],
    undo: Annotated[bool, typer.Option("--undo", help="Quita la marca de descartada")] = False,
) -> None:
    """Marca una propuesta como descartada. No borra nada."""
    saved = _chosen_proposal(default_home().proposals, proposal, discarded=undo)
    name = f"{saved.record.repo}#{saved.record.issue}"
    if undo:
        saved.keep()
        typer.echo(f"La propuesta de {name} ya no está descartada.")
        return
    saved.discard(utc_now())
    typer.echo(f"Propuesta de {name} descartada. No se borró nada.")
    typer.echo(f'Para deshacerlo: fragua discard --undo "{saved.folder}"')


def _chosen_proposal(root: Path, text: str, *, discarded: bool) -> Saved:
    """La propuesta de esa carpeta, o la única de ese issue que está (o no) descartada."""
    if (found := saved_proposal(root, Path(text))) is not None:
        return found
    try:
        repo, number = parse_issue(text)
    except GitHubError:
        raise FraguaError(
            f"`{text}` no es un issue ni la carpeta de una propuesta guardada. "
            "Se espera owner/repo#12, o una carpeta de las que muestra `fragua proposals`"
        ) from None
    candidates = [
        saved
        for saved in saved_proposals(root, repo)
        if saved.record.issue == number and saved.discarded == discarded
    ]
    if not candidates:
        which = "descartadas" if discarded else "sin descartar"
        raise FraguaError(f"no hay propuestas {which} de {repo}#{number}")
    if len(candidates) > 1:
        folders = "\n".join(
            f"  {saved.record.created:%Y-%m-%d %H:%M}  {_RESULTS[saved.record.status]}  "
            f"{saved.folder}"
            for saved in candidates
        )
        raise FraguaError(
            f"hay {len(candidates)} propuestas de {repo}#{number}. "
            f"Indicá cuál con su carpeta:\n{folders}"
        )
    return candidates[0]


def _current_code(
    entry: RepoEntry | None, token: str | None
) -> tuple[tuple[Path, str] | None, str]:
    """Copia del repo y commit de hoy de su rama, y cómo presentarlo. Sin copia no compara."""
    if entry is None:
        return None, " (ya no está conectado: no se compara con el código)"
    source = default_home().source_of(entry.name)
    if not source.is_dir():
        return None, " (falta la copia: ejecutá `fragua connect`)"
    try:
        commit = update_source(
            source, clone_url(entry.name), entry.base_branch, git_credentials(token)
        )
        note = ""
    except FraguaError:
        commit = git(source, "rev-parse", f"refs/heads/{entry.base_branch}").strip()
        note = ", no se pudo actualizar: según la última copia bajada"
    return (source, commit), f" (comparado con {entry.base_branch} {commit[:7]}{note})"


def _applied_state(current: tuple[Path, str] | None, diff: Path) -> str:
    if current is None:
        return "sin comprobar"
    try:
        return applied(*current, diff.read_text(encoding="utf-8")).value
    except (OSError, GitError):
        return "sin comprobar"


@model_app.command("check")
def model_check(
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    role: Annotated[str | None, typer.Option(help="Solo este rol")] = None,
) -> None:
    """Comprueba la credencial y el modelo de cada rol, sin gastar."""
    rules = load_pinned(config_repo, config_ref).config.routing
    providers = build_providers(rules)
    for name in [role] if role else sorted(rules.roles):
        typer.echo(f"OK    {name}: {check_role(rules, providers, name)}")


@model_app.command("use")
def model_use(
    *,
    model: Annotated[str, typer.Argument(help="proveedor/modelo, como gemini/gemini-helium")],
    role: Annotated[str, typer.Option(help="Rol que lo va a usar")] = "coder",
    input_price: Annotated[
        float | None, typer.Option(min=0, help="USD por millón de tokens de entrada")
    ] = None,
    output_price: Annotated[
        float | None, typer.Option(min=0, help="USD por millón de tokens de salida")
    ] = None,
    effort: Annotated[
        str | None, typer.Option(help="Cuánto razona, si el modelo lo permite (ej. high)")
    ] = None,
    config_repo: ConfigRepo,
) -> None:
    """Cambia el modelo de IA de un rol."""
    provider, _, name = model.partition("/")
    if not name:
        raise FraguaError(f"`{model}`: se espera proveedor/modelo, como gemini/gemini-helium")
    require_config(config_repo, ROUTING)
    rules = load_tree(DirectoryTree(config_repo)).routing
    available = endpoints(rules)
    if provider != ANTHROPIC and provider not in available:
        names = ", ".join(sorted([ANTHROPIC, *available]))
        raise FraguaError(f"proveedor desconocido: `{provider}`. Disponibles: {names}")
    if (input_price is None) != (output_price is None):
        raise FraguaError("--input-price y --output-price van juntos")
    prices = None
    if input_price is not None and output_price is not None:
        prices = (Decimal(str(input_price)), Decimal(str(output_price)))
    elif provider == LOCAL:
        prices = (Decimal(0), Decimal(0))
    use_model(config_repo, role, provider, name, prices, effort)
    typer.echo(f"{role} usa {provider}/{name}. Comprobalo con: fragua model check --role {role}")


@mode_app.command("kill")
def mode_kill(
    *,
    reason: Annotated[str, typer.Option(help="Motivo")] = "activado por el operador",
    state_dir: StateDir,
) -> None:
    """Detiene toda escritura de las instancias que comparten este directorio de estado."""
    State(state_dir).override.engage(reason, utc_now())
    typer.echo("Kill switch ACTIVO.")


@mode_app.command("resume")
def mode_resume(
    config_repo: ConfigRepo,
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
) -> None:
    """Quita el freno local. Si el flag de la config sigue activo, Fragua sigue detenida."""
    state = State(state_dir)
    state.override.release()
    _switch(state, config_repo, live_branch, remote).ensure_inactive()
    typer.echo("Kill switch inactivo: cada repo vuelve a su modo.")


@mode_app.command("status")
def mode_status(
    *,
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
) -> None:
    """Muestra el kill switch y el modo de cada repo."""
    config = load_pinned(config_repo, config_ref).config
    reason = _switch(State(state_dir), config_repo, live_branch, remote).active_reason()
    typer.echo(f"Kill switch: {f'ACTIVO ({reason})' if reason else 'inactivo'}")
    for repo in config.repos.repos:
        typer.echo(f"{repo.name}: {repo.mode}")


@mode_app.command("set")
def mode_set(
    repo: Annotated[str, typer.Argument(help="owner/repo")],
    mode: Annotated[Mode, typer.Argument(help="normal: Fragua escribe en GitHub")],
    config_repo: ConfigRepo,
) -> None:
    """Cambia el modo de un repo. En normal, Fragua puede escribir en GitHub con tu App."""
    name = parse_repo_name(repo)
    credentials = load_credentials(default_home().secrets)
    if mode is Mode.NORMAL:
        if credentials is None:
            raise FraguaError("para escribir en GitHub Fragua necesita tu App: fragua app create")
        with _http() as client:
            installation = GitHubApp(client, credentials).installation(name)
        if installation is None:
            raise FraguaError(
                f"la App {credentials.slug} no está instalada en {name}. "
                f"Instalala desde {credentials.install_url}"
            )
        if missing := installation.missing_permissions():
            raise FraguaError(
                f"a la App {credentials.slug} le faltan permisos en {name}: "
                f"{describe_permissions(missing)}. Aceptalos en {credentials.html_url}"
            )

    def change(document: dict[str, object]) -> None:
        for entry in cast(list[dict[str, object]], document["repos"]):
            if str(entry["name"]).lower() == name.lower():
                entry["mode"] = mode.value
                return
        raise FraguaError(f"{name} no está conectado: fragua connect {name}")

    entry = edit_config(config_repo, REPOS, change, f"Modo {mode.value} en {name}").repo(name)
    typer.echo(f"{entry.name} quedó en modo {entry.mode}.")
    if mode is not Mode.NORMAL:
        typer.echo("Fragua no escribe en GitHub en este repo.")
        return
    _report_app(credentials, entry.name, entry.base_branch)
    if credentials is not None:
        with _http() as client, GitHubApp(client, credentials).run_token(entry.name) as token:
            IssueClient(client, lambda _: token.token.get_secret_value()).ensure_labels(entry.name)
        typer.echo("Las labels de Fragua están en el repo, incluida `ready-for-dev`.")
    users = ", ".join(entry.allowed_users) or "nadie todavía"
    typer.echo(f"Pueden marcar issues con `ready-for-dev`: {users}.")
    typer.echo("Para que Fragua los tome: fragua run")


@mode_app.command("drill")
def mode_drill(
    config_repo: ConfigRepo,
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
    yes: Annotated[bool, typer.Option("--yes", help="No pedir confirmación")] = False,
) -> None:
    """Simulacro mensual: activa el freno real, comprueba que bloquea y lo quita."""
    if not yes:
        typer.confirm("El simulacro detiene de verdad las corridas en curso. ¿Seguir?", abort=True)
    state = State(state_dir)
    switch = _switch(state, config_repo, live_branch, remote)
    result = run_drill(state.override, switch, state.drills, utc_now)
    typer.echo(f"Simulacro {'exitoso' if result.passed else 'FALLIDO'}: {result.detail}")
    if not result.passed:
        raise typer.Exit(1)


_ACTIONS: Final = {
    Action.ALLOW: "dentro del límite",
    Action.WARN: "cerca del límite",
    Action.PAUSE: "límite alcanzado",
}


@budget_app.command("status")
def budget_status(
    *,
    repo: Annotated[str, typer.Option(help="owner/repo")],
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    issue: Annotated[int | None, typer.Option(help="Solo este issue")] = None,
    instance_id: InstanceId = "central",
    state_dir: StateDir,
) -> None:
    """Gasto, límite y remanente de cada nivel."""
    config = load_pinned(config_repo, config_ref).config
    entry = config.repo(repo)
    entries = JsonlBudgetLedger(state_dir / "ledger", instance_id).entries()
    issues: list[int | None] = [issue]
    if issue is None:
        spent_on = {e.issue for e in entries if e.repo.lower() == entry.name.lower()}
        issues = [*sorted(number for number in spent_on if number is not None)] or [None]
    now = utc_now()
    typer.echo(f"{'nivel':<9} {'clave':<32} {'gasto':>12} {'límite':>12} {'resta':>12}  estado")
    shown: set[tuple[str, str]] = set()
    for number in issues:
        scope = Scope(entry.name, instance_id, number)
        for s in evaluate(entries, config.policies.budget, entry, scope, now).levels:
            if (s.level, s.key) in shown:
                continue
            shown.add((s.level, s.key))
            typer.echo(
                f"{LEVEL_NAMES[s.level]:<9} {s.key:<32} {s.spent:>12.4f} {s.limit:>12.4f} "
                f"{s.remaining:>12.4f}  {_ACTIONS[s.action]}"
            )


@app.command("summary")
def summary(*, config_repo: ConfigRepo, config_ref: ConfigRef = None, state_dir: StateDir) -> None:
    """Resumen diario: costo consolidado de todas las instancias y avisos."""
    config = load_pinned(config_repo, config_ref).config
    now = utc_now()
    zone = ZoneInfo(config.policies.budget.timezone)
    today = now.astimezone(zone).date()
    costs: dict[str, Decimal] = {}
    for event in read_traces(state_dir / "traces", lambda kind, at: _warn(f"{kind}: {at}")):
        if event.ts.astimezone(zone).date() == today:
            costs[event.instance_id] = costs.get(event.instance_id, Decimal(0)) + event.cost_usd
    typer.echo(f"Costo del {today}: {sum(costs.values(), Decimal(0)):.4f} USD")
    for instance, cost in sorted(costs.items()):
        typer.echo(f"  {instance}: {cost:.4f} USD")
    start = datetime.combine(today, dt_time(), zone)
    for archived in WorkState(state_dir / "work.db").archived(start):
        why = "era viejo" if archived.reason == "old" else "la base cambió mucho"
        typer.echo(
            f"Archivé el avance de {archived.key.repo}#{archived.key.issue} ({why}): "
            "volvió a empezar desde el issue."
        )
    last_drill = State(state_dir).drills.last_success()
    if notice := overdue_notice(last_drill, now, config.modes.drill_max_age_days):
        typer.echo(f"AVISO: {notice}")


class Example(StrEnum):
    GITHUB = "github"
    LOCAL = "local"


_EXAMPLE_HELP = "`github`: la tienda de ejemplo en GitHub, con tests; `local`: sin repos externos"


@evals_app.command("example")
def evals_example(
    target: Annotated[Path, typer.Argument(help="Carpeta nueva")],
    example: Annotated[Example, typer.Option(help=_EXAMPLE_HELP)] = Example.GITHUB,
) -> None:
    """Crea un dataset de ejemplo completo, para probar sin usar repos propios."""
    create_example_dataset(target, online=example is Example.GITHUB)
    typer.echo(f"Dataset de ejemplo creado en {target}.")


def _dataset_version(dataset: Path) -> str:
    if git(dataset, "status", "--porcelain", "--", ".").strip():
        raise FraguaError(f"{dataset} tiene cambios sin commitear: el eval no sería reproducible")
    return git(dataset, "rev-parse", "HEAD").strip()


class MeasuredRole(StrEnum):
    CODER = "coder"
    REVIEWER = "reviewer"


_ROLE_HELP = "`coder`: cuántos issues resuelve; `reviewer`: cuántos bugs sembrados frena"


@dataclass(frozen=True)
class _Measurement:
    """Lo que comparten las mediciones del Coder y del Reviewer."""

    config: FraguaConfig
    rules: RoutingRulesFile
    model: str
    effort: str | None
    tools: tuple[ToolName, ...]
    version: str
    key: str
    folder: Path
    budget: MeasureBudget
    progress: _Progress
    check_allowed: Callable[[], None]
    new_run: Callable[[str], RunContext]


def _stop_measurement(stopped: FraguaError | None) -> None:
    if stopped:
        raise FraguaError(
            f"la medición se cortó: {stopped}\nLo hecho quedó guardado: repetí el mismo comando "
            "y sigue desde ahí."
        ) from stopped


@evals_app.command("measure")
def evals_measure(
    *,
    role: Annotated[MeasuredRole, typer.Option(help=_ROLE_HELP)] = MeasuredRole.CODER,
    max_usd: Annotated[
        float | None,
        typer.Option(min=0, help="Gasto máximo de toda la medición. Obligatorio si tiene precio"),
    ] = None,
    dataset: Annotated[
        Path | None,
        typer.Option(envvar="FRAGUA_EVALS_DIR", help="Sin él, los casos de ejemplo"),
    ] = None,
    example: Annotated[Example, typer.Option(help=_EXAMPLE_HELP)] = Example.GITHUB,
    cases: Annotated[int | None, typer.Option(min=1, help="Solo los primeros N casos")] = None,
    repeat: Annotated[int, typer.Option(min=1, help="Veces que se intenta cada caso")] = 1,
    timeout: Annotated[int, typer.Option(min=1, help="Minutos máximos para los tests")] = 15,
    config_repo: ConfigRepo,
    config_ref: ConfigRef = None,
    instance_id: InstanceId = "central",
    state_dir: StateDir,
    live_branch: LiveBranch = "main",
    remote: Remote = None,
) -> None:
    """Mide al modelo del Coder o al del Reviewer. Si se corta, repetilo y sigue."""
    pinned = load_pinned(config_repo, config_ref)
    switch = _switch(State(state_dir), config_repo, live_branch, remote)
    switch.ensure_inactive()
    if dataset is None:
        online = example is Example.GITHUB
        home = default_home()
        dataset = home.github_example_dataset if online else home.example_dataset
        if not dataset.exists():
            create_example_dataset(dataset, online=online)
    loaded = load_dataset(dataset)
    bugs: tuple[SeededBugCase, ...] = ()
    golden: tuple[GoldenCase, ...] = ()
    if role is MeasuredRole.REVIEWER:
        bugs = measurable(dataset, loaded.bugs[:cases])
        if not bugs:
            raise FraguaError(f"{dataset} no tiene casos en seeded_bugs")
        repos = [(case.spec.repo or "", case.stack) for case in bugs]
    else:
        golden = loaded.golden[:cases]
        if not golden:
            raise FraguaError(f"{dataset} no tiene issues en golden_set")
        repos = [(case.spec.repo, case.spec.stack) for case in golden]
    version = _dataset_version(dataset)

    rules = pinned.config.routing
    providers = build_providers(rules)
    model = check_role(rules, providers, role)
    route, entry = route_for(rules, role)
    if max_usd is None:
        if entry.input_usd_per_mtok or entry.output_usd_per_mtok:
            raise FraguaError(f"{model} tiene costo: indicá cuánto gastar como máximo, --max-usd")
        max_usd = 0
    config = with_measured_repos(pinned.config, repos)
    key = fingerprint(config, version, role.value)
    name = f"{re.sub(r'[^A-Za-z0-9._-]+', '-', model)}-{key}"
    if role is MeasuredRole.REVIEWER:
        name = f"reviewer-{name}"
    folder = default_home().measurements / name
    prefix = f"measure-{key}-"
    ledger = JsonlBudgetLedger(state_dir / "ledger", instance_id)
    spent = sum((e.cost_usd for e in ledger.entries() if e.run_id.startswith(prefix)), Decimal(0))
    progress = _Progress(JsonlTraceSink(state_dir / "traces", instance_id))
    guard = BudgetGuard(
        config, ledger, WarningLog(state_dir / "budget-warnings"), progress, _KeepLocal()
    )
    budget = MeasureBudget(
        guard, Decimal(str(max_usd)), config.policies.budget.issue.limit_usd, spent
    )

    def new_run(repo: str) -> RunContext:
        return RunContext(
            sink=progress,
            clock=utc_now,
            instance_id=instance_id,
            config_sha=pinned.sha,
            run_id=f"{prefix}{uuid.uuid4().hex[:12]}",
            role=role.value,
            repo=repo,
        )

    measurement = _Measurement(
        config,
        rules,
        model,
        route.effort,
        route.tools,
        version,
        key,
        folder,
        budget,
        progress,
        switch.ensure_inactive,
        new_run,
    )
    typer.echo(f"Modelo: {model}")
    if role is MeasuredRole.REVIEWER:
        _measure_reviewer(measurement, bugs, repeat, ModelRouter(rules, providers, budget))
    else:
        coder = Coder(
            ModelRouter(rules, providers, budget), config.policies.coder, switch.ensure_inactive
        )
        _measure_coder(measurement, golden, repeat, coder, timeout)


def _measure_coder(
    m: _Measurement, chosen: Sequence[GoldenCase], repeat: int, coder: Coder, timeout: int
) -> None:
    total = len(chosen) * repeat
    store = Store(m.folder)
    left = len(pending(chosen, repeat, store.results()))
    typer.echo(f"Intentos: {total}, faltan {left}.")
    typer.echo(
        f"Gasto máximo de la medición: {m.budget.limit:.2f} USD. "
        f"Ya gastado: {m.budget.spent:.4f} USD."
    )
    if left:
        _prepare_docker(*(case.spec.stack for case in chosen))

    def results() -> list[CaseResult]:
        ids = {case.id for case in chosen}
        return [r for r in store.results() if r.case_id in ids and r.repetition <= repeat]

    def report() -> str:
        subject = Subject(m.model, m.effort, m.version, m.key, len(chosen), repeat, m.budget.spent)
        text = measurement_markdown(subject, results())
        m.folder.mkdir(parents=True, exist_ok=True)
        (m.folder / "informe.md").write_text(text, encoding="utf-8", newline="\n")
        return text

    def on_result(result: CaseResult) -> None:
        report()
        done = results()
        typer.echo(
            f"[{len(done)}/{total}] {result.case_id}: "
            f"{'resuelto' if result.resolved else 'no resuelto'} ({result.status}). "
            f"Van {sum(r.resolved for r in done)} resueltos y {m.budget.spent:.4f} USD.\n"
        )

    stopped: FraguaError | None = None
    scratch = Path(tempfile.mkdtemp(prefix="fragua-measure-"))
    try:
        runner = CoderRunner(
            coder, m.budget, m.config, m.new_run, scratch, m.progress.notify, timeout * 60
        )
        measure(chosen, repeat, store, runner, on_result)
    except FraguaError as exc:
        stopped = exc
    finally:
        remove_tree(scratch)
    typer.echo(report())
    typer.echo(f"Informe: {m.folder / 'informe.md'}")
    _stop_measurement(stopped)


def _measure_reviewer(
    m: _Measurement, chosen: Sequence[SeededBugCase], repeat: int, router: ModelRouter
) -> None:
    total = len(chosen) * repeat
    store = ReviewStore(m.folder)
    left = len(pending_reviews(chosen, repeat, store.results()))
    seeded = sum(case.spec.kind == "seeded" for case in chosen)
    typer.echo(
        f"Revisiones: {total} ({seeded} casos con bug y {len(chosen) - seeded} sin bug), "
        f"faltan {left}."
    )
    typer.echo(
        f"Gasto máximo de la medición: {m.budget.limit:.2f} USD. "
        f"Ya gastado: {m.budget.spent:.4f} USD."
    )

    def results() -> list[ReviewResult]:
        ids = {case.id for case in chosen}
        return [r for r in store.results() if r.case_id in ids and r.repetition <= repeat]

    def report() -> str:
        subject = ReviewSubject(
            m.model,
            m.effort,
            m.version,
            m.key,
            seeded,
            len(chosen) - seeded,
            repeat,
            m.budget.spent,
        )
        text = review_markdown(subject, results())
        m.folder.mkdir(parents=True, exist_ok=True)
        (m.folder / "informe.md").write_text(text, encoding="utf-8", newline="\n")
        return text

    def on_result(result: ReviewResult) -> None:
        report()
        if not result.finished:
            outcome = "sin dictamen"
        elif result.seeded:
            outcome = "detectó el bug" if result.detected else "no detectó el bug"
        else:
            outcome = "frenó un cambio sano" if result.blocked else "dejó pasar un cambio sano"
        typer.echo(
            f"[{len(results())}/{total}] {result.case_id}: {outcome}. "
            f"Van {m.budget.spent:.4f} USD.\n"
        )

    reviewer = Reviewer(router, m.config.policies.reviewer, m.check_allowed)
    stopped: FraguaError | None = None
    scratch = Path(tempfile.mkdtemp(prefix="fragua-measure-"))
    try:
        runner = ReviewerRunner(reviewer, m.budget, m.tools, m.new_run, scratch)
        measure_reviews(chosen, repeat, store, runner, on_result)
    except FraguaError as exc:
        stopped = exc
    finally:
        remove_tree(scratch)
    typer.echo(report())
    typer.echo(f"Informe: {m.folder / 'informe.md'}")
    _stop_measurement(stopped)


@evals_app.command("run")
def evals_run(
    *,
    config_repo: ConfigRepo,
    config_ref: Annotated[str, typer.Option(help="Tag o SHA completo de fragua-config")],
    dataset: Annotated[Path, typer.Option(envvar="FRAGUA_EVALS_DIR", help="Clon de fragua-evals")],
    repeat: Annotated[int | None, typer.Option(min=1, help="Por defecto, el de la config")] = None,
    agents: Annotated[str, typer.Option(help="`reference` o `paquete.modulo:fabrica`")] = REFERENCE,
    reports: Reports,
) -> None:
    """Corre los evals y guarda el reporte en JSON y Markdown."""
    pinned = load_candidate(config_repo, config_ref)
    data = load_dataset(dataset)
    version = _dataset_version(dataset)
    report = run_evals(
        data,
        load_agents(agents, data),
        HostCommandRunner(),
        agents_name=agents,
        dataset_version=version,
        config_ref=config_ref,
        config_sha=pinned.sha,
        repeat=repeat or pinned.config.policies.evals.repeat,
        clock=utc_now,
    )
    path = save_report(report, reports)
    typer.echo(to_markdown(report))
    typer.echo(f"Reporte: {path}")
    if agents == REFERENCE:
        _warn("Los agentes de referencia validan el dataset y el harness; no miden a Fragua.")


@evals_app.command("gate")
def evals_gate(
    *,
    config_repo: ConfigRepo,
    candidate: Annotated[str, typer.Option(help="Tag o SHA completo")],
    baseline: Annotated[str | None, typer.Option(help="Tag vigente")] = None,
    reports: Reports,
) -> None:
    """Compara el candidato con la línea base; falla si algún KPI empeora más que su margen."""
    candidate_sha = resolve_candidate(config_repo, candidate)
    if baseline is None and git(config_repo, "tag", "--list").strip():
        raise FraguaError(
            "falta --baseline: solo el primer tag de fragua-config se publica sin línea base"
        )
    baseline_sha = resolve_tag(config_repo, baseline) if baseline else None
    # Los márgenes salen de la línea base: un candidato no puede aflojar su propio gate.
    margins = load_candidate(config_repo, baseline_sha or candidate_sha).config.policies.evals
    problems = compare(
        load_report(reports, baseline_sha) if baseline_sha else None,
        load_report(reports, candidate_sha),
        margins.margins,
    )
    if problems:
        revoke_gate(reports, candidate_sha)
        for problem in problems:
            _warn(f"FALLA {problem}")
        raise typer.Exit(1)
    typer.echo(f"Gate aprobado: {save_gate(reports, candidate_sha, baseline_sha, utc_now)}")


@evals_app.command("check-gate")
def evals_check_gate(
    sha: Annotated[str, typer.Argument(help="SHA que se quiere publicar")],
    reports: Reports,
) -> None:
    """Falla si ese SHA no tiene un gate exitoso."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise FraguaError("se espera un SHA completo")
    require_gate(reports, sha)
    typer.echo(f"{sha}: gate aprobado.")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    try:
        app()
    except FraguaError as exc:
        _warn(f"Error: {exc}")
        raise SystemExit(1) from exc
