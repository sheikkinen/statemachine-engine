# In-process CLI example (FR-FSM-021)

A door you open, close and lock from the keyboard. The state machine runs
inside this Python process: no control socket, no `statemachine` CLI, no
second process.

## Run

```bash
pip install statemachine-engine   # 1.1.0 or later
python examples/in_process_cli/app.py
```

Type one command per line: `open`, `close`, `lock`, `unlock`, `quit`.
End of input (Ctrl-D) and Ctrl-C also end the run.

```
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

`lock` while the door is open has no transition, so nothing happens.

## What each part shows

| File | API |
|------|-----|
| `app.py` | `StateMachineEngine(control_socket=False, services=...)`, `execute_state_machine()` as a task, `post_threadsafe()` from a stdin thread, `stop()` on Ctrl-C |
| `actions/say_action.py` | a custom action using a host object via `context["services"]` |
| `door.yaml` | entry actions per state; `quit` from any state to the built-in terminal state `stopped` |

Notes:

- The reader thread starts only after the engine task is running;
  `post_threadsafe()` raises `RuntimeError` before start and after exit.
- Actions run on entering a state. The run ends on reaching `stopped`
  before its actions would run, so the host prints `bye` itself.
- The host sets the `statemachine_engine` logger to `ERROR`. With no
  monitoring socket listening, the engine otherwise warns on every state
  change.
