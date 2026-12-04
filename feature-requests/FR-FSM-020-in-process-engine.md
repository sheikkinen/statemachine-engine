# Feature Request: FR-FSM-020 In-process engine: post events without a control socket

**Priority:** MEDIUM
**Type:** Enhancement
**Status:** Phase 1 released (1.1.0 on PyPI, PR #3); Phase 2 in csap. Judgement: `FR-FSM-020-in-process-engine.judgement.md`
**Effort:** Phase 1 (this repo) 1–2 days; Phase 2 (csap consumer) 3–5 days plus verification
**Requested:** 2026-12-03

## Summary

Let a host application run `StateMachineEngine` as an asyncio task in its
own process and deliver events with a method call, `engine.post(...)`,
instead of a Unix DGRAM datagram to the control socket. The control
socket stays available and stays the default, so the `statemachine` CLI
and multi-machine setups behave as today.

This FR covers two phases:

- **Phase 1 (this repo):** the embedding API. Behaviour-neutral: same
  tick, same one-event-per-iteration rule.
- **Phase 2 (csap):** the first consumer moves its call worker from two
  processes (engine CLI + bridge) to one. Recorded here as the
  consumer contract and acceptance criteria. The csap change is planned
  as its own FR in that repo and references this one.

An event-driven loop (no fixed tick, deadline wake-ups, in-order
processing of all queued events) is **Phase 3** and is out of scope.

## Value Statement

Applications that host the engine next to their own I/O, csap first, drop
a process boundary, a JSON wire format and a 4096-byte message limit,
and can test the FSM with events posted directly in a test.

## Problem

The engine's only inbox is the control socket. `execute_state_machine()`
reads at most one datagram per loop iteration (`_check_control_socket`,
`recvfrom(4096)`), runs the current state's actions, and sleeps 50 ms
(500 ms when idle in `waiting`, FR-FSM-019). Any producer of events must
therefore be a socket client, even when it lives in the same process.

csap shows the cost:

1. **Two processes per call worker.** The csap supervisor starts
   `statemachine <cfg> --control-socket-prefix …` and `server_fsm.py`
   (the audio bridge) for each worker slot (`services/supervisor.py`,
   two `subprocess.Popen` calls). They exchange 43 event types and the
   bridge commands over per-worker sockets (`/tmp/nv-engine-N-*.sock`,
   `/tmp/nv-bridge-N.sock`). The csap C4 analysis names this seam as the
   place where most historical incidents lived.
2. **Self-IPC.** csap's `yamlgraph_async` action runs the LLM graph as an
   asyncio task *inside the engine process*, then reports
   `graph_continue` / `graph_done` by sending a datagram to that same
   process's control socket (`actions/real/yamlgraph_async_action.py`).
   The socket is used only to get an event into the engine's own inbox.
3. **Ordering gaps become product logic.** csap's `hold_gate` action has
   a role (`reissue`) whose docstring exists because "the engine reads
   one socket event before `graph_speaking` runs `voice_speak`; speech in
   that gap …". Phase 1–2 do not remove that gap (Phase 3 does), but they
   are a precondition for removing it.
4. **Testing.** Exercising a machine end to end requires a bound socket
   and a sender; there is no supported way to inject an event in-process.

The engine is already asyncio, actions are already `async`, and timeouts
are already asyncio tasks. Only the inbox is tied to a socket.

## Proposed Solution (Phase 1, this repo)

### 1. One dispatch path, two sources

Split `_check_control_socket()` into:

- `_receive_socket_event() -> dict | None`: non-blocking `recvfrom`,
  JSON decode, string-payload auto-parse (unchanged logic).
- `async _dispatch_event(event: dict)`: everything after decoding,
  unchanged: received-event log, `activity_log` realtime emit,
  `context["event_data"] = event`, `_apply_context_map`, then
  `process_event(event_type)`.

Socket events and posted events both go through `_dispatch_event`, so a
posted event produces exactly the context, logs and UI events a datagram
does today.

Exception handling stays as today and applies to both sources: the
broad `except` in `_check_control_socket` currently also catches
exceptions raised by `process_event` (logged at debug). That wrapper
moves to the loop's call of `_dispatch_event`, so a posted event fails
the same way a datagram does. Tightening that silent catch is out of
scope (separate FR).

### 2. `post()` and `post_threadsafe()`

```python
engine.post("transcribed", {"text": "..."})          # on the engine's loop
engine.post_threadsafe("transcribed", {"text": "..."})  # from any thread (SDK callbacks)
```

- The event dict has the wire shape `{"type": ..., "payload": ...}`.
- `payload` must be a `dict`; omitting it means `{}`. Anything else,
  including `None`, raises `TypeError` at the call. The JSON-string auto-parse is a wire-format
  concern and stays in `_receive_socket_event` only (normalize at the
  boundary).
- The inbox is an `asyncio.Queue` created in `__init__` (no loop binding
  needed on Python ≥ 3.10).
- `post_threadsafe` uses `loop.call_soon_threadsafe(inbox.put_nowait, …)`
  on the loop captured when `execute_state_machine()` starts. Before
  start and after the loop exits (terminal state, `stop()`, exception)
  it raises `RuntimeError` (a post with no consumer is a host bug, not
  a silent drop).
- Socket string-payload parsing is unchanged from 1.0.91, including
  dropping scalar string payloads such as `"42"`; malformed datagrams
  are logged and dropped.
- `post()` called before start is allowed and queued; the first loop
  iteration picks it up.

### 3. Loop: same tick, same one-event rule

Per iteration, take **at most one** event: first from the inbox, else
from the socket (if enabled). Then actions, then the existing sleep. No
early wake on `post()` in Phase 1. Posted-event pickup latency is
therefore the same as for a datagram today (uniform on `[0, tick]`,
FR-FSM-019 measurements). Keeping this identical is what makes Phase 2
a behaviour-neutral move for csap; the latency gain belongs to Phase 3.

Ordering between the two sources when both are enabled is: inbox first.
This is documented, not promised to be FIFO across sources. A constant
stream of posts delays socket events. Events still queued when the loop
stops are not processed.

### 4. Optional control socket

Constructor flag `control_socket: bool = True`. When `False`,
`_create_control_socket()` is skipped, no socket file is created and
`_receive_socket_event()` returns `None`. The CLI keeps the default.
The realtime **event** socket (`event_socket_path`, monitor UI) is
unchanged in both modes.

### 5. Services for actions

Constructor argument `services: dict[str, Any] | None = None`, exposed as
`context["services"]` before each pluggable action runs, the same way
`context["config"]` and `context["queue"]` are set today in
`_execute_pluggable_action`. `BaseAction` and `ActionLoader` do not
change. Hosts put in-process ports there (csap: the bridge port and
`engine` itself, so an action can `post`).

### 6. `stop()`

`async stop()`: sets `is_running = False` only. The loop exits at its
next `while` check and `execute_state_machine()` runs the existing exit
path (`_cleanup_sockets`, which also cancels timeout tasks, and
`_delete_machine_state`). `stop()` never calls cleanup itself, so there
is no double cleanup. It is idempotent. A host awaits the
`execute_state_machine()` task after calling it.

Today nothing sets `is_running = False` and the exit path is not in a
`finally`: if the loop raises, the control socket file and timeout
tasks leak. Phase 1 wraps the loop in `try/finally` so the exit path
runs on terminal state, `stop()` and exception alike. Phase 2 (AC-13)
depends on this.

`stop()` before `execute_state_machine()` started (config loaded, loop
never run) runs `_cleanup_sockets()` directly, since no loop will.

### 7. Non-goals in Phase 1

- No change to tick lengths, idle detection or action run policy.
- No observer/plugin interface for realtime events (the event socket is
  enough for csap; YAGNI).
- `send_event` (machine-to-machine over sockets) and the database job
  queue are untouched.

Release as **1.1.0** (minor: additive API, defaults unchanged).

## Consumer contract and plan (Phase 2, csap)

Recorded so the csap FR can cite it; implemented in the csap repo.

- The engine runs as an asyncio task in `server_fsm.py`'s lifespan with
  `control_socket=False`, the same config and machine name as today, and
  `services={"bridge": <in-process port>, "engine": engine}`.
- Bridge commands: `voice_speak` and the other bridge-command actions
  call the in-process port, which invokes the same handler dispatch that
  `BridgeListener` invokes today (the handlers and their threading are
  unchanged). Bridge results reach the FSM via `post` / `post_threadsafe`
  instead of `FsmEventSender`.
- `yamlgraph_async` posts `graph_continue` / `graph_done` / failure
  events with `engine.post` instead of a datagram to its own process.
- The supervisor starts **one** process per worker slot; `release_worker`
  and the reaper kill one process. Per-worker engine control sockets and
  the bridge socket disappear; the shared events socket for the monitor
  stays.
- If the engine task ends (exception or terminal state) the worker
  process exits, so the supervisor reaps and respawns it as today.
- The bridge holds no routing state (existing csap rule): in one process
  it only *posts events* and the FSM only *calls the port*; neither reads
  the other's state directly.

## Acceptance Criteria

### Phase 1 (this repo, TDD: each test committed RED first)

- [x] AC-01: A posted event and the same event sent as a datagram produce
  the same transition, the same `context["event_data"]`, the same
  `context_map` promotion and the same `activity_log` realtime emit
  (one parametrized test over both sources).
- [x] AC-02: Two posted events are processed in post order, one per loop
  iteration.
- [x] AC-03: `post_threadsafe` from a non-loop thread delivers the event;
  calling it before `execute_state_machine()` starts raises
  `RuntimeError`; `post` with a non-dict payload raises `TypeError`.
- [x] AC-04: With `control_socket=False` no socket file is created and
  the machine runs to a terminal state driven only by `post`.
- [x] AC-05: `context["services"]` is visible to a pluggable action and
  is absent when no services were given.
- [x] AC-06: `stop()` ends the loop, cancels timeout tasks, removes the
  control socket file when one exists, and is idempotent. The same
  cleanup runs when the loop raises (try/finally) and when `stop()` is
  called before the loop started.
- [x] AC-07: Existing suite passes unchanged; the `statemachine` CLI
  needs no new flags and behaves as before.
- [x] AC-08: README gains an "Embedding the engine" section with a
  minimal host example; CHANGELOG entry; released as 1.1.0 on PyPI.

### Phase 2 (csap, verified in the csap FR)

- [ ] AC-09: One process per worker slot; no `/tmp/nv-engine-*` or
  `/tmp/nv-bridge-*` sockets are created; monitor UI still shows every
  worker.
- [ ] AC-10: Same FSM transition paths as before on the scripted
  conversation fixtures (`tests/integration/conversation-tester.sh`):
  the path, not only the end state, is compared.
- [ ] AC-11: No blocking work on the shared loop: an L1 test runs a
  scripted call with asyncio debug mode (`slow_callback_duration` 0.1 s)
  and fails on any slow-callback warning; anything it finds (for example
  call-record `fsync`, synchronous SDK calls) moves to `to_thread`.
- [ ] AC-12: Persona suite and the HP-35 black-box call pass on TEST; a
  load run at full pool size shows no audio underruns attributable to
  the change and per-worker memory no higher than before.
- [ ] AC-13: When the engine task ends (terminal state or an exception
  escaping `execute_state_machine`) the worker process exits and the
  supervisor respawns the slot. Note: a failing *action* does not end
  the task, because `_execute_pluggable_action` converts action
  exceptions into an `error` event; the test must use an exception that
  escapes the loop (e.g. `process_event` patched to fail on the startup
  `start` event; failures during posted or socket dispatch are caught
  and logged) and a terminal-state path.

## Alternatives Considered

- **Keep the socket, add a fast path in csap only** (call
  `engine.process_event` from inside an action). Bypasses
  `_dispatch_event` (no `event_data`, no `context_map`, no UI emit) and
  re-enters the engine from inside an action. Rejected.
- **Go straight to an event-driven loop.** Bigger gain, but csap's 11
  `repeatable` actions assume per-tick polling; changing the inbox and
  the loop semantics at once makes regressions impossible to attribute.
  Kept as Phase 3.
- **Replace the engine with a voice framework's pipeline (Pipecat).**
  Evaluated in csap (VBOT-224 design). An embeddable engine is needed in
  that future too (as a pipeline component owning call lifecycle), so
  this FR is useful either way.

## Risks

- **Loss of isolation inside the worker.** Today a blocking call in an
  action stalls only the engine; in one process it stalls audio I/O.
  Mitigated by AC-11.
- **Synchronous SQLite in `_update_machine_state`.** Runs only when a
  `job_model` is in context. csap does not use one (its context sweep
  lists `job_model` only to remove it); hosts that do should know the
  write now shares their loop.
- **Version skew in csap.** csap's `uv.lock` pins 1.0.90, which lacks the
  FR-FSM-019 idle-tick fix (up to ~476 ms event pickup in non-`waiting`
  states after 5 s quiet). Moving to 1.1.0 also brings that fix, which
  changes latency on its own. The csap FR should take 1.0.91 first, or
  measure the two changes separately.

## Related

- FR-FSM-019 (idle-tick precedence; tick bounds event pickup latency)
- FR-FSM-009 / FR-FSM-011 (action idempotency per state entry; unchanged)
- `src/statemachine_engine/core/engine.py`: `_check_control_socket`,
  `execute_state_machine`, `_execute_pluggable_action`
- csap: `services/supervisor.py`, `server_fsm.py`,
  `services/bridge_listener.py`, `services/fsm_event_sender.py`,
  `actions/real/yamlgraph_async_action.py`,
  `docs/2026-11-27-vbot224-smart-turn-design.md`

## Provenance

Found during a cross-repo architecture review from the csap repo
(2026-12-03), reading `engine.py` and the csap worker wiring end to end.
Filed from outside this repo; no code changed.
