"""
StateMachineEngine - YAML-driven finite state machine for event-based workflow processing

IMPORTANT: Changes via Change Management, see CLAUDE.md

The engine loads YAML configuration defining states, events, transitions, and actions, then executes
an async event loop processing state transitions. Actions are executed for each state using either
built-in handlers (log, sleep) or pluggable action classes loaded dynamically from src/actions/ via
the ActionLoader. The ActionLoader automatically discovers actions in nested directories (e.g.,
actions/ideator/) without requiring hardcoded imports. The system maintains execution context across
state changes and supports error recovery via wildcard transitions.

KEY FILES:
- config/walking_skeleton.yaml, config/face_changer.yaml - YAML state machine definitions
- src/state_machine/action_loader.py - Dynamic action discovery and loading
- src/actions/bash_action.py - Shell command execution action
- src/actions/ideator/*.py - Prompt ideation action modules
- src/queue/persistent_queue.py - Persistent job queue integration

KEY FUNCTIONS:
- load_config(yaml_path) - Load and validate YAML state machine configuration
- execute_state_machine(context) - Run async event loop with state transitions
- process_event(event, context) - Handle event and trigger state transition
- _execute_action(action_config) - Execute action defined in YAML configuration
- _execute_pluggable_action(type, config) - Load and execute pluggable action class via ActionLoader
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
from pathlib import Path
from typing import Any

import yaml

from ..utils.interpolation import interpolate_config, interpolate_value

logger = logging.getLogger(__name__)

# FR-FSM-020: distinguishes an omitted payload from an explicit None.
_NO_PAYLOAD: Any = object()


class EventSocketManager:
    """Manages Unix socket connection for real-time event emission"""

    RECONNECT_INTERVAL = 5.0  # seconds between reconnect attempts

    def __init__(self, socket_path: str = None):
        self.socket_path = socket_path or "/tmp/statemachine-events.sock"
        self.sock: socket.socket | None = None
        self.logger = logging.getLogger(__name__)
        self._last_connect_attempt = 0.0
        self._connect()

    def _connect(self):
        """Attempt to connect to Unix socket (non-blocking). Closes fd on failure."""
        self._last_connect_attempt = time.monotonic()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            sock.connect(self.socket_path)
            self.sock = sock
            self.logger.debug(f"Connected to event socket: {self.socket_path}")
        except Exception as e:
            sock.close()
            self.logger.debug(f"Event socket not available: {e}")
            self.sock = None

    def emit(self, event_data: dict) -> bool:
        """
        Emit event to socket. Returns True if successful, False otherwise.
        Attempts lazy reconnect (rate-limited) when socket is unavailable.
        Never blocks or raises exceptions.
        """
        if not self.sock:
            # Lazy reconnect with rate limiting
            now = time.monotonic()
            if now - self._last_connect_attempt >= self.RECONNECT_INTERVAL:
                self._connect()
            if not self.sock:
                self.logger.warning(
                    f"📭 Socket not connected, cannot emit: {event_data.get('type', 'unknown')}"
                )
                return False

        try:
            message = json.dumps(event_data).encode("utf-8")
            event_type = event_data.get("type", "unknown")
            machine_name = event_data.get("machine_name", "unknown")
            self.logger.info(
                f"📤 Emitting to Unix socket: {event_type} from {machine_name} ({len(message)} bytes)"
            )
            self.sock.send(message)
            self.logger.info(
                f"✅ Successfully emitted: {event_type} from {machine_name}"
            )
            return True
        except Exception as e:
            self.logger.warning(f"❌ Failed to emit event: {e}")
            self.logger.warning(
                f"   Event data was: {event_data.get('type', 'unknown')}"
            )
            # Try reconnect on next emit
            self._connect()
            return False


class StateMachineEngine:
    """
    Core state machine engine that loads YAML configuration and executes
    state-based workflows with event processing

    """

    def __init__(
        self,
        machine_name: str = None,
        actions_root: str = None,
        event_socket_path: str = None,
        control_socket_prefix: str = None,
        control_socket: bool = True,
        services: dict[str, Any] | None = None,
    ):
        self.config = None
        self.current_state = None
        self.context = {}
        self.actions = {}
        self.machine_name = machine_name
        self.config_name = None  # Configuration type for diagram mapping
        self.actions_root = actions_root  # Custom actions directory
        self.control_socket_prefix = (
            control_socket_prefix or "/tmp/statemachine-control"
        )  # Control socket prefix
        self.event_socket = EventSocketManager(
            socket_path=event_socket_path
        )  # NEW: Unix socket for real-time events
        self.control_socket: socket.socket | None = (
            None  # Control socket for receiving events
        )
        self._control_socket_enabled = control_socket
        self._services = services
        # FR-FSM-020: in-process inbox for post()/post_threadsafe()
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shut_down = False
        self.is_running = True
        self.propagation_count = 0  # Track frequency of job context propagation
        self.timeout_tasks: dict[
            str, asyncio.Task
        ] = {}  # Track active timeout tasks per state
        self._context_map_index: dict[
            str, dict[str, str]
        ] = {}  # NC-120: event → {ctx_key: payload_path}
        # FR-FSM-009: Action idempotency guard
        self._state_entry_gen: int = 0  # Incremented on each state transition
        self._completed_action_indices: set[int] = (
            set()
        )  # Reset on different-state transitions

    async def load_config(self, yaml_path: str) -> None:
        """Load state machine configuration from YAML file"""
        config_path = Path(yaml_path)
        if not config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {yaml_path}")

        with open(config_path) as f:
            self.config = yaml.safe_load(f)

        # Extract config name from file path for diagram mapping
        # This MUST match the diagram directory name (e.g., "controller.yaml" -> "controller")
        # The YAML 'name' field is just a human-readable label, not the config identifier
        self.config_name = (
            config_path.stem
        )  # e.g., "patient-records.yaml" -> "patient-records"

        # Set initial state
        self.current_state = self.config.get("initial_state", "waiting")

        # Set machine name from config if not provided in constructor
        if not self.machine_name:
            self.machine_name = self.config.get("metadata", {}).get(
                "machine_name", "unknown"
            )

        if self._control_socket_enabled:
            self._create_control_socket()
        self._shut_down = False

        # Register actions
        await self._register_actions()

        # NC-120: Build context_map index from events config
        self._context_map_index = self._build_context_map_index()

        logger.info(
            f"[{self.machine_name}] Loaded state machine config: {self.config.get('metadata', {}).get('name', 'Unknown')}"
        )
        logger.info(f"[{self.machine_name}] Machine name: {self.machine_name}")
        logger.info(f"[{self.machine_name}] Initial state: {self.current_state}")

    async def _register_actions(self) -> None:
        """Register action handlers - uses ActionLoader dynamically"""
        # Actions are loaded dynamically via ActionLoader when needed
        pass

    def _build_context_map_index(self) -> dict[str, dict[str, str]]:
        """Build event_name → {ctx_key: payload_path} index from YAML events config.

        Supports two YAML formats:
          events:                     # flat list (existing)
            - transcribed
            - speak_done

          events:                     # dict with context_map (new, NC-120)
            transcribed:
              context_map:
                user_utterance: payload.user_utterance
            speak_done: {}            # no promotion
        """
        raw_events = self.config.get("events", [])
        index: dict[str, dict[str, str]] = {}

        if isinstance(raw_events, list):
            # Flat list — no context_map for any event
            return index

        if isinstance(raw_events, dict):
            for event_name, event_cfg in raw_events.items():
                if isinstance(event_cfg, dict) and "context_map" in event_cfg:
                    index[event_name] = event_cfg["context_map"]

        return index

    def _apply_context_map(self, event_type: str, event: dict) -> None:
        """NC-120: Promote event payload fields to top-level context.

        Looks up context_map for this event_type. For each mapping,
        traverses the dot-path into the event dict and writes the value
        to a durable top-level context key.
        """
        mapping = self._context_map_index.get(event_type)
        if not mapping:
            return

        for ctx_key, payload_path in mapping.items():
            parts = payload_path.split(".")
            value = event
            for part in parts:
                if isinstance(value, dict):
                    value = value.get(part)
                else:
                    value = None
                    break
            if value is not None:
                self.context[ctx_key] = value
                logger.debug(
                    f"[{self.machine_name}] 📌 context_map: "
                    f"{ctx_key} = {str(value)[:80]}"
                )

    def _create_control_socket(self) -> None:
        """Create Unix socket for receiving control events"""
        socket_path = f"{self.control_socket_prefix}-{self.machine_name}.sock"

        try:
            # Remove stale socket file if it exists
            socket_path_obj = Path(socket_path)
            if socket_path_obj.exists():
                socket_path_obj.unlink()
                logger.debug(
                    f"[{self.machine_name}] Removed stale socket: {socket_path}"
                )

            # Create Unix DGRAM socket
            self.control_socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.control_socket.bind(socket_path)
            self.control_socket.setblocking(False)

            logger.info(
                f"[{self.machine_name}] Control socket listening on: {socket_path}"
            )

        except Exception as e:
            logger.error(f"[{self.machine_name}] Failed to create control socket: {e}")
            self.control_socket = None

    def post(self, event_type: str, payload: dict[str, Any] = _NO_PAYLOAD) -> None:
        """Queue an event from the engine's own event loop (FR-FSM-020).

        Posted events are dispatched exactly like control-socket datagrams,
        one per loop iteration, ahead of socket events.
        """
        self._inbox.put_nowait(self._make_event(event_type, payload))

    def post_threadsafe(
        self, event_type: str, payload: dict[str, Any] = _NO_PAYLOAD
    ) -> None:
        """Queue an event from any thread once execute_state_machine() runs."""
        loop = self._loop
        if loop is None or not self.is_running:
            raise RuntimeError(
                "post_threadsafe() requires a running execute_state_machine()"
            )
        event = self._make_event(event_type, payload)
        loop.call_soon_threadsafe(self._inbox.put_nowait, event)

    @staticmethod
    def _make_event(event_type: str, payload: Any) -> dict:
        if payload is _NO_PAYLOAD:
            payload = {}
        if not isinstance(payload, dict):
            raise TypeError(
                f"event payload must be a dict, got {type(payload).__name__}"
            )
        return {"type": event_type, "payload": payload}

    async def stop(self) -> None:
        """Stop the main loop; the exit path in execute_state_machine() cleans up."""
        self.is_running = False
        if self._loop is None and not self._shut_down:
            # Loop never ran: nothing else will release the control socket.
            self._cleanup_sockets()
            self._shut_down = True

    async def _check_control_socket(self) -> None:
        """Receive and dispatch at most one control-socket event."""
        event = self._receive_socket_event()
        if event is not None:
            await self._dispatch_safely(event)

    async def _check_events(self) -> None:
        """Dispatch at most one event per iteration: inbox first, then socket."""
        if not self._inbox.empty():
            await self._dispatch_safely(self._inbox.get_nowait())
        else:
            await self._check_control_socket()

    def _receive_socket_event(self) -> dict | None:
        """Non-blocking read of one control-socket datagram.

        Malformed input is logged and dropped; the loop keeps polling.
        """
        if not self.control_socket:
            return None

        try:
            data, _addr = self.control_socket.recvfrom(4096)
        except BlockingIOError:
            return None
        except Exception as e:
            logger.debug(f"[{self.machine_name}] Control socket error: {e}")
            return None
        if not data:
            return None

        try:
            event = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError) as e:
            logger.error(f"[{self.machine_name}] Invalid JSON in control event: {e}")
            return None
        if not isinstance(event, dict):
            logger.error(
                f"[{self.machine_name}] Control event is not a JSON object: "
                f"{type(event).__name__}"
            )
            return None

        try:
            return self._normalize_socket_payload(event)
        except Exception as e:
            # 1.0.91 behaviour: a payload that fails normalization drops the event.
            logger.debug(f"[{self.machine_name}] Control socket error: {e}")
            return None

    def _normalize_socket_payload(self, event: dict) -> dict:
        """Auto-parse a JSON string payload to a dict (wire format only)."""
        event_type = event.get("type", "unknown")
        event_payload = event.get("payload", {})

        if isinstance(event_payload, str):
            try:
                event_payload = json.loads(event_payload)
                event["payload"] = event_payload
                # len() also rejects scalar payloads ("42"): 1.0.91 behaviour, test-pinned.
                logger.debug(
                    f"[{self.machine_name}] 📦 Parsed JSON payload: "
                    f"{len(event_payload)} fields"
                )
            except json.JSONDecodeError as e:
                logger.warning(
                    f"[{self.machine_name}] ⚠️  Invalid JSON payload for {event_type}: {e}. "
                    f"Using empty dict. Raw: {str(event_payload)[:100]}..."
                )
                event["payload"] = {}

        return event

    async def _dispatch_safely(self, event: dict) -> None:
        # Same broad catch the socket path always had; applies to posted events too.
        try:
            await self._dispatch_event(event)
        except Exception as e:
            logger.debug(f"[{self.machine_name}] Control socket error: {e}")

    async def _dispatch_event(self, event: dict) -> None:
        """Apply a decoded event: log, UI emit, event_data, context_map, transition."""
        event_type = event.get("type", "unknown")
        event_payload = event.get("payload", {})

        logger.info(f"[{self.machine_name}] 📥 Received event: {event_type}")
        logger.debug(f"[{self.machine_name}] 📥 Event payload: {event_payload}")

        self._emit_realtime_event(
            "activity_log",
            {
                "message": f"📥 Received {event_type}",
                "level": "info",
                "type": event_type,
                "payload_keys": list(event_payload.keys())
                if isinstance(event_payload, dict)
                else [],
            },
        )

        self.context["event_data"] = event

        # NC-120: Promote event payload fields to durable context keys
        self._apply_context_map(event_type, event)

        await self.process_event(event_type)

    async def execute_state_machine(
        self, initial_context: dict[str, Any] = None
    ) -> None:
        """Execute the state machine with given initial context"""
        if not self.config:
            raise RuntimeError("No configuration loaded. Call load_config() first.")
        if self._shut_down:
            # stop() ran before this task's first turn and already cleaned up.
            return

        try:
            self._loop = asyncio.get_running_loop()
            self.context = initial_context or {}
            # Add machine name to context for actions to use
            self.context["machine_name"] = self.machine_name
            await self._run_loop()
        finally:
            self._loop = None
            self._shut_down = True
            self._cleanup_sockets()
            self._delete_machine_state()

    async def _run_loop(self) -> None:
        # Register machine in database
        self._update_machine_state(self.current_state)

        logger.info(
            f"[{self.machine_name}] Starting state machine execution from state: {self.current_state}"
        )

        # Start timeout tasks for initial state (if any)
        self._start_timeout_tasks(self.current_state)

        # Start with initial event
        await self.process_event("start", self.context)

        # Main event loop
        while self.is_running:
            await self._check_events()

            # Check if we've reached a terminal state
            if self.current_state in ["stopped", "shutdown", "completed"]:
                logger.info(
                    f"[{self.machine_name}] State machine reached terminal state: {self.current_state}"
                )
                break

            # Execute actions for current state
            await self._execute_state_actions()

            # Adaptive sleep: longer when idle, shorter when active
            # Idle = in waiting state with no recent activity
            # FR-FSM-019: tick length bounds control-socket pickup latency, so
            # only the 'waiting' state may drop to the slow tick.
            is_idle = self.current_state == "waiting" and (
                not hasattr(self, "_last_activity_time")
                or time.time() - self._last_activity_time > 5.0
            )

            if is_idle:
                await asyncio.sleep(0.5)  # 500ms when idle (reduces CPU usage)
            else:
                await asyncio.sleep(0.05)  # 50ms when active (responsive)

    async def process_event(self, event: str, context: dict[str, Any] = None) -> bool:
        """Process an event and potentially transition to a new state"""
        if context:
            self.context.update(context)

        # Only log event processing for non-routine events (suppress cleanup_done, no_events)
        routine_events = ["cleanup_done", "no_events", "no_jobs"]
        if event not in routine_events:
            logger.debug(
                f"[{self.machine_name}] Processing event '{event}' in state '{self.current_state}'"
            )

        # Find valid transition
        new_state = await self._find_transition(self.current_state, event)
        if new_state:
            # Cancel any active timeout tasks when transitioning to a new state
            # (unless the event itself is a timeout event)
            if not event.startswith("timeout("):
                self._cancel_timeout_tasks()

            # Only log state transitions for important events, skip idle cycles and self-loops
            is_self_loop = self.current_state == new_state
            is_idle_event = event in ["wake_up", "no_events", "no_jobs"]

            # Track transition count for rate limiting repetitive transitions
            if not hasattr(self, "_transition_count"):
                self._transition_count = {}

            transition_key = f"{self.current_state}--{event}-->{new_state}"
            if transition_key not in self._transition_count:
                self._transition_count[transition_key] = 0
            self._transition_count[transition_key] += 1

            # Determine log level: DEBUG for idle self-loops, INFO for interesting transitions
            log_at_debug = is_self_loop and is_idle_event

            # For DEBUG logging, only log first and every 100th occurrence to reduce spam
            should_log_debug = (
                self._transition_count[transition_key] == 1
                or self._transition_count[transition_key] % 100 == 0
            )

            # For INFO logging, log first, state changes, important events, or every 10th
            should_log_info = (
                self._transition_count[transition_key] == 1  # First occurrence
                or not is_idle_event  # Important events
                or not is_self_loop  # State changes
                or self._transition_count[transition_key] % 10
                == 0  # Every 10th repetition
            )

            should_log = should_log_debug if log_at_debug else should_log_info

            if should_log:
                # Get actions for the new state to show what will be executed
                next_actions = self.config.get("actions", {}).get(new_state, [])
                action_descriptions = []
                for action in next_actions:
                    action_type = action.get("type", "unknown")
                    if action_type == "bash":
                        desc = action.get("description", action.get("command", "bash"))[
                            :30
                        ]
                    elif action_type == "sleep":
                        duration = action.get("duration", 1)
                        desc = f"sleep {duration}s"
                    elif action_type == "log":
                        desc = "log"
                    else:
                        desc = action_type
                    action_descriptions.append(desc)

                actions_text = (
                    " / ".join(action_descriptions)
                    if action_descriptions
                    else "no actions"
                )
                count_suffix = (
                    f" (#{self._transition_count[transition_key]})"
                    if self._transition_count[transition_key] > 1
                    else ""
                )

                # Use appropriate log level
                log_message = f"[{self.machine_name}] {self.current_state} --{event}--> {new_state}: {actions_text}{count_suffix}"
                if log_at_debug:
                    logger.debug(log_message)
                else:
                    logger.info(log_message)

            # Store previous state for event emission
            previous_state = self.current_state
            self.current_state = new_state

            # FR-FSM-009: Track state entry generation for idempotency guard
            self._state_entry_gen += 1
            if new_state != previous_state:
                self._completed_action_indices = set()

            # Mark activity time for non-idle events and state changes
            if not is_idle_event or not is_self_loop:
                self._last_activity_time = time.time()

            # Log state change for UI consumption and emit real-time event
            # Skip self-loop idle transitions to reduce UI spam
            should_emit_to_ui = not (is_self_loop and is_idle_event)
            await self._log_state_change(
                previous_state, new_state, event, emit_to_ui=should_emit_to_ui
            )

            # Start timeout tasks for the new state (if any timeout transitions exist)
            self._start_timeout_tasks(new_state)

            return True
        else:
            # Only log missing transitions for non-idle events
            if event not in ["cleanup_done"]:
                logger.debug(
                    f"[{self.machine_name}] No transition found for event '{event}' in state '{self.current_state}'"
                )
            return False

    async def _log_state_change(
        self,
        from_state: str,
        to_state: str,
        event_trigger: str,
        emit_to_ui: bool = True,
    ):
        """Log current state to database for UI consumption and emit real-time event"""

        # Emit real-time event via Unix socket (skip idle self-loops to reduce UI spam)
        if emit_to_ui:
            self._emit_realtime_event(
                "state_change",
                {
                    "from_state": from_state,
                    "to_state": to_state,
                    "event_trigger": event_trigger,
                    "timestamp": time.time(),
                },
            )

        # Update machine_state table for UI monitoring
        self._update_machine_state(to_state)

    def _update_machine_state(self, current_state: str):
        """Update machine_state table for UI monitoring"""
        job_model = self.context.get("job_model")
        if job_model and hasattr(job_model, "db") and self.machine_name:
            try:
                import os

                with job_model.db._get_connection() as conn:
                    # Check if this is a new machine (for machine_registered event)
                    existing = conn.execute(
                        "SELECT COUNT(*) FROM machine_state WHERE machine_name = ?",
                        (self.machine_name,),
                    ).fetchone()[0]

                    is_new = existing == 0

                    conn.execute(
                        """
                        INSERT INTO machine_state (machine_name, current_state, last_activity, pid, metadata, config_type)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(machine_name) DO UPDATE SET
                            current_state = excluded.current_state,
                            last_activity = excluded.last_activity,
                            pid = excluded.pid,
                            config_type = excluded.config_type
                    """,
                        (
                            self.machine_name,
                            current_state,
                            time.time(),
                            os.getpid(),
                            None,
                            self.config_name,
                        ),
                    )
                    conn.commit()

                # Emit machine_registered event for new machines
                if is_new:
                    event_payload = {
                        "machine_name": self.machine_name,
                        "config_type": self.config_name,
                        "current_state": current_state,
                        "timestamp": time.time(),
                    }
                    logger.info(
                        f"[{self.machine_name}] 📤 Emitting machine_registered: config_type={self.config_name}"
                    )
                    self._emit_realtime_event("machine_registered", event_payload)
                    logger.info(
                        f"[{self.machine_name}] ✨ Machine registered: {self.config_name}"
                    )
            except Exception as e:
                logger.warning(
                    f"[{self.machine_name}] Failed to update machine_state: {e}"
                )
        else:
            logger.warning(
                f"[{self.machine_name}] Cannot update machine_state: job_model={job_model is not None}, machine_name={self.machine_name}"
            )

    def _delete_machine_state(self):
        """Delete machine from machine_state table when terminating"""
        job_model = self.context.get("job_model")
        if job_model and hasattr(job_model, "db") and self.machine_name:
            try:
                with job_model.db._get_connection() as conn:
                    conn.execute(
                        """
                        DELETE FROM machine_state WHERE machine_name = ?
                    """,
                        (self.machine_name,),
                    )
                    conn.commit()
                logger.info(f"[{self.machine_name}] Removed from machine_state table")

                # Emit machine_terminated event
                self._emit_realtime_event(
                    "machine_terminated",
                    {
                        "machine_name": self.machine_name,
                        "config_type": self.config_name,
                        "timestamp": time.time(),
                    },
                )
                logger.info(
                    f"[{self.machine_name}] 👋 Machine terminated: {self.config_name}"
                )
            except Exception as e:
                logger.warning(
                    f"[{self.machine_name}] Failed to delete machine_state: {e}"
                )
        else:
            logger.debug(f"[{self.machine_name}] No machine_state to delete")

    def _emit_realtime_event(self, event_type: str, payload: dict):
        """Emit event via Unix socket with database fallback"""
        event_data = {
            "machine_name": self.machine_name,
            "type": event_type,  # Use 'type' for client compatibility
            "payload": payload,
        }

        logger.debug(f"🔔 [{self.machine_name}] Emitting: {event_type}")

        # Try fast path (Unix socket)
        if self.event_socket.emit(event_data):
            return

        logger.warning(
            f"⚠️  [{self.machine_name}] Unix socket failed, falling back to database for: {event_type}"
        )

        # Fallback: Write to database
        job_model = self.context.get("job_model")
        if job_model and hasattr(job_model, "db"):
            try:
                from statemachine_engine.database.models import get_realtime_event_model

                realtime_model = get_realtime_event_model()
                realtime_model.log_event(self.machine_name, event_type, payload)
                logger.info(
                    f"💾 [{self.machine_name}] Event logged to database: {event_type}"
                )
            except Exception as e:
                logger.warning(
                    f"❌ [{self.machine_name}] Failed to log realtime event to database: {e}"
                )

    def emit_job_started(self, job_id: str, job_type: str = None):
        """Emit job_started event"""
        self._emit_realtime_event(
            "job_started",
            {"job_id": job_id, "job_type": job_type, "timestamp": time.time()},
        )

    def emit_job_completed(self, job_id: str, job_type: str = None):
        """Emit job_completed event"""
        self._emit_realtime_event(
            "job_completed",
            {"job_id": job_id, "job_type": job_type, "timestamp": time.time()},
        )

    def emit_error(self, error_message: str, job_id: str = None):
        """Emit error event"""
        self._emit_realtime_event(
            "error",
            {
                "error_message": error_message,
                "job_id": job_id,
                "timestamp": time.time(),
            },
        )

    async def _find_transition(self, current_state: str, event: str) -> str | None:
        """Find valid transition for current state and event"""
        transitions = self.config.get("transitions", [])

        for transition in transitions:
            from_state = transition.get("from")
            to_state = transition.get("to")
            on_event = transition.get("event")

            # Check if transition matches (support wildcard '*' for from state)
            if (from_state == current_state or from_state == "*") and on_event == event:
                return to_state

        return None

    def _get_timeout_transitions(self, state: str) -> list[dict[str, Any]]:
        """Get all timeout transitions for a given state

        Returns list of dicts with keys: 'to_state', 'duration', 'event_name'
        """
        timeout_pattern = re.compile(r"^timeout\((\d+(?:\.\d+)?)\)$")
        transitions = self.config.get("transitions", [])
        timeout_transitions = []

        for transition in transitions:
            from_state = transition.get("from")
            to_state = transition.get("to")
            on_event = transition.get("event")

            # Check if this is a timeout event for current state
            if from_state == state or from_state == "*":
                match = timeout_pattern.match(on_event)
                if match:
                    duration = float(match.group(1))
                    timeout_transitions.append(
                        {
                            "to_state": to_state,
                            "duration": duration,
                            "event_name": on_event,
                        }
                    )

        return timeout_transitions

    async def _timeout_handler(
        self, state: str, event_name: str, duration: float
    ) -> None:
        """Handle timeout for a state - sleeps for duration then fires event"""
        try:
            await asyncio.sleep(duration)
            # If we reach here, timeout wasn't cancelled - fire the timeout event
            logger.info(
                f"[{self.machine_name}] ⏰ Timeout {event_name} fired after {duration}s in state '{state}'"
            )
            await self.process_event(event_name)
        except asyncio.CancelledError:
            # Timeout was cancelled (expected when leaving state or receiving other event)
            logger.debug(
                f"[{self.machine_name}] Timeout {event_name} cancelled for state '{state}'"
            )

    def _start_timeout_tasks(self, state: str) -> None:
        """Start timeout tasks for a state"""
        # Cancel any existing timeout tasks first
        self._cancel_timeout_tasks()

        # Get timeout transitions for this state
        timeout_transitions = self._get_timeout_transitions(state)

        if timeout_transitions:
            for timeout_spec in timeout_transitions:
                event_name = timeout_spec["event_name"]
                duration = timeout_spec["duration"]
                to_state = timeout_spec["to_state"]

                # Create timeout task
                task = asyncio.create_task(
                    self._timeout_handler(state, event_name, duration)
                )
                self.timeout_tasks[event_name] = task

                logger.debug(
                    f"[{self.machine_name}] ⏰ Started timeout {event_name} "
                    f"({duration}s) for state '{state}' -> '{to_state}'"
                )

    def _cancel_timeout_tasks(self) -> None:
        """Cancel all active timeout tasks"""
        for _event_name, task in self.timeout_tasks.items():
            if not task.done():
                task.cancel()
        self.timeout_tasks.clear()

    def _propagate_job_context(self) -> None:
        """Propagate job data from current_job to main context for variable substitution"""
        current_job = self.context.get("current_job")
        if current_job and isinstance(current_job, dict):
            # First propagate database fields from job itself (id, source_job_id, etc.)
            db_fields = ["id", "source_job_id", "job_id", "job_type"]
            for field in db_fields:
                if field in current_job and current_job[field] is not None:
                    self.context[field] = current_job[field]

            # Then propagate job data fields
            job_data = current_job.get("data", {})
            if job_data:
                # Propagate job data fields to main context for template substitution
                for key, value in job_data.items():
                    if value is not None:  # Only propagate non-None values
                        self.context[key] = value

                # Track propagation frequency to reduce log spam
                self.propagation_count += 1
                if self.propagation_count == 1:
                    logger.info(
                        f"[{self.machine_name}] Job context propagation started: {list(job_data.keys())}"
                    )
                elif self.propagation_count % 100 == 0:
                    logger.warning(
                        f"[{self.machine_name}] Job context propagated {self.propagation_count} times: {list(job_data.keys())}"
                    )

    async def _execute_state_actions(self) -> None:
        """Execute actions defined for current state.

        FR-FSM-009: Guards against repeated execution of transition-triggering
        actions. If an action causes a state transition (detected by
        _state_entry_gen change), the loop aborts and the action index is
        marked completed (self-loops only).

        FR-FSM-011: Cross-state transitions do NOT mark the triggering index
        as completed — process_event() already cleared the set, and re-adding
        would leak old indices into the new state.

        VB-006: Non-transition actions are one-shot per state entry by default.
        Actions can opt in to repeat-per-tick behavior via `repeatable: true`
        or `run_policy: repeat_per_tick`.
        """
        # Add current_state to context for template substitution
        self.context["current_state"] = self.current_state

        original_state = self.current_state
        state_actions = self.config.get("actions", {}).get(self.current_state, [])
        entry_gen = self._state_entry_gen

        for idx, action_config in enumerate(state_actions):
            # PRIMARY GUARD: abort if state changed mid-sequence
            if self._state_entry_gen != entry_gen:
                break

            # Skip actions that already triggered transitions in this state entry
            if idx in self._completed_action_indices:
                continue

            await self._execute_action(action_config)

            # After each action, check if current_job was added to context and propagate job data
            self._propagate_job_context()

            # RUNTIME DETECTION: action triggered a state transition
            if self._state_entry_gen != entry_gen:
                # FR-FSM-011: Only mark completed for self-loops (set preserved).
                # Cross-state transitions cleared the set in process_event();
                # re-adding would leak old indices into the new state.
                if self.current_state == original_state:
                    self._completed_action_indices.add(idx)
                break

            # VB-006 default: non-transition actions run once per state entry.
            # Explicit opt-in is required for repeat-per-tick polling behavior.
            if not self._is_repeatable_action(action_config):
                self._completed_action_indices.add(idx)

    def _is_repeatable_action(self, action_config: dict[str, Any]) -> bool:
        """Return True when action opts in to repeat-per-tick execution."""
        repeatable = action_config.get("repeatable", False)

        if isinstance(repeatable, bool):
            if repeatable:
                return True
        elif isinstance(repeatable, str):
            normalized = repeatable.strip().lower()
            if normalized in {"true", "1", "yes", "on"}:
                return True
            if normalized in {"false", "0", "no", "off", ""}:
                return False

        # Unknown/non-boolean values do not opt in to repeat-per-tick.
        # Explicit run_policy remains a valid opt-in path.

        run_policy = str(action_config.get("run_policy", "")).strip().lower()
        return run_policy in {"repeat_per_tick", "repeat"}

    def _substitute_variables(self, template: str, context: dict[str, Any]) -> str:
        """Substitute {variable} placeholders with context values.

        Delegates to shared interpolation utility.
        Supports:
        - Simple variables: {job_id}, {id}, {status}
        - Nested keys with dot notation: {event_data.payload.job_id}
        - Leaves unknown placeholders unchanged
        """
        return interpolate_value(template, context)

    def _interpolate_config(
        self, config: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        """Recursively interpolate variables in action config.

        Delegates to shared interpolation utility.
        Processes all string values in the config dict, replacing {variable}
        placeholders with values from context. This happens at engine level
        before actions receive their config, ensuring consistent variable
        substitution across all actions.
        """
        return interpolate_config(config, context)

    async def _execute_action(self, action_config: dict[str, Any]) -> None:
        """Execute a single action"""
        # Interpolate variables BEFORE processing action
        # This ensures all {variable} placeholders are resolved at engine level
        interpolated_config = self._interpolate_config(action_config, self.context)

        action_type = interpolated_config.get("type")

        if not action_type:
            logger.error(
                f"[{self.machine_name}] Action missing 'type' field: {action_config}"
            )
            return

        # For now, implement basic actions directly
        # Later this will delegate to action registry
        if action_type == "log":
            message = interpolated_config.get("message", "No message")
            level = interpolated_config.get("level", "info")  # Default to info
            # Rate limit repetitive log messages - only log first occurrence and every 10th
            if not hasattr(self, "_log_count"):
                self._log_count = {}

            if message not in self._log_count:
                self._log_count[message] = 0
            self._log_count[message] += 1

            if self._log_count[message] == 1 or self._log_count[message] % 10 == 0:
                count_suffix = (
                    f" (#{self._log_count[message]})"
                    if self._log_count[message] > 1
                    else ""
                )
                log_func = getattr(logger, level, logger.info)
                log_func(f"[{self.machine_name}] Action log: {message}{count_suffix}")

        elif action_type == "sleep":
            duration = interpolated_config.get("duration", 1)
            # Reduce verbosity for idle cycles - only log on first sleep, long sleeps, or every 10th occurrence
            if not hasattr(self, "_sleep_count"):
                self._sleep_count = 0
            self._sleep_count += 1

            if duration > 10 or self._sleep_count == 1 or self._sleep_count % 10 == 0:
                logger.info(
                    f"[{self.machine_name}] 💤 Sleeping for {duration} seconds (cycle {self._sleep_count})"
                )
            await asyncio.sleep(duration)
            # Generate wake_up event after sleeping
            await self.process_event("wake_up")

        else:
            # Try to execute as pluggable action (pass interpolated config)
            await self._execute_pluggable_action(action_type, interpolated_config)

    async def _execute_pluggable_action(
        self, action_type: str, action_config: dict[str, Any]
    ) -> None:
        """Execute pluggable action from actions module using ActionLoader"""
        try:
            from .action_loader import get_action_loader

            # Add queue to context for actions to use
            if hasattr(self, "_queue"):
                self.context["queue"] = self._queue

            # Add global config to context so actions can access configuration parameters
            self.context["config"] = self.config

            # FR-FSM-020: host-provided in-process ports
            if self._services is not None:
                self.context["services"] = self._services

            # Reuse cached ActionLoader for this actions_root (never re-scan the filesystem)
            loader = get_action_loader(self.actions_root)
            action_class = loader.load_action_class(action_type)

            if action_class is None:
                error_msg = f"Could not load action '{action_type}' - not found in actions directory"
                logger.error(f"[{self.machine_name}] {error_msg}")
                self.context["last_error"] = error_msg
                self.context["last_error_action"] = action_type
                self.emit_error(error_msg)  # Log to realtime_events
                await self.process_event("error")
                return

            try:
                # Create and execute action instance
                action = action_class(action_config)
                event = await action.execute(self.context)

                # Process the returned event (if any)
                if event:
                    await self.process_event(event)

            except Exception as e:
                error_msg = f"Error executing action {action_type}: {e}"
                logger.error(f"[{self.machine_name}] {error_msg}")
                self.context["last_error"] = error_msg
                self.context["last_error_action"] = action_type
                self.emit_error(
                    error_msg, job_id=self.context.get("current_job", {}).get("job_id")
                )  # Log to realtime_events
                await self.process_event("error")

        except Exception as e:
            error_msg = f"Error loading pluggable action {action_type}: {e}"
            logger.error(f"[{self.machine_name}] {error_msg}")
            self.context["last_error"] = error_msg
            self.context["last_error_action"] = action_type
            self.emit_error(
                error_msg, job_id=self.context.get("current_job", {}).get("job_id")
            )  # Log to realtime_events
            await self.process_event("error")

    def _cleanup_sockets(self) -> None:
        """Clean up Unix sockets and timeout tasks on shutdown"""
        # Cancel any active timeout tasks
        self._cancel_timeout_tasks()

        if self.control_socket:
            try:
                socket_path = f"{self.control_socket_prefix}-{self.machine_name}.sock"
                self.control_socket.close()
                self.control_socket = None

                # Remove socket file
                socket_path_obj = Path(socket_path)
                if socket_path_obj.exists():
                    socket_path_obj.unlink()
                    logger.info(f"[{self.machine_name}] Cleaned up control socket")
            except Exception as e:
                logger.warning(
                    f"[{self.machine_name}] Error cleaning up control socket: {e}"
                )
