"""`WriteGuard`: única puerta por la que pasa todo efecto externo."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from fragua.config.loader import FraguaConfig
from fragua.config.models import Mode, RepoName
from fragua.errors import FraguaError
from fragua.modes.kill_switch import KillSwitch, KillSwitchActive
from fragua.obs.redact import redact_text
from fragua.obs.trace import RunContext


class EffectKind(StrEnum):
    PUSH = "push"
    PULL_REQUEST = "pull_request"
    LABEL = "label"
    COMMENT = "comment"
    CHECK = "check"
    MERGE = "merge"
    DEPLOY = "deploy"


@dataclass(frozen=True)
class Effect:
    kind: EffectKind
    repo: RepoName
    summary: str
    artifact: str
    """Lo que se habría escrito (diff, cuerpo del PR…): queda como propuesta si no se ejecuta."""


@dataclass(frozen=True)
class Executed[T]:
    value: T


@dataclass(frozen=True)
class Proposed:
    artifact: str


class ModeStore(Protocol):
    def mode_of(self, repo: str) -> Mode: ...


@dataclass(frozen=True)
class ConfigModeStore:
    config: FraguaConfig

    def mode_of(self, repo: str) -> Mode:
        return self.config.repo(repo).mode


class ArtifactStore(Protocol):
    def save(self, run: RunContext, effect: Effect) -> str: ...


@dataclass(frozen=True)
class FileArtifactStore:
    root: Path

    def save(self, run: RunContext, effect: Effect) -> str:
        folder = self.root / run.instance_id / run.run_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{effect.kind}-{uuid.uuid4().hex[:8]}.txt"
        content, _ = redact_text(effect.artifact)
        path.write_text(content, encoding="utf-8", newline="")
        return path.resolve().as_uri()


@dataclass(frozen=True)
class WriteGuard:
    modes: ModeStore
    kill_switch: KillSwitch
    artifacts: ArtifactStore

    def execute[T](
        self, run: RunContext, effect: Effect, action: Callable[[], T]
    ) -> Executed[T] | Proposed:
        if run.repo != effect.repo:
            raise FraguaError(f"la corrida es de `{run.repo}` y el efecto apunta a `{effect.repo}`")
        detail = {"kind": effect.kind.value, "summary": effect.summary}
        try:
            self.kill_switch.ensure_inactive()
        except KillSwitchActive as exc:
            run.emit("effect_rejected", {**detail, "reason": str(exc)})
            raise
        if self.modes.mode_of(effect.repo) is not Mode.NORMAL:
            link = self.artifacts.save(run, effect)
            run.emit("effect_proposed", {**detail, "artifact": link})
            return Proposed(link)
        # La traza va antes del efecto: si no se puede auditar, no se ejecuta.
        run.emit("effect_started", detail)
        try:
            value = action()
        except BaseException as exc:
            run.emit("effect_failed", {**detail, "error": type(exc).__name__})
            raise
        run.emit("effect_executed", detail)
        return Executed(value)
