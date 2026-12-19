"""Registro de corridas vivas y parada ordenada al activarse el kill switch."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from fragua.modes.kill_switch import KillSwitch
from fragua.obs.trace import RunContext


@dataclass(frozen=True)
class RunHooks:
    """Pasos de la parada, en el orden en que se ejecutan."""

    cancel: Callable[[], None]
    checkpoint: Callable[[], None]
    release_lease: Callable[[], None]


@dataclass
class RunRegistry:
    _runs: dict[str, tuple[RunContext, RunHooks]] = field(
        default_factory=dict[str, tuple[RunContext, RunHooks]], init=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def register(self, run: RunContext, hooks: RunHooks) -> None:
        with self._lock:
            self._runs[run.run_id] = (run, hooks)

    def finish(self, run_id: str) -> None:
        with self._lock:
            self._runs.pop(run_id, None)

    def stop_all(self, reason: str) -> None:
        """Detiene todas las corridas. Un paso que falla se registra y no frena a los demás."""
        with self._lock:
            runs = list(self._runs.values())
            self._runs.clear()
        for run, hooks in runs:
            failures: list[str] = []
            for name, step in (
                ("cancel", hooks.cancel),
                ("checkpoint", hooks.checkpoint),
                ("release_lease", hooks.release_lease),
            ):
                try:
                    step()
                except Exception as exc:  # noqa: BLE001 - se registra en la traza, abajo
                    failures.append(f"{name}: {type(exc).__name__}: {exc}")
            run.emit("run_stopped", {"reason": reason, "failures": list(failures)})


@dataclass(frozen=True)
class KillSwitchWatcher:
    """Cada instancia corre uno: así una activación hecha en otro proceso también la detiene."""

    kill_switch: KillSwitch
    registry: RunRegistry
    interval_seconds: float = 1

    def poll_once(self) -> bool:
        reason = self.kill_switch.active_reason()
        if reason is None:
            return False
        self.registry.stop_all(reason)
        return True

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(self.interval_seconds):
            self.poll_once()
