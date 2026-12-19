import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest

from fragua.obs.events import InvalidTraceEvent
from fragua.obs.redact import redact, redact_text
from fragua.obs.trace import CrossPartitionWrite, JsonlTraceSink, read_traces
from tests.fakes import FakeClock, MemoryTraceSink
from tests.helpers import make_run

TOKEN = "ghs_" + "a1B2" * 9


def no_problems(kind: str, location: str) -> None:
    pytest.fail(f"{kind} en {location}")


@pytest.mark.scenario("OBS-001-S1")
@pytest.mark.parametrize("missing", ["instance_id", "model", "config_sha", "cost_usd"])
def test_incomplete_event_is_rejected(
    tmp_path: Path, sink: MemoryTraceSink, clock: FakeClock, missing: str
) -> None:
    fields = make_run(sink, clock).emit("x").model_dump()
    del fields[missing]
    with pytest.raises(InvalidTraceEvent, match=missing):
        JsonlTraceSink(tmp_path, "central").emit(fields)
    assert not list(tmp_path.iterdir())


@pytest.mark.scenario("OBS-002-S1")
def test_two_instances_write_at_once_without_losing_events(
    tmp_path: Path, clock: FakeClock
) -> None:
    runs = [
        make_run(JsonlTraceSink(tmp_path, name), clock, instance_id=name)
        for name in ("central", "hotfix-1")
    ]

    def tick(n: int) -> None:
        runs[n % 2].emit("tick", {"n": n})

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(tick, range(100)))
    events = list(read_traces(tmp_path, no_problems))
    assert sorted(str(event.data["n"]) for event in events) == sorted(map(str, range(100)))
    for name in ("central", "hotfix-1"):
        lines = (tmp_path / name / "org__a" / "run-1.jsonl").read_text("utf-8").splitlines()
        assert {json.loads(line)["instance_id"] for line in lines} == {name}
        assert len(lines) == 50


def test_writing_to_another_partition_is_rejected(tmp_path: Path, clock: FakeClock) -> None:
    run = make_run(JsonlTraceSink(tmp_path, "central"), clock, instance_id="otra")
    with pytest.raises(CrossPartitionWrite):
        run.emit("x")


@pytest.mark.parametrize("run_id", ["../x", "..", "a/b", "a\\b", "a.", ""])
def test_ids_cannot_escape_the_partition(tmp_path: Path, clock: FakeClock, run_id: str) -> None:
    with pytest.raises(InvalidTraceEvent):
        make_run(JsonlTraceSink(tmp_path, "central"), clock, run_id=run_id).emit("x")


@pytest.mark.scenario("OBS-003-S1")
def test_cost_is_consolidated_across_instances(tmp_path: Path, clock: FakeClock) -> None:
    for name in ("central", "hotfix-1"):
        make_run(JsonlTraceSink(tmp_path, name), clock, instance_id=name).emit(
            "model_call", model="m", cost_usd=Decimal("0.1")
        )
    total = sum((e.cost_usd for e in read_traces(tmp_path, no_problems)), Decimal(0))
    assert total == Decimal("0.2")


@pytest.mark.scenario("CFG-003-S1")
def test_unknown_version_is_skipped_and_reported(tmp_path: Path, clock: FakeClock) -> None:
    make_run(JsonlTraceSink(tmp_path, "central"), clock).emit("x")
    path = tmp_path / "central" / "org__a" / "run-1.jsonl"
    newer = json.loads(path.read_text("utf-8")) | {"schema_version": 2}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(newer) + "\n" + '{"cortada":\n{}\n')
    problems: list[tuple[str, str]] = []
    events = list(read_traces(tmp_path, lambda kind, at: problems.append((kind, at))))
    assert len(events) == 1
    assert problems == [
        ("unsupported_schema_version", f"{path}:2"),
        ("corrupt_trace_line", f"{path}:3"),
        ("invalid_trace_event", f"{path}:4"),
    ]


@pytest.mark.scenario("OBS-004-S1")
def test_token_in_a_log_is_masked(tmp_path: Path, clock: FakeClock) -> None:
    run = make_run(JsonlTraceSink(tmp_path, "central"), clock)
    run.emit("ci_log", {"log": [f"remote: https://x:{TOKEN}@github.com"], TOKEN: 1})
    raw = (tmp_path / "central" / "org__a" / "run-1.jsonl").read_text("utf-8")
    assert TOKEN not in raw
    assert "[REDACTED:" in raw
    events = list(read_traces(tmp_path, no_problems))
    assert [event.event for event in events] == ["ci_log", "secret_redacted"]


@pytest.mark.parametrize(
    "secret",
    [
        TOKEN,
        "github_pat_" + "x1" * 20,
        "sk-ant-api03-" + "Zz9_" * 8,
        "AKIA" + "ABCD1234" * 2,
        "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\nabc\n-----END RSA PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----\nlog-cortado",
    ],
)
def test_known_secret_formats_are_masked(secret: str) -> None:
    text, kinds = redact_text(f"antes {secret} después")
    assert secret not in text
    assert text.startswith("antes ")
    assert kinds


def test_assignments_are_masked_and_code_is_not() -> None:
    assert redact_text("DB_PASSWORD=supersecreto1")[0] == "DB_PASSWORD=[REDACTED:assignment]"
    for harmless in ("input_tokens: 1200000000", "el token venció", "postgres://localhost:5432/x"):
        assert redact(harmless) == (harmless, ())
