"""tmux_task: run long commands in detached tmux sessions (port of tools/tmux-task.ts).

Per session under <home>/tmux/: .cmd (verbatim command), .sh (wrapper),
.meta (JSON: cwd + the launcher's note, so a later conversation can resume),
.log / .log.prev, .host (owner), and one sentinel: .done / .failed (exit code
inside) / .killed. Sentinels are the truth; tasks_registry.log only records
launches (one line each) and survives the 7-day cleanup.

Known pitfalls preserved as code (see the .ts source + tools/README.md):
- `tmux -t =<name>` everywhere: exact match, no prefix hit (_a never hits _ab)
- `display-message -t =<name>:` — the trailing COLON is a pane target; without
  it tmux prints '' with rc=0 and the process-tree kill silently no-ops
- the command lives in .cmd and runs as `bash <file>`: a trailing `#` comment
  in the command can never swallow wrapper syntax
- `bash -n` pre-check before anything is written: a rejected launch leaves the
  previous run untouched
- RUNNING_REMOTE (foreign host, fresh log, no sentinel) blocks relaunch
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import paths

HOST = os.uname().nodename
SESSION_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
# peek reads any session and touches no file, so any name tmux itself allows
# (it never keeps ':' in a name; here it would select another window)
PEEK_RE = re.compile(r"^[^:\x00-\x1f]{1,256}$")
REGISTRY_NAME = "tasks_registry.log"
RETAIN = 7 * 86400        # auto-cleanup TTL for finished sessions (s)
FRESH = 24 * 3600         # "recently active" window for remote detection (s)
EXTS = (".log", ".log.prev", ".sh", ".cmd", ".meta", ".host", ".done", ".failed", ".killed")
SENTINEL_STATE = {".killed": "KILLED", ".done": "DONE", ".failed": "FAILED"}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
TAIL_BYTES = 64 * 1024
TAIL_MAX_CHARS = 8000
LIST_LIMIT = 15
NOT_OURS = ("a tmux session with this name is live, but this project did not launch it "
            "(another project's task, or opened by hand).")


def base_dir() -> Path:
    d = paths.tmux_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def session_file(session: str, ext: str) -> Path:
    return base_dir() / f"{session}{ext}"


def _sh(args: list[str], cwd: str = "/tmp") -> subprocess.CompletedProcess:
    return subprocess.run(
        args, capture_output=True, text=True, cwd=cwd,
        env={**os.environ, "NO_COLOR": "1"},
    )


def _read(session: str, ext: str) -> str | None:
    try:
        v = session_file(session, ext).read_text().strip()
        return v or None
    except (OSError, UnicodeDecodeError):
        return None


def _mtime(session: str, ext: str) -> float:
    try:
        return session_file(session, ext).stat().st_mtime
    except OSError:
        return 0.0


def _time_str(ts: float) -> str:
    """Local time with the offset valid for that date."""
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _now_str() -> str:
    return _time_str(time.time())


def _one_line(s: str) -> str:
    return re.sub(r"[\r\n]+", " ", s)


def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _meta(session: str) -> dict:
    """{cwd, note}; {} for a task launched before .meta existed."""
    try:
        d = json.loads(_read(session, ".meta") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _shq(s: str) -> str:
    """Single-quote for bash (shlex.quote is the exact same semantics)."""
    return shlex.quote(s)


class Info:
    __slots__ = ("state", "exit", "host", "started_at", "ended_at")

    def __init__(self):
        self.state = "NONE"
        self.exit: int | None = None
        self.host: str | None = None
        self.started_at: float | None = None
        self.ended_at: float | None = None


def session_running(session: str) -> bool:
    # 3 immediate retries: a freshly created session can be briefly invisible
    # to a busy tmux server (inspect() is sync, so no sleep between attempts).
    for _ in range(3):
        if _sh(["tmux", "has-session", "-t", f"={session}"]).returncode == 0:
            return True
    return False


def launched_here(session: str) -> bool:
    """Is the live tmux session the one THIS project launched?

    tmux names are host-wide but state is per project: the same name can be
    another project's task or a shell opened by hand. The session's start
    command names the wrapper it runs, so compare that to our own .sh."""
    raw = _sh(["tmux", "display-message", "-p", "-t", f"={session}:", "#{pane_start_command}"]).stdout.strip()
    try:
        words = shlex.split(raw)
        if len(words) == 1:  # tmux prints the command as one quoted string
            words = shlex.split(words[0])
    except ValueError:
        return False
    if not words:
        return False
    ours = session_file(session, ".sh")
    try:
        return os.path.samefile(words[-1], ours)
    except OSError:
        return words[-1] == str(ours)


def _sentinel(session: str, info: Info) -> bool:
    for ext in (".killed", ".done", ".failed"):
        t = _mtime(session, ext)
        if t:
            info.state = SENTINEL_STATE[ext]
            if ext != ".killed":
                try:
                    info.exit = int(_read(session, ext) or "0")
                except ValueError:
                    info.exit = 0
            info.ended_at = t
            return True
    return False


def inspect(session: str, live: set[str] | None = None) -> Info:
    info = Info()
    info.host = _read(session, ".host")
    info.started_at = _mtime(session, ".sh") or None
    if _sentinel(session, info):
        return info
    if (live is not None and session in live) or (live is None and session_running(session)):
        if launched_here(session):
            info.state = "RUNNING"
            return info
    # It may have finished between the two checks above.
    if _sentinel(session, info):
        return info
    # Foreign host + fresh log + no sentinel: probably still running there.
    if info.host and info.host != HOST and _mtime(session, ".log") and time.time() - _mtime(session, ".log") < FRESH:
        info.state = "RUNNING_REMOTE"
        return info
    if _mtime(session, ".log"):
        info.state = "LOST"
    return info


def _fmt_dur(sec: float) -> str:
    if sec < 0 or sec != sec:
        sec = 0.0
    s = int(sec)
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m{s % 60}s"
    return f"{m // 60}h{m % 60}m"


def _state_label(i: Info) -> str:
    if i.state == "FAILED":
        return f"FAILED (exit {i.exit})"
    if i.state == "RUNNING_REMOTE":
        return f"RUNNING (remote: {i.host})"
    if i.state == "LOST":
        return "LOST (died without a sentinel)"
    return i.state


def append_registry(session: str, cwd: str, command: str) -> None:
    # One line per launch; the exact command also lives in .cmd. Written as
    # plain text (no shell involved), so $(...) / quotes / backslashes survive
    # verbatim — never re-expand.
    with open(base_dir() / REGISTRY_NAME, "a") as fh:
        fh.write(f"{_now_str()} | {HOST} | {session} | {_one_line(cwd)} | {_one_line(command)}\n")


def _remove_for(session: str, exts: tuple[str, ...]) -> None:
    for e in exts:
        try:
            session_file(session, e).unlink()
        except OSError:
            pass


def auto_cleanup() -> None:
    """Remove finished tasks (sentinel) of THIS host older than RETAIN.

    Running sessions are never cleaned; foreign hosts' files are never
    touched. Best effort — a failure here must never break a launch.
    """
    try:
        d = base_dir()
        for f in d.iterdir():
            m = re.match(r"^(?P<s>.+)\.log$", f.name)
            if not m:
                continue
            s = m.group("s")
            if not any(_mtime(s, e) for e in (".killed", ".done", ".failed")):
                continue
            host = _read(s, ".host")
            if host and host != HOST:
                continue
            if time.time() - _mtime(s, ".log") < RETAIN:
                continue
            _remove_for(s, EXTS)
    except Exception:
        pass


def write_wrapper(session: str, command: str, cwd: str, note: str = "") -> Path:
    d = base_dir()
    cmd_file = d / f"{session}.cmd"
    sh_file = d / f"{session}.sh"
    # Verbatim in its own file: a trailing '#' or 'exit' can't break the wrapper.
    cmd_file.write_text(command + "\n")
    (d / f"{session}.meta").write_text(json.dumps({"cwd": cwd, "note": note}, ensure_ascii=False) + "\n")
    # Owner is written before new-session, so even a failed launch has one.
    (d / f"{session}.host").write_text(HOST + "\n")
    log_file = d / f"{session}.log"
    done = d / f"{session}.done"
    failed = d / f"{session}.failed"
    lines = [
        "#!/usr/bin/env bash",
        f"# tmux_task wrapper: session={session} host={HOST} cwd={cwd} at={_now_str()}",
        "export PYTHONUNBUFFERED=1",
        f"( bash {_shq(str(cmd_file))} ) > {_shq(str(log_file))} 2>&1",
        "rc=$?",
        f'if [ $rc -eq 0 ]; then echo "$rc" > {_shq(str(done))}; else echo "$rc" > {_shq(str(failed))}; fi',
    ]
    sh_file.write_text("\n".join(lines) + "\n")
    return sh_file


def tail_file(file: Path, lines: int) -> str:
    """Last N lines of up to the final 64KB; \\r-progress keeps its last state;
    ANSI stripped; total capped at TAIL_MAX_CHARS. Never raises."""
    try:
        size = file.stat().st_size
        if size == 0:
            return "(log empty)"
        start = max(0, size - TAIL_BYTES)
        with open(file, "rb") as fh:
            fh.seek(start)
            data = fh.read()
        text = data.decode("utf-8", "replace")
        if start > 0:
            nl = text.find("\n")
            if nl >= 0:
                text = text[nl + 1:]
        out_lines = []
        for l in text.split("\n"):
            kept = [p for p in l.split("\r") if p]
            out_lines.append(ANSI_RE.sub("", kept[-1] if kept else ""))
        while out_lines and out_lines[-1] == "":
            out_lines.pop()
        out_lines = out_lines[-lines:]
        out = "\n".join(out_lines)
        if len(out) > TAIL_MAX_CHARS:
            out = "...[head truncated]\n" + out[-TAIL_MAX_CHARS:]
        return out
    except OSError:
        return "(log unreadable)"


def status_text(session: str) -> str:
    info = inspect(session)
    if info.state == "NONE" and session_running(session):
        return f"{session}: {NOT_OURS} Use action=peek to read it."
    if info.state == "NONE":
        return f"{session}: unknown (no files, no live session) — has it been launched?"
    end = info.ended_at or time.time()
    runtime = _fmt_dur(end - info.started_at) if info.started_at else "?"
    host_tag = f" [host={info.host}]" if info.host else ""
    header = f"{session}: {_state_label(info)}{host_tag} [runtime={runtime}]"
    meta = _meta(session)
    about = [f"{k}: {v}" for k, v in (
        ("note", meta.get("note")), ("cwd", meta.get("cwd")),
        ("command", _clip(_read(session, ".cmd") or "", 500)),
        ("launched", _time_str(info.started_at) if info.started_at else ""),
        ("ended", _time_str(info.ended_at) if info.ended_at else ""),
    ) if v]
    header = "\n".join([header, *about])
    return f"{header}\n\n--- last 30 log lines ---\n{tail_file(session_file(session, '.log'), 30)}"


def launch(session: str, command: str | None, cwd: str | None, note: str | None = None) -> str:
    if not command or not command.strip():
        return "Error: command is required for action=launch"

    # Before touching any existing file: a rejected launch must leave the
    # previous run intact.
    syntax = subprocess.run(
        ["bash", "-n"], input=command, capture_output=True, text=True,
        env={**os.environ, "NO_COLOR": "1"},
    )
    if syntax.returncode != 0:
        return (
            "Error: command failed the bash -n syntax check — nothing was changed or started:\n"
            + syntax.stderr.strip()
        )

    if cwd:
        c = os.path.expanduser(cwd)
        if not os.path.isabs(c):
            return (
                f'Error: cwd must be an absolute path (or ~): "{cwd}" — the MCP server '
                "has no workspace to resolve relative paths against"
            )
    else:
        c = str(paths.workspace_default())
    try:
        if not os.path.isdir(c):
            return f"Error: cwd is not an existing directory: {c}"
    except OSError as e:
        return f"Error: cwd not accessible: {c} ({e.strerror or e})"

    info = inspect(session)
    if info.state == "RUNNING":
        return (
            f"Error: {session} is already running on this host. "
            "Inspect with action=status, or stop it with action=kill first."
        )
    if info.state == "RUNNING_REMOTE":
        return (
            f"Error: {session} is running on {info.host}. Stop it there, "
            f"or use another name (e.g. {session}_2)."
        )

    # Before touching the previous run's files: new-session would fail anyway.
    if session_running(session) and not launched_here(session):
        return f"Error: {session}: {NOT_OURS} Use another name (e.g. {session}_2)."

    d = base_dir()
    auto_cleanup()

    # Previous same-name run: keep its log as .log.prev, drop the rest.
    old_log = d / f"{session}.log"
    if old_log.exists():
        try:
            old_log.rename(d / f"{session}.log.prev")
        except OSError:
            pass
    _remove_for(session, (".sh", ".cmd", ".meta", ".host", ".done", ".failed", ".killed"))

    sh_file = write_wrapper(session, command, c, (note or "").strip())

    ns = _sh(["tmux", "new-session", "-d", "-s", session, "-c", c, f"bash {_shq(str(sh_file))}"], cwd="/tmp")
    if ns.returncode != 0:
        _remove_for(session, (".sh", ".cmd", ".meta", ".host"))  # no session started -> no orphan state files
        return f"Error: tmux new-session failed (rc={ns.returncode}): {ns.stderr.strip() or 'check tmux'}"
    append_registry(session, c, command)

    # ≤5s: wait for .log or a sentinel; a quick task's final state is reported directly.
    t0 = time.time()
    while time.time() - t0 < 5.0:
        if _mtime(session, ".log") or any(_mtime(session, e) for e in (".done", ".failed", ".killed")):
            break
        time.sleep(0.1)
    fin = inspect(session)
    if fin.state in ("DONE", "FAILED", "KILLED"):
        ran = _fmt_dur((fin.ended_at or time.time()) - (fin.started_at or time.time()))
        return status_text(session) + f"\n(finished right after launch, ran {ran})"
    if fin.state == "RUNNING":
        slow = not _mtime(session, ".log")
        sentinels = f'"{session_file(session, ".done")}", "{session_file(session, ".failed")}"'
        return (
            f"Launched {session}."
            + (" (slow to start — check with action=status)" if slow else "")
            + f"\nlog: {session_file(session, '.log')}."
            + f"\nWaiting protocol: 1) wait_for(seconds=60, until_file=[{sentinels}]) once, "
            "to confirm the job actually started. 2) If it is still running: do NOT keep "
            "waiting here — if there is other unfinished work, do that first and come back "
            "only when this job's result is actually needed. 3) When you do wait: small "
            f"chunks of a few minutes (e.g. wait_for(seconds=300, until_file=[{sentinels}])) "
            "— never the whole estimated duration in one call. To see what it is doing: "
            "action=status shows the last 30 log lines."
        )
    return (
        f"Error: {session} did not start (no session, no log). cwd/command were validated; "
        "check the tmux server (tmux ls)."
    )


def kill_action(session: str) -> str:
    info = inspect(session)
    if info.state in ("NONE", "LOST") and session_running(session):
        return (f"Error: {session}: {NOT_OURS} Nothing was killed — stop it from the project that "
                "launched it (project=), or ask the user.")
    if info.state in ("NONE", "LOST"):
        return f"{session}: not running (nothing to kill)."
    if info.state == "RUNNING_REMOTE":
        return f"{session} is running on {info.host} — kill it there (the session lives in that host's tmux server)."
    if info.state in ("DONE", "FAILED", "KILLED"):
        return f"{session} already {_state_label(info)}; nothing to kill."

    # Pane process leads the session, so 'ps -s <pane>' lists the whole tree.
    # Target must be '=name:' — without the colon tmux prints '' (rc=0).
    pane = _sh(["tmux", "display-message", "-p", "-t", f"={session}:", "#{pane_pid}"]).stdout.strip()
    pids: list[int] = []
    if pane:
        ps = _sh(["ps", "-o", "pid=", "-s", pane])
        pids = [int(x) for x in ps.stdout.split() if x.strip().isdigit()]

    def alive(p: int) -> bool:
        try:
            os.kill(p, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def sig(signum: int) -> None:
        for p in pids:
            try:
                os.kill(p, signum)
            except ProcessLookupError:
                pass

    # SIGTERM, wait ≤3s, then SIGKILL survivors.
    if pids:
        sig(signal.SIGTERM)
    t0 = time.time()
    while time.time() - t0 < 3.0 and any(alive(p) for p in pids):
        time.sleep(0.1)
    if any(alive(p) for p in pids):
        sig(signal.SIGKILL)
    _sh(["tmux", "kill-session", "-t", f"={session}"])
    time.sleep(0.2)  # reaping is async: don't count zombies as survivors
    survivors = [p for p in pids if alive(p)]

    session_file(session, ".killed").write_text(f"{_now_str()} {HOST}\n")
    if pids:
        if survivors:
            tail = f"; still alive after SIGKILL: {', '.join(map(str, survivors))} (check ps / nvidia-smi)"
        else:
            tail = ", terminated"
        detail = f"process tree: {len(pids)} pid(s){tail}"
    else:
        detail = "process tree: — session killed only"
    return f"{session}: KILLED ({detail}, session killed)."


def list_action() -> str:
    d = base_dir()
    ls = _sh(["tmux", "ls", "-F", "#{session_name}"])
    live = set(n for n in ls.stdout.splitlines() if n.strip())
    names: list[str] = []
    try:
        for f in d.iterdir():
            if f.name.endswith(".log") and f.name != REGISTRY_NAME:
                names.append(f.name[: -len(".log")])
    except OSError:
        pass
    with_last = sorted(
        ((s, max((_mtime(s, e) for e in EXTS), default=0.0)) for s in names),
        key=lambda t: t[1],
        reverse=True,
    )
    out = []
    for s, _ in with_last[:LIST_LIMIT]:
        i = inspect(s, live)
        meta = _meta(s)
        out.append(" | ".join([
            _state_label(i), s, f"host={i.host or '-'}",
            f"launched={_time_str(i.started_at) if i.started_at else '-'}",
            f"ended={_time_str(i.ended_at) if i.ended_at else '-'}",
            f"cwd={meta.get('cwd') or '-'}",
            f"cmd={_clip(_read(s, '.cmd') or '-', 120)}",
            f"note={_clip(meta.get('note') or '-', 300)}",
            f"log={session_file(s, '.log')}",
        ]))
    history = d / REGISTRY_NAME
    if history.exists():
        out.append(f"(every launch, including cleaned-up tasks: {history})")
    return "\n".join(out) if out else "no tasks recorded"


def peek(session: str, lines: int) -> str:
    """capture-pane: the last N lines of ANY session — including shells the
    user opened by hand (status only knows this project's launched tasks)."""
    lines = max(1, min(int(lines), 1000))
    if not session_running(session):
        return f"Error: session {session} is not running (tmux has-session -t ={session} failed)"
    # '=name:' is a PANE target: '=' keeps exact matching (a bare name is a
    # prefix match), the ':' selects the pane — without it tmux answers
    # "can't find pane: =name". (display-message is the same family: it
    # silently returns '' instead of erroring.)
    r = _sh(["tmux", "capture-pane", "-p", "-t", f"={session}:", "-S", f"-{lines}"])
    if r.returncode != 0:
        return f"Error: tmux capture-pane failed (rc={r.returncode}): {r.stderr.strip() or 'check tmux'}"
    body = r.stdout.rstrip("\n")
    return f"--- {session} (last {lines} lines) ---\n{body if body.strip() else '(empty pane)'}"


# ── entry point ──────────────────────────────────────────────────────────────

def run(action: str, session: str | None = None, command: str | None = None,
        cwd: str | None = None, lines: int | None = None,
        project: str | None = None, note: str | None = None) -> str:
    """project: which project's tmux/ state dir to use (global-instance mode;
    the env ZOO_TOOLBOX_HOME pin always wins). tmux sessions themselves live
    in the shared host-wide namespace — only the state files are per-project."""
    try:
        # peek reads any tmux session and no project state
        err = None if action == "peek" else paths.check_project(project)
        if err:
            return f"Error: {err}"
        with paths.call_project(project):
            return _run(action, session=session, command=command, cwd=cwd, lines=lines, note=note)
    except Exception as e:  # every path returns a string; the server never dies
        return f"Error: {type(e).__name__}: {e}"


def _run(action: str, session: str | None = None, command: str | None = None,
         cwd: str | None = None, lines: int | None = None, note: str | None = None) -> str:
    try:
        if action not in ("launch", "status", "kill", "list", "peek"):
            return "Error: action must be one of launch | status | kill | list | peek"
        if action == "peek":
            if not (session and PEEK_RE.match(session)):
                return "Error: session is required for peek (a tmux session name; ':' is not allowed)"
            return peek(session, int(lines or 30))
        if action != "list" and not (session and SESSION_RE.match(session)):
            return (
                f"Error: session is required for {action} and must match "
                "[a-z0-9_-] (1..64 chars, no dots or uppercase)"
            )
        if f"{session}.log" == REGISTRY_NAME:  # its log would overwrite the launch history
            return f"Error: session name {session} is reserved"
        if action == "launch":
            return launch(session, command, cwd, note)
        if action == "status":
            return status_text(session)
        if action == "kill":
            return kill_action(session)
        return list_action()
    except Exception as e:  # every path returns a string; the server never dies
        return f"Error: {type(e).__name__}: {e}"
