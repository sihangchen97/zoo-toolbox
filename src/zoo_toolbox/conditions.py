"""The shared condition engine: wait_for and notify both evaluate these.

One ConditionSet = up to 4 independent conditions with OR semantics
(at least one, or an at_seconds time trigger on the notify side).
  until_file     — any of 1..8 absolute paths exists
  until_match    — regex found in the newest 4MB (+4KB overlap) of the until_file files
  until_port     — TCP port accepts a connection ("8000" = 127.0.0.1, "host:8000")
  until_command  — shell command exits 0 (covers pgrep / nvidia-smi / anything custom)

The file-scan state machine is the port of tools/wait-for.ts: per-file inode,
read offset, previous chunk's tail (matches can span reads), mtime for
in-place rewrites, and a 4MB look-back ceiling so a fast-growing log never
forces a full re-read.
"""
from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

TICK = 1.0          # poll interval (s)
PORT_EVERY = 2.0    # port probe interval (s)
READ_MAX = 4 * 1024 * 1024   # look-back ceiling per file
OVERLAP = 4 * 1024           # re-scanned tail: matches can span chunk boundaries
LINE_MAX = 200               # a matched line, truncated for the reply
COMMAND_MAX = 60.0           # ceiling for one until_command run (s)


class ConditionError(ValueError):
    """Bad parameters — the caller returns the message to the agent."""


@dataclass
class Hit:
    kind: str      # file | match | port | command
    detail: str


@dataclass
class ConditionSet:
    files: list[Path] = field(default_factory=list)
    pattern: "re.Pattern[str] | None" = None
    port: "tuple[str, int] | None" = None
    command: str | None = None
    tick: float = TICK
    port_every: float = PORT_EVERY

    # per-run scan state (a set is never reused across a bounded wait)
    _scan: dict = field(default_factory=dict, init=False)       # path -> {ino,offset,tail,mtime}
    _last_port_check: float = field(default=0.0, init=False)
    _seen: set = field(default_factory=set, init=False)

    # ── construction ──────────────────────────────────────────────────
    @staticmethod
    def parse(
        until_file: list[str] | None,
        until_match: str | None,
        until_port: str | int | None,
        until_command: str | None,
        seconds: int | None = None,
    ) -> "ConditionSet":
        # seconds is optional here: notify validates its own bounds; wait_for
        # always passes 1..600 and gets the check back for free.
        if seconds is not None and not 1 <= seconds <= 600:
            raise ConditionError("seconds must be 1..600")
        files: list[Path] = []
        for p in until_file or []:
            if not p:
                continue
            if p == "~":
                files.append(Path.home())
            elif p.startswith("~/"):
                files.append(Path.home() / p[2:])
            elif p.startswith("/"):
                files.append(Path(p))
            else:
                # The MCP server knows no workspace — a relative path is a
                # mistake the agent must fix, not something to rebase silently.
                raise ConditionError(
                    f'relative path "{p}" is not accepted; pass an absolute path '
                    "(or ~) — the MCP server has no workspace to resolve against"
                )
        if len(files) > 8:
            raise ConditionError("until_file accepts at most 8 paths")

        pattern = None
        if until_match:
            if not files:
                raise ConditionError("until_match requires until_file (the files to search)")
            try:
                pattern = re.compile(until_match)
            except re.error as e:
                raise ConditionError(f"until_match is not a valid regex: {e}") from e

        port = None
        if until_port is not None and until_port != "":
            until_port = str(until_port)  # agents often pass a bare 8000
            parts = until_port.split(":")
            if len(parts) > 2:
                raise ConditionError(
                    f'until_port "{until_port}" — expected "port" or "host:port"; use a hostname for IPv6'
                )
            host = parts[0] if len(parts) == 2 else "127.0.0.1"
            if not host:
                raise ConditionError(f'until_port "{until_port}" — missing host')
            try:
                pnum = int(parts[-1])
            except ValueError as e:
                raise ConditionError(f'until_port "{until_port}" — port is not an integer') from e
            if not 1 <= pnum <= 65535:
                raise ConditionError(f'until_port "{until_port}" — port must be an integer 1..65535')
            port = (host, pnum)

        command = (until_command or "").strip() or None

        cs = ConditionSet(files=files, pattern=pattern, port=port, command=command)
        if not cs.has_condition:
            raise ConditionError(
                "wait_for requires at least one condition (until_file / until_match / until_port / "
                "until_command) — pure timed waits are disabled"
            )
        return cs

    @property
    def has_condition(self) -> bool:
        return bool(self.files or self.port or self.command)

    def describe(self) -> list[str]:
        """One human line per active condition (for status messages)."""
        if self.files:
            if self.pattern is None:
                lines = [f"`{f.name}` exists" for f in self.files]
            else:
                lines = [f"`{f.name}` contains `{self.pattern.pattern}`" for f in self.files]
        else:
            lines = []
        if self.port:
            lines.append(f"port `{self.port[0]}:{self.port[1]}` accepts connections")
        if self.command is not None:
            cmd = self.command.replace("\n", " ")
            lines.append(f"command exits 0: `{cmd[:120]}`")
        return lines

    # ── one check pass (OR semantics) ─────────────────────────────────
    def check(self, budget: float = COMMAND_MAX) -> Hit | None:
        """budget: how long until_command may run in this pass (s)."""
        for f in self.files:
            st = _stat(f)
            if st is None:
                continue
            self._seen.add(f)
            if self.pattern is None:
                return Hit("file", str(f))
            if st.is_dir:
                raise ConditionError(f"cannot read {f}: path is a directory")
            size, ino, mtime = st.size, st.inode, st.mtime
            rec = self._scan.get(f)
            # rotated in (new inode) or truncated: start over
            if rec is None or rec["ino"] != ino or size < rec["offset"]:
                rec = {"ino": ino, "offset": 0, "tail": b"", "mtime": 0.0}
                self._scan[f] = rec
            start = max(rec["offset"], size - READ_MAX)
            if size <= start and mtime > rec["mtime"]:
                # in-place rewrite (same size, newer mtime): bytes changed — re-scan
                rec = {"ino": ino, "offset": 0, "tail": b"", "mtime": 0.0}
                self._scan[f] = rec
                start = max(rec["offset"], size - READ_MAX)
            if size <= start:
                continue
            chunk = _read_range(f, start, size - start)
            if chunk is None:
                continue
            # the tail only continues into this chunk if no bytes were skipped
            data = (rec["tail"] if start == rec["offset"] else b"") + chunk
            text = data.decode("utf-8", "replace")
            m = self.pattern.search(text)
            if m:
                return Hit("match", f'{f}: "{_line_at(text, m.start())}"')
            rec["offset"] = start + len(chunk)
            rec["tail"] = data[-OVERLAP:]  # of data, not chunk: a match can span many small reads
            rec["mtime"] = mtime
        if self.port and time.monotonic() - self._last_port_check >= self.port_every:
            self._last_port_check = time.monotonic()
            if _probe_port(self.port[0], self.port[1]):
                return Hit("port", f"{self.port[0]}:{self.port[1]}")
        if self.command is not None and command_ok(self.command, min(budget, COMMAND_MAX)):
            return Hit("command", self.command[:200])
        return None

    def unseen(self) -> list[Path]:
        return [f for f in self.files if f not in self._seen]


class _St:
    __slots__ = ("size", "inode", "mtime", "is_dir")

    def __init__(self, size: int, inode: int, mtime: float, is_dir: bool):
        self.size, self.inode, self.mtime, self.is_dir = size, inode, mtime, is_dir


def _stat(p: Path):
    try:
        s = os.stat(p)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConditionError(f"cannot read {p}: {e.strerror or e}") from e
    return _St(s.st_size, s.st_ino, s.st_mtime, os.path.isdir(p))


def _read_range(p: Path, start: int, length: int) -> bytes | None:
    try:
        with open(p, "rb") as fh:
            fh.seek(start)
            return fh.read(length)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConditionError(f"cannot read {p}: {e.strerror or e}") from e


def _line_at(text: str, idx: int) -> str:
    start = text.rfind("\n", 0, idx) + 1
    end = text.find("\n", idx)
    if end < 0:
        end = len(text)
    line = text[start:end].replace("\r", "").strip()
    return line[:LINE_MAX] + ("…" if len(line) > LINE_MAX else "")


def _probe_port(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def command_ok(command: str, timeout: float = COMMAND_MAX) -> bool:
    """Run a condition command; exit 0 = condition met. Never raises.

    Own process group: a timeout must stop the whole pipeline, not only the
    shell (each poll would otherwise leave another orphan behind)."""
    try:
        p = subprocess.Popen(command, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        return False
    try:
        return p.wait(timeout=timeout) == 0
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        return False
