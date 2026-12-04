# Feature Request: FR-FSM-021 Sample CLI app for the in-process engine

**Priority:** LOW
**Type:** Feature
**Status:** Implemented (PR pending)
**Effort:** 0.5 day
**Requested:** 2026-12-03

## Summary

Add `examples/in_process_cli/`: a small interactive command-line app
that runs a state machine in its own process with the FR-FSM-020 API
(released in 1.1.0). The user types commands; the app posts them as
events; the machine prints what happened. No control socket, no second
process.

## Value Statement

Someone evaluating 1.1.0 can run one file and see the in-process engine
work end to end, instead of piecing it together from the README snippet.

## Problem

The README "Embedding the Engine" snippet posts one event before start
and exits. It does not show the parts a real host needs:

- delivering events from another thread (`post_threadsafe()`),
- giving actions access to host objects (`services`),
- ending the run cleanly (terminal state, end of input, `stop()`).

Every other example in `examples/` uses the control socket and the
`statemachine` CLI.

## Proposed Solution

```
examples/in_process_cli/
  README.md
  app.py                 # the host, ~60 lines
  door.yaml              # the machine
  actions/say_action.py  # custom action that prints via services
```

**Machine (`door.yaml`):** a door with states `closed`, `open`,
`locked` and terminal `stopped` (one of the engine's built-in terminal
states). Events: `open`, `close`, `lock`, `unlock`, `quit`. `quit`
goes from every state to `stopped`. Each of `closed`, `open` and
`locked` has a `say` entry action with message `"door is
{current_state}"`. The engine runs actions only on entering a state
(transitions have none), and stops on reaching `stopped` before running
that state's actions, so `stopped` has no action: the host prints `bye`
after the run ends.

**Action (`say_action.py`):** `SayAction.execute()` calls
`context["services"]["out"](message)` and returns `None`. This shows
`services` without the example depending on stdout directly.

**Host (`app.py`):**

1. Build `StateMachineEngine(machine_name="door",
   control_socket=False, actions_root=<actions dir>,
   services={"out": print})` and `await load_config(door.yaml)`.
2. Start `execute_state_machine()` as a task and yield once so the
   engine is running before any thread posts.
3. Start a daemon thread that reads stdin line by line and calls
   `engine.post_threadsafe(line.strip())` for each non-empty line. On
   end of input it posts `quit`. It stops reading after posting `quit`,
   and treats `RuntimeError` from `post_threadsafe()` (engine already
   exited) as the signal to stop.
4. Await the task; the run ends when the machine reaches `stopped`.
   On Ctrl-C, `await engine.stop()` and await the task. Then print
   `bye`.

Example session:

```
$ python examples/in_process_cli/app.py
door is closed
open
door is open
lock
close
door is closed
lock
door is locked
quit
bye
```

(Typed lines shown unindented; there is no prompt, so output from the
reader thread and the engine cannot interleave.)

An event with no transition from the current state (`lock` while open)
prints nothing.

The host sets the `statemachine_engine` logger to `ERROR`. Without it,
Python prints the engine's warnings to stderr, and with no monitoring
socket listening the engine warns several times per state change,
burying the door's output in a terminal.

## Acceptance Criteria

TDD: the test is committed failing before the example exists.

- [x] AC-01: `tests/examples/test_in_process_cli.py` runs `app.py` as a
  subprocess (`sys.executable`, temporary working directory) with stdin
  `open\nclose\nlock\nquit\n` and asserts exit code 0 and that stdout
  contains, in order, `door is open`, `door is closed`, `door is
  locked`, and ends with `bye`. (The opening `door is closed` is not
  asserted: with piped input the first command can arrive before the
  engine's first pass, which then skips the initial state's action.)
- [x] AC-02: Same test with stdin that ends without `quit` (EOF):
  exit code 0, last line `bye`.
- [x] AC-03: No file matching `/tmp/statemachine-control-door*.sock`
  exists after either run.
- [x] AC-04: The app uses only the public 1.1.0 API (`post_threadsafe`,
  `control_socket`, `services`, `stop`, `execute_state_machine`); no
  engine changes.
- [x] AC-05: `examples/in_process_cli/README.md` explains how to run it
  and which API each part demonstrates; the README "Embedding the
  Engine" section links to it.
- [x] AC-06: CHANGELOG "Unreleased" entry. No version bump: examples
  are not part of the published package.

## Non-goals

- No engine changes. If the example exposes an engine bug, it becomes
  its own FR.
- No web UI, database or multi-machine features. (A run leaves no
  files in the working directory.)
- No command history, help screen or argument parsing.

## Alternatives Considered

- **Extend the README snippet:** keeps one place to read, but a
  threaded stdin reader is too long for a README and would not be
  tested.
- **Use the `log` action instead of a custom action:** avoids the
  extra file, but `log` writes to the database and Python logging, not
  to stdout, and would not show `services`.
- **Read stdin with `run_in_executor` instead of a thread:** simpler,
  but then the example would use `post()` and not show
  `post_threadsafe()`, the part hosts with SDK callbacks need.

## Implementation Status

- RED `a7fdc29`: `tests/examples/test_in_process_cli.py` (AC-01..03).
- GREEN: `examples/in_process_cli/` (app.py, door.yaml,
  actions/say_action.py, README.md); README link; CHANGELOG.
- Decision: host quiets engine warnings (see Host). The repeated
  "socket not connected" warnings when nothing is monitoring are engine
  behaviour; out of scope here.

## Related

- `feature-requests/FR-FSM-020-in-process-engine.md` (the API, 1.1.0)
- README "Embedding the Engine"
- `examples/timeout_demo/`, `examples/simple_worker/` (socket-based
  examples)
