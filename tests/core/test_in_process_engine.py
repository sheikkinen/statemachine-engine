"""
FR-FSM-020: in-process engine - post events without a control socket.

A host runs StateMachineEngine as an asyncio task and delivers events with
engine.post() / engine.post_threadsafe(). Posted events take the same
dispatch path as control-socket datagrams, one event per loop iteration.
"""

import asyncio
import json
import socket
import threading
import uuid
from pathlib import Path

import pytest
import yaml

import statemachine_engine.core.engine as engine_module
from statemachine_engine.core.engine import StateMachineEngine

MACHINE = "fr020"

CONFIG = {
    "metadata": {"name": "fr020"},
    "initial_state": "waiting",
    "events": {
        "go": {"context_map": {"user_text": "payload.text"}},
        "next": {},
        "finish": {},
    },
    "transitions": [
        {"from": "waiting", "to": "running", "event": "go"},
        {"from": "waiting", "to": "completed", "event": "timeout(30)"},
        {"from": "running", "to": "running2", "event": "next"},
        {"from": "running2", "to": "completed", "event": "finish"},
    ],
    "actions": {},
}


def _socket_path(eng: StateMachineEngine) -> Path:
    return Path(f"{eng.control_socket_prefix}-{MACHINE}.sock")


async def _make_engine(tmp_path, config=None, **kwargs) -> StateMachineEngine:
    cfg = tmp_path / "machine.yaml"
    cfg.write_text(yaml.safe_dump(config or CONFIG))
    # AF_UNIX paths are length-limited; pytest's tmp_path is too long on macOS.
    prefix = f"/tmp/fr020-{uuid.uuid4().hex[:8]}"
    eng = StateMachineEngine(
        machine_name=MACHINE, control_socket_prefix=prefix, **kwargs
    )
    await eng.load_config(str(cfg))
    return eng


async def _run_ticks(eng, monkeypatch, ticks: int) -> list[str]:
    """Run the main loop for at most `ticks` iterations; return state per tick."""
    states: list[str] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(duration):
        # Timeout tasks share asyncio.sleep; only loop ticks are counted.
        if duration not in (0.05, 0.5):
            return await real_sleep(duration)
        states.append(eng.current_state)
        if len(states) >= ticks:
            eng.is_running = False
        await real_sleep(0)

    monkeypatch.setattr(engine_module.asyncio, "sleep", fake_sleep)
    await eng.execute_state_machine({})
    return states


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["socket", "post"])
async def test_posted_and_datagram_events_dispatch_identically(
    tmp_path, monkeypatch, source
):
    """AC-01: same transition, event_data, context_map and activity_log."""
    eng = await _make_engine(tmp_path)
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        eng, "_emit_realtime_event", lambda t, p: emitted.append((t, p))
    )
    event = {"type": "go", "payload": {"text": "hi"}}
    if source == "socket":
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        client.sendto(json.dumps(event).encode("utf-8"), str(_socket_path(eng)))
        client.close()
    else:
        eng.post("go", {"text": "hi"})

    states = await _run_ticks(eng, monkeypatch, 1)

    assert states == ["running"]
    assert eng.context["event_data"] == event
    assert eng.context["user_text"] == "hi"
    assert (
        "activity_log",
        {
            "message": "📥 Received go",
            "level": "info",
            "type": "go",
            "payload_keys": ["text"],
        },
    ) in emitted


@pytest.mark.asyncio
async def test_posted_events_processed_in_order_one_per_iteration(
    tmp_path, monkeypatch
):
    """AC-02"""
    eng = await _make_engine(tmp_path, control_socket=False)
    eng.post("go", {"text": "a"})
    eng.post("next")

    states = await _run_ticks(eng, monkeypatch, 2)

    assert states == ["running", "running2"]


def test_post_threadsafe_before_start_raises():
    """AC-03"""
    eng = StateMachineEngine(machine_name=MACHINE, control_socket=False)
    with pytest.raises(RuntimeError):
        eng.post_threadsafe("go", {"text": "hi"})


@pytest.mark.asyncio
async def test_post_threadsafe_from_other_thread_delivers(tmp_path, monkeypatch):
    """AC-03"""
    eng = await _make_engine(tmp_path, control_socket=False)
    real_sleep = asyncio.sleep
    ticks = 0

    async def fake_sleep(_duration):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            t = threading.Thread(
                target=eng.post_threadsafe, args=("go", {"text": "t"})
            )
            t.start()
            t.join()
        if eng.current_state == "running" or ticks > 20:
            eng.is_running = False
        await real_sleep(0)

    monkeypatch.setattr(engine_module.asyncio, "sleep", fake_sleep)
    await eng.execute_state_machine({})

    assert eng.current_state == "running"
    assert eng.context["user_text"] == "t"


@pytest.mark.asyncio
async def test_without_control_socket_runs_to_terminal_state_on_post(
    tmp_path, monkeypatch
):
    """AC-04"""
    eng = await _make_engine(tmp_path, control_socket=False)
    assert eng.control_socket is None
    assert not _socket_path(eng).exists()

    eng.post("go", {"text": "a"})
    eng.post("next")
    eng.post("finish")
    await _run_ticks(eng, monkeypatch, 10)

    assert eng.current_state == "completed"


PROBE_ACTION = """
from statemachine_engine.actions.base import BaseAction

class ProbeAction(BaseAction):
    async def execute(self, context):
        context["seen_services"] = context.get("services", "ABSENT")
        return None
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("services", [{"bridge": object()}, None])
async def test_services_visible_to_pluggable_action(
    tmp_path, monkeypatch, services
):
    """AC-05"""
    actions_dir = tmp_path / "actions"
    actions_dir.mkdir()
    (actions_dir / "probe_action.py").write_text(PROBE_ACTION)
    config = {**CONFIG, "actions": {"running": [{"type": "probe"}]}}
    eng = await _make_engine(
        tmp_path,
        config=config,
        control_socket=False,
        actions_root=str(actions_dir),
        services=services,
    )
    eng.post("go", {"text": "a"})

    await _run_ticks(eng, monkeypatch, 1)

    if services is None:
        assert eng.context["seen_services"] == "ABSENT"
        assert "services" not in eng.context
    else:
        assert eng.context["seen_services"] is services


@pytest.mark.asyncio
async def test_stop_ends_loop_and_cleans_up_idempotently(tmp_path):
    """AC-06"""
    eng = await _make_engine(tmp_path)
    assert _socket_path(eng).exists()
    task = asyncio.create_task(eng.execute_state_machine({}))
    await asyncio.sleep(0.1)
    timeout_task = eng.timeout_tasks["timeout(30)"]

    await eng.stop()
    await asyncio.wait_for(task, timeout=2)
    await eng.stop()

    # _timeout_handler absorbs CancelledError, so the task ends done, not cancelled.
    assert timeout_task.done()
    assert eng.timeout_tasks == {}
    assert eng.current_state == "waiting"
    assert not _socket_path(eng).exists()


@pytest.mark.asyncio
async def test_stop_after_exit_does_not_clean_up_again(tmp_path, monkeypatch):
    """Review round 3 P2: cleanup runs exactly once."""
    eng = await _make_engine(tmp_path)
    calls = []
    real_cleanup = eng._cleanup_sockets

    def counting_cleanup():
        calls.append(1)
        real_cleanup()

    monkeypatch.setattr(eng, "_cleanup_sockets", counting_cleanup)
    task = asyncio.create_task(eng.execute_state_machine({}))
    await asyncio.sleep(0.1)

    await eng.stop()
    await asyncio.wait_for(task, timeout=2)
    await eng.stop()

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_loop_exception_still_cleans_up(tmp_path, monkeypatch):
    """AC-06: exit path runs in a finally."""
    eng = await _make_engine(tmp_path)

    async def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(eng, "_execute_state_actions", boom)
    with pytest.raises(RuntimeError, match="boom"):
        await eng.execute_state_machine({})

    assert eng.timeout_tasks == {}
    assert not _socket_path(eng).exists()


@pytest.mark.asyncio
async def test_startup_context_exception_still_cleans_up(tmp_path):
    """Review round 4 P2: context setup runs inside the cleanup guard."""

    class ReadOnly(dict):
        def __setitem__(self, key, value):
            raise RuntimeError("read-only context")

    eng = await _make_engine(tmp_path)
    with pytest.raises(RuntimeError, match="read-only"):
        await eng.execute_state_machine(ReadOnly(host="x"))

    assert not _socket_path(eng).exists()
    with pytest.raises(RuntimeError):
        eng.post_threadsafe("go", {"text": "late"})


@pytest.mark.asyncio
async def test_stop_before_first_turn_does_not_start_machine(tmp_path, monkeypatch):
    """Review round 6 P1: a pre-start stop wins over a scheduled task."""
    config = {
        "initial_state": "waiting",
        "events": {"start": {}},
        "transitions": [{"from": "waiting", "to": "completed", "event": "start"}],
        "actions": {},
    }
    eng = await _make_engine(tmp_path, config)
    calls = []
    real_cleanup = eng._cleanup_sockets

    def counting_cleanup():
        calls.append(1)
        real_cleanup()

    monkeypatch.setattr(eng, "_cleanup_sockets", counting_cleanup)
    task = asyncio.create_task(eng.execute_state_machine({}))
    await eng.stop()
    await asyncio.wait_for(task, timeout=2)

    assert eng.current_state == "waiting"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_reload_after_terminal_exit_runs_again(tmp_path):
    """Review round 7 P1: load_config() after a finished run allows a new run."""
    config = {
        "initial_state": "waiting",
        "events": {"finish": {}},
        "transitions": [{"from": "waiting", "to": "completed", "event": "finish"}],
        "actions": {},
    }
    eng = await _make_engine(tmp_path, config)
    for _ in range(2):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        client.sendto(json.dumps({"type": "finish"}).encode(), str(_socket_path(eng)))
        client.close()

        await asyncio.wait_for(eng.execute_state_machine({}), timeout=5)

        assert eng.current_state == "completed"
        assert not _socket_path(eng).exists()
        await eng.load_config(str(tmp_path / "machine.yaml"))


@pytest.mark.asyncio
async def test_stop_before_start_removes_control_socket(tmp_path):
    """AC-06"""
    eng = await _make_engine(tmp_path)
    assert _socket_path(eng).exists()

    await eng.stop()

    assert not _socket_path(eng).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "datagram",
    [b"[1, 2]", b"\xff\xfe", b'"just a string"', b"[[]]", b"[[[]]]"],
    ids=["list", "utf8", "str", "decoder-recursion", "decoder-value"],
)
async def test_malformed_datagram_is_dropped_and_next_event_handled(
    tmp_path, monkeypatch, caplog, datagram
):
    """Review P1: receive boundary logs and continues, as before the split."""
    eng = await _make_engine(tmp_path)
    real_loads = json.loads

    def loads(text, *args, **kwargs):
        # Deep nesting (RecursionError) and an int digit cap (ValueError)
        # need inputs beyond macOS datagram limits, so they are simulated.
        if text == "[[]]":
            raise RecursionError("maximum recursion depth exceeded")
        if text == "[[[]]]":
            raise ValueError("Exceeds the limit for integer string conversion")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(engine_module.json, "loads", loads)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    client.sendto(datagram, str(_socket_path(eng)))
    client.sendto(
        json.dumps({"type": "go", "payload": {"text": "ok"}}).encode("utf-8"),
        str(_socket_path(eng)),
    )
    client.close()

    states = await _run_ticks(eng, monkeypatch, 2)

    assert states == ["waiting", "running"]
    assert any(
        r.levelname == "ERROR" and "control event" in r.getMessage().lower()
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, "x", ["a"]], ids=["none", "str", "list"])
async def test_post_rejects_explicit_non_dict_payload(tmp_path, payload):
    """Review P3: only omission means an empty payload."""
    eng = await _make_engine(tmp_path, control_socket=False)
    with pytest.raises(TypeError):
        eng.post("go", payload)


@pytest.mark.asyncio
async def test_post_without_payload_sends_empty_dict(tmp_path, monkeypatch):
    eng = await _make_engine(tmp_path, control_socket=False)
    eng.post("go")

    await _run_ticks(eng, monkeypatch, 1)

    assert eng.context["event_data"] == {"type": "go", "payload": {}}


@pytest.mark.asyncio
async def test_scalar_string_payload_datagram_dropped_as_before(tmp_path, monkeypatch):
    """Review round 2 P2: socket string-payload parsing unchanged from 1.0.91."""
    config = {
        **CONFIG,
        "transitions": [{"from": "waiting", "to": "completed", "event": "go"}],
    }
    eng = await _make_engine(tmp_path, config=config)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    client.sendto(
        json.dumps({"type": "go", "payload": "42"}).encode("utf-8"),
        str(_socket_path(eng)),
    )
    client.close()

    states = await _run_ticks(eng, monkeypatch, 1)

    assert states == ["waiting"]
    assert "event_data" not in eng.context


async def _post_from_thread(eng) -> BaseException | None:
    errors: list[BaseException] = []

    def target():
        try:
            eng.post_threadsafe("go", {"text": "late"})
        except BaseException as e:
            errors.append(e)

    t = threading.Thread(target=target)
    t.start()
    t.join()
    return errors[0] if errors else None


@pytest.mark.asyncio
async def test_post_threadsafe_after_terminal_state_raises(tmp_path, monkeypatch):
    """Review round 2 P3"""
    eng = await _make_engine(tmp_path, control_socket=False)
    for event in ("go", "next", "finish"):
        eng.post(event)
    await _run_ticks(eng, monkeypatch, 10)
    assert eng.current_state == "completed"

    assert isinstance(await _post_from_thread(eng), RuntimeError)


@pytest.mark.asyncio
async def test_post_threadsafe_after_stop_raises(tmp_path):
    """Review round 2 P3"""
    eng = await _make_engine(tmp_path, control_socket=False)
    task = asyncio.create_task(eng.execute_state_machine({}))
    await asyncio.sleep(0.1)
    await eng.stop()
    await asyncio.wait_for(task, timeout=2)

    assert isinstance(await _post_from_thread(eng), RuntimeError)
