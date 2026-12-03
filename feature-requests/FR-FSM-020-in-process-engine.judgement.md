# Judgement: FR-FSM-020 In-process engine

**Verdict:** Approved for Phase 1 (this repo). Phase 2 is judged in the csap FR.
**Judged:** 2026-12-03, against `src/statemachine_engine/core/engine.py` at `20669a9` (1.0.91).
**Frozen FR revision:** the FR as amended in commit `ee3c3ab`, plus the
amendments A-5 to A-11 below, made during PR #3 review.

## Findings folded into the FR (judge, before Enforce)

- A-1 `stop()` only sets `is_running = False`; the exit path moves into a
  `finally` so cleanup runs on stop, terminal state and exception;
  `stop()` before the loop started runs `_cleanup_sockets()` directly
  (today nothing sets `is_running = False` and a loop exception leaks the
  socket file and timeout tasks). AC-06 extended.
- A-2 The broad `except` that today also swallows `process_event`
  exceptions for socket events applies unchanged to posted events.
  Tightening it is a separate FR.
- A-3 `post()` payload must be a dict; the JSON-string auto-parse stays on
  the wire path only. AC-03 extended.
- A-4 AC-13 cannot be met by a failing action (`_execute_pluggable_action`
  converts it to an `error` event); the test must use an exception that
  escapes the loop.

## Amendments authorized during PR #3 review

- A-5 (review 1, P3) Only an omitted payload means `{}`; explicit `None`
  raises `TypeError`.
- A-6 (review 1, P1) Malformed datagrams (bad bytes, not JSON, not an
  object) are logged and dropped; the loop continues.
- A-7 (review 2, P2) The socket string-payload parse is byte-for-byte the
  1.0.91 behaviour, including dropping scalar string payloads such as `"42"`.
- A-8 (review 2, P3) `post_threadsafe()` raises `RuntimeError` unless
  `execute_state_machine()` is running (before start, after terminal
  state, after `stop()`).
- A-9 (review 3, 5) A decoder `RecursionError` or `ValueError` is a malformed datagram
  (A-6); `stop()` after the loop exited does not run cleanup again (A-1).
- A-10 (review 4) Context setup in `execute_state_machine()` runs inside
  the cleanup guard (A-1, A-8).
- A-11 (review 6) After a pre-start `stop()`, a scheduled
  `execute_state_machine()` returns without starting the machine (A-1).
  `load_config()` after a terminal-state exit allows a new run, as in
  1.0.91 (review 7).
- Declined by the owner (review 4 P1): pinning the release tag to a
  given merge SHA. SHA/version pinning has created hard-to-trace
  dependencies and is blacklisted (forbid-terms hook, separate PR); not to be
  re-raised.
- Approved by the owner (review 3 P3): `scripts/tag-release.sh` as is.
- Documented, not changed: inbox before socket (a constant post stream
  delays socket events); events still queued at loop exit are not processed.

## Gates

- GATE-1 Each behaviour has a failing test committed before its fix
  (`git log`: RED commits `ee3c3ab`, `10f2f5a`, `40b36b7`, `b59ca7a`, `90ce7ef`, `b871854`, `9aac988`, `2792140`).
- GATE-2 Existing suite passes with no edits to existing tests (AC-07).
- GATE-3 The README "Embedding the Engine" example runs as written.
- GATE-4 (post-merge) `scripts/tag-release.sh` tags `v1.1.0` on
  `origin/main` (review round 3 P3); the release
  workflow publishes to PyPI; AC-08 is checked only after the PyPI
  artifact exists.

## Known limitations (review 8, non-blocking under the owner's bar)

Bar: only a regression against 1.0.91 on realistic input, or a violated
acceptance criterion, blocks merge. Review 8 found neither:

- Reusing one engine instance after `stop()` (reload, then run again) is
  not supported: the reloaded run returns without processing events, and
  posts left from the previous run are not discarded. Create a new
  engine instead.
- Inbox-before-socket ordering is implemented and documented but has no
  dedicated test.
