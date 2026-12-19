from pathlib import Path

from fragua.obs.trace import RunContext, TraceSink
from tests.fakes import FakeClock

SHA = "a" * 40


def make_run(
    sink: TraceSink,
    clock: FakeClock,
    *,
    repo: str | None = "org/a",
    issue: int | None = 12,
    instance_id: str = "central",
    run_id: str = "run-1",
) -> RunContext:
    return RunContext(
        sink=sink,
        clock=clock,
        instance_id=instance_id,
        config_sha=SHA,
        run_id=run_id,
        role="coder",
        repo=repo,
        issue=issue,
    )


def replace_in(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
