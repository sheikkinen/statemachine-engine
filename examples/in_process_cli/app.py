"""FR-FSM-021: a keyboard-driven state machine running in this process.

Run:  python examples/in_process_cli/app.py
Type: open, close, lock, unlock, quit (or end input with Ctrl-D).
"""

import asyncio
import logging
import sys
import threading
from pathlib import Path

from statemachine_engine.core.engine import StateMachineEngine

HERE = Path(__file__).parent


def read_commands(engine: StateMachineEngine) -> None:
    """Post each typed line as an event; post ``quit`` at end of input."""
    try:
        for line in sys.stdin:
            command = line.strip()
            if command:
                engine.post_threadsafe(command)
            if command == "quit":
                return
        engine.post_threadsafe("quit")
    except RuntimeError:
        return  # engine already exited


async def main() -> None:
    # No monitoring socket is listening, so the engine warns on every
    # state change; keep the terminal for the door's own output.
    logging.getLogger("statemachine_engine").setLevel(logging.ERROR)
    engine = StateMachineEngine(
        machine_name="door",
        control_socket=False,
        actions_root=str(HERE / "actions"),
        services={"out": lambda text: print(text, flush=True)},
    )
    await engine.load_config(str(HERE / "door.yaml"))

    run = asyncio.create_task(engine.execute_state_machine())
    await asyncio.sleep(0)
    threading.Thread(target=read_commands, args=(engine,), daemon=True).start()

    try:
        await run
    except asyncio.CancelledError:
        await engine.stop()
        await run
    print("bye", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("bye", flush=True)
