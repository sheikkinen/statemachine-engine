"""FR-FSM-021: in-process CLI example runs end to end."""

import glob
import subprocess
import sys
from pathlib import Path

APP = Path(__file__).parents[2] / "examples" / "in_process_cli" / "app.py"


def _run(stdin: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(APP)],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=30,
    )


def _in_order(lines: list[str], expected: list[str]) -> bool:
    it = iter(lines)
    return all(any(line == want for line in it) for want in expected)


def _no_control_socket() -> bool:
    return not glob.glob("/tmp/statemachine-control-door*.sock")


def test_commands_drive_the_machine_until_quit(tmp_path):
    result = _run("open\nclose\nlock\nquit\n", tmp_path)

    lines = result.stdout.splitlines()
    assert result.returncode == 0, result.stderr
    assert _in_order(lines, ["door is open", "door is closed", "door is locked"])
    assert lines[-1] == "bye"
    assert _no_control_socket()


def test_end_of_input_without_quit_ends_cleanly(tmp_path):
    result = _run("open\n", tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "bye"
    assert _no_control_socket()
