"""wait_for: bounded blocking wait — port of tools/wait-for.ts, minus two things.

Deleted from the .ts original:
  ① the live progress-bar chat line (MCP has no streaming)
  ② task.abort / queuedMessages preemption (the server has no task context —
     and MCP calls cannot be interrupted by user messages at all)

It is also the "notify zoo" primitive: the RETURN of this call is the continue
signal — read the result (file / tmux_task status) and carry on in the same
turn. That contract is written into the tool description (server.py).
"""
from __future__ import annotations

import time

from .conditions import ConditionError, ConditionSet, TICK


def run(
    seconds: int,
    until_file: list[str] | None = None,
    until_match: str | None = None,
    until_port: str | None = None,
    until_command: str | None = None,
) -> str:
    """Block up to `seconds` (1..600) until ANY condition holds.

    Returns only WHY the wait ended: file | match | port | command | elapsed.
    The agent must then read the actual result (the file, or tmux_task status).
    """
    try:
        cs = ConditionSet.parse(until_file, until_match, until_port, until_command, seconds)
    except ConditionError as e:
        return f"Error: {e}"

    tick = min(TICK, 0.5)  # snappier in practice; the ceiling is still the deadline
    t0 = time.time()
    deadline = t0 + seconds
    while True:
        try:
            hit = cs.check()
        except ConditionError as e:
            return f"Error: {e}"
        elapsed = int(time.time() - t0)
        if hit:
            return f"wait_for: {hit.kind} after {elapsed}s (limit {seconds}s) — {hit.detail}"
        if time.time() >= deadline:
            never = [str(f) for f in cs.unseen()]
            note = f" — never appeared: {', '.join(never)}" if never else ""
            return (
                f"wait_for: elapsed {seconds}s (limit reached, no condition met){note}; "
                "call wait_for again in small chunks to keep waiting"
            )
        time.sleep(tick)
