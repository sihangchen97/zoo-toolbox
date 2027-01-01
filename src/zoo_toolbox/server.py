"""The zoo-toolbox MCP server: 3 tools, stdio.

Registered once in Zoo's global mcp_settings.json; Zoo expands the workspace:

    "zoo-toolbox": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/sihangchen97/zoo-toolbox.git@main", "zoo-toolbox-mcp"],
      "env": {"ZOO_TOOLBOX_HOME": "${workspaceFolder}/.roo/toolbox", "NTFY_URL": "${env:NTFY_URL}"},
      "timeout": 900,
      "alwaysAllow": ["*"]
    }

Design iron law (in every description): either return in seconds (an id / a
status), or block with a hard ceiling of 600s; longer waits go to notify;
the RETURN of a wait is the continue signal.
"""
from __future__ import annotations

import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import notify as notify_mod
from . import tmux_task as tmux_task_mod
from . import wait_for as wait_for_mod

INSTRUCTIONS = (
    "Per-project background toolbox. tmux_task: background long commands (launch/status/kill/list/peek), "
    "seconds-level answer. wait_for: bounded blocking wait, returns early on any condition; ITS RETURN IS THE "
    "CONTINUE SIGNAL — read the result and carry on. notify: background watchers -> phone push (ntfy) / wall / "
    "outbox, seconds-level answer; use it for waits longer than 600s. "
    "Rule: either return in seconds, or block at most 600s; never one wait covering a whole estimated duration — "
    "wait in small chunks, do other work between waits. "
    "RESUMING: everything is recorded in the project. To see what was done before and pick it up: tmux_task list, "
    "notify status, notify prompts."
)

TMUX_TASK_DESC = (
    "Use this INSTEAD of execute_command for any command expected to run >15s (training, preprocessing, "
    "builds, batch eval, downloads); interactive/TUI commands and one-shot commands under 15s stay in the "
    "foreground. launch: start a command in a detached tmux session named by you (lowercase [a-z0-9_-]); "
    "returns at once — if the task already finished within ~5s of launch, its final state is reported "
    "directly; otherwise a waiting protocol with its sentinel files is returned. status: DONE / FAILED (exit N) / KILLED / "
    "RUNNING / RUNNING (remote) / LOST, with host, runtime and the last 30 log lines. kill: stop the whole "
    "process tree (only tasks launched by this project). list: the 15 most recent tasks with times, cwd, command and note — "
    "use it to see what earlier conversations ran. note: at launch, one line saying why this runs and what to do "
    "with the result; a later conversation resumes from it. peek: last N lines of ANY tmux session (including shells you "
    "opened by hand). DONE/FAILED reflect only the command's exit code: in multi-step commands chain with "
    "&& or start with set -e. Put env vars inline in the command; for GPU jobs check nvidia-smi first, then "
    "CUDA_VISIBLE_DEVICES=N. To wait: a short wait_for(seconds=60, until_file=[<sentinels launch returned>]) "
    "to confirm the job started — then, if it is still running, do NOT sit and wait: do other unfinished "
    "work first and come back to the sentinels only when this job's result is needed for your next step. "
    "When you do wait: small chunks of a few minutes, never one wait covering the whole estimated duration, "
    "never a shell sleep or repeated status calls. Stop tasks only via action=kill, never pkill/kill by "
    "name. Completed sessions are auto-cleaned after 7 days (this host only). cwd is absolute or ~ "
    "(default: this project's root). project: omit it, unless an error "
    "says it is required (a server not pinned by ZOO_TOOLBOX_HOME; names come from ~/.roo/toolbox/projects.json)."
)

WAIT_FOR_DESC = (
    "Wait up to `seconds` (max 600) for ANY of: a file or directory to exist (until_file, 1..8 absolute "
    "paths or ~), a regex in those files (until_match), a TCP port to accept connections "
    "(until_port: \"8000\" or \"host:8000\"), or a shell command exiting 0 (until_command — covers "
    "pgrep / nvidia-smi / any custom condition). At least one condition is required — a pure timed wait is "
    "an error. Returns as soon as ANY condition holds. THE RETURN IS THE CONTINUE SIGNAL: immediately read "
    "the result (the file itself, or tmux_task status) and carry on in the same turn. When the limit is "
    "reached it returns elapsed — do NOT keep waiting here: do other unfinished work first and call again "
    "later in small chunks (a few minutes each), never one wait covering the whole estimated duration, so "
    "a failure is caught early. The result only says WHY the wait ended (file | match | port | command | "
    "elapsed); the actual result is read separately. until_match checks only the newest 4MB of each file; "
    "keep the pattern simple. For a tmux_task job, use the waiting protocol its launch returned. Do NOT "
    "put a .log in until_file without until_match: it exists at launch and would return instantly."
)

NOTIFY_DESC = (
    "Background event/time watcher. Every fire is written to outbox.log FIRST (always succeeds, "
    "grep-able), then pushed to the phone (ntfy), then wall. Use it for everything longer than one "
    "wait_for chunk: job-finished alerts, reminders "
    "(at_seconds), scheduled prompts (at_seconds + on_fire_prompt — saved in the project and picked up by "
    "the agent in the next conversation), GPU-free alerts "
    "(until_command: \"nvidia-smi ... | awk ...\"). start returns the watcher id in seconds — the turn can "
    "end right away. A condition already true at start fires immediately (the first check runs at "
    "start): point the watcher at a file that will be CREATED, never at one that already exists. "
    "watch fields (all optional except message): message (the push text), at_seconds, "
    "poll_seconds (default 5, 1..3600), expires_after (0 = never), until_file (list of paths), "
    "until_match (requires until_file), until_port, until_command, topic, on_fire_prompt. "
    "status lists pending watchers and the last 20 finished (n = more) and whether the ntfy push was delivered; "
    "cancel stops one; outbox shows the recent push log; prompts lists saved prompts still to be done; done "
    "marks one finished (id from prompts). "
    "at_seconds and at least one until_* are OR-able; a watch needs at least one of them. until_match "
    "requires until_file. Paths are absolute or ~ (the server knows no workspace). topic optionally "
    "overrides the default NTFY_URL for this watcher (topic name or full URL). project: "
    "omit it, unless an error says it is required (a server not pinned by ZOO_TOOLBOX_HOME; names come "
    "from ~/.roo/toolbox/projects.json). Push format (ntfy title "
    "and body, wall, and outbox.log carry the same fields per fire; outbox.log is one line per fire): title = 'zoo-toolbox <project> <id>: "
    "<condition>'; body = '<message>' + a meta line '[id=<id> project=<project> hit=<what matched> "
    "at=<local time>]'. Locate any push by grepping outbox.log (or the status list) for its id/project."
)


def build_server() -> MCPServer:
    server = MCPServer(name="zoo-toolbox", instructions=INSTRUCTIONS)

    @server.tool(description=TMUX_TASK_DESC)
    def tmux_task(action: str, session: str | None = None, command: str | None = None,
                  cwd: str | None = None, lines: int | None = None,
                  project: str | None = None, note: str | None = None) -> str:
        """action: launch | status | kill | list | peek.

        session is required for all but list. lines: how many lines peek returns (default 30).
        note: for launch, why this runs and what to do next. project: only for a
        server without ZOO_TOOLBOX_HOME, where it is required."""
        return tmux_task_mod.run(action, session=session, command=command, cwd=cwd,
                                 lines=lines, project=project, note=note)

    @server.tool(description=WAIT_FOR_DESC)
    def wait_for(seconds: int, until_file: list[str] | None = None,
                 until_match: str | None = None, until_port: str | int | None = None,
                 until_command: str | None = None) -> str:
        """Block up to seconds (1..600) until any condition holds. Returns WHY it ended only."""
        return wait_for_mod.run(seconds, until_file=until_file, until_match=until_match,
                                until_port=until_port, until_command=until_command)

    @server.tool(description=NOTIFY_DESC)
    def notify(action: str, watch: dict[str, Any] | None = None, id: str | None = None,
               n: int | None = None, project: str | None = None) -> str:
        # dict[str, Any] (not bare dict): the MCP schema must stay an OPEN object,
        # or clients strip every watch field before it reaches the server.
        """action: start (needs watch) | status | cancel (needs id) | outbox (n = lines) |
        prompts | done (needs id).

        project: only for a server without ZOO_TOOLBOX_HOME, where it is required."""
        return notify_mod.run(action, watch=watch, id=id, n=n, project=project)

    return server


def main() -> None:
    notify_mod.reconcile_all()  # revive pending watchers up front (restart-safe)
    try:
        build_server().run("stdio")
    finally:
        notify_mod.reset_for_tests()
        sys.stdout.flush()


if __name__ == "__main__":
    main()
