"""notify: background event/time watchers -> push (absorbs remind + schedule_prompt).

Why background: this machine is headless (no DISPLAY; wall only reaches
logged-in terminals) and MCP is one-way, so "the condition held / the time
came up" must go to a REAL push channel, and the watcher must not occupy a
conversation turn.

One watcher = an at_seconds time trigger and/or the shared condition set
(until_file/until_match/until_port/until_command, OR semantics — same engine
as wait_for). On fire, one uniform, locatable record (see _push):

    title: zoo-toolbox <project> <id>: <condition>
    body:  <message>
           [id=<id> project=<project> hit=<what matched> at=<local time>]

Delivery order: outbox.log (the always-succeeds audit record, written FIRST —
wall can stall on a box with many stale terminals) -> ntfy -> wall. on_fire_prompt
additionally appends {id, ts, prompt, consumed:false} to the project's
notify/pending_prompts.jsonl; the project rule (.roo/rules/toolbox-resume.md)
makes the agent read them at the start of a conversation (action=prompts) and
mark each one when finished (action=done). If env ZOO_URI_SCHEME is set
(a future `zoo://prompt?text=...`), xdg-open is tried first and the pending file
is skipped on success.

Per-project state: one WatcherManager per state root (paths.home()). The
watcher registry (notify/watchers.json) is the source of truth for THAT root,
shared by every server process using it (one per editor window): each change is
a read-modify-write under a file lock, and a fire must first CLAIM its record
there, so a watcher revived by two servers still pushes once. The root may sit on
a disk shared between hosts: until_port / until_command describe the host the
watcher was started on, so a server on another host does not evaluate them.
`at_seconds` is stored as an ABSOLUTE fire time, so a server restart reconciles
instead of resetting — an already-due watcher fires on startup, an expired one
is marked. Workers carry their own root (no thread-context assumptions), so a
global single instance safely serves every registered project.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import paths
from .conditions import ConditionError, ConditionSet

HOST = os.uname().nodename
DEFAULT_POLL = 5
DEFAULT_OUTBOX = 10
DEFAULT_FINISHED = 20  # finished watchers shown by status
KEEP_FINISHED = 200   # finished records kept in watchers.json (the log is outbox.log)


def _now() -> float:
    return time.time()


def _time_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(ts))


def _now_str() -> str:
    return _time_str(_now())


def _flat(s: str, n: int = 300) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _dir(home: Path) -> Path:
    d = home / "notify"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _watchers_file(home: Path) -> Path:
    return _dir(home) / "watchers.json"


def _outbox_file(home: Path) -> Path:
    return _dir(home) / "outbox.log"


def _pending_file(home: Path) -> Path:
    return _dir(home) / "pending_prompts.jsonl"


# ── registry (atomic) ────────────────────────────────────────────────────────

def _read_watchers(home: Path) -> list[dict]:
    """Raises on an unreadable/corrupt file: a writer must not mistake that
    for an empty registry and overwrite it."""
    try:
        raw = _watchers_file(home).read_text()
    except FileNotFoundError:
        return []
    if not raw.strip():
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError(f"{_watchers_file(home)} is not a JSON list")
    return data


def _load_watchers(home: Path) -> list[dict]:
    try:
        return _read_watchers(home)
    except (OSError, ValueError):
        return []


def _write_atomic(p: Path, text: str) -> None:
    # unique tmp: a crashed run's leftover must not collide on os.replace
    tmp = p.with_name(f".{p.name}.tmp-{threading.get_ident()}-{uuid.uuid4().hex[:8]}")
    tmp.write_text(text)
    os.replace(tmp, p)


def _save_watchers(items: list[dict], home: Path) -> None:
    _write_atomic(_watchers_file(home), json.dumps(items, ensure_ascii=False, indent=1))


# Threads first, then processes: on NFS flock is emulated with per-process
# locks, which do not exclude threads of the same process.
_REG_LOCK = threading.Lock()


@contextmanager
def _locked(home: Path):
    with _REG_LOCK, open(_dir(home) / ".watchers.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


@contextmanager
def _registry(home: Path):
    """Locked read-modify-write: yields the records, saves them on exit."""
    with _locked(home):
        items = _read_watchers(home)
        yield items
        items.sort(key=lambda r: _seq_of(r.get("id")))
        finished = [r for r in items if r.get("state") != "pending"]
        drop = {id(r) for r in finished[:-KEEP_FINISHED]}
        _save_watchers([r for r in items if id(r) not in drop], home)


def _find(items: list[dict], wid: str) -> dict | None:
    return next((r for r in items if r.get("id") == wid), None)


# ── push tiers ───────────────────────────────────────────────────────────────

def _ntfy_target(watch: dict) -> str | None:
    env = os.environ.get("NTFY_URL") or ""
    if env.startswith("${"):  # Zoo leaves ${env:NTFY_URL} as is when it is not set
        env = ""
    t = watch.get("topic") or env
    if not t:
        return None
    t = t.strip()
    return t if t.startswith("http") else "https://ntfy.sh/" + t.strip("/")


def _header(s: str) -> str:
    """One header-safe line. HTTP headers are latin-1, so anything beyond
    ASCII goes as RFC 2047, which ntfy decodes."""
    s = " ".join(s.split())[:100]
    if s.isascii() and s.isprintable():
        return s
    return "=?UTF-8?B?" + base64.b64encode(s.encode("utf-8", "replace")).decode() + "?="


def _ntfy_push(url: str, title: str, message: str) -> str | None:
    """None = delivered; otherwise why not."""
    try:
        req = urllib.request.Request(
            url, data=message.encode("utf-8", "replace"),
            headers={"Title": _header(title), "Content-Type": "text/plain"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=5):  # non-2xx raises
            return None
    except Exception as e:
        return " ".join(f"{type(e).__name__}: {e}".split())[:200]


def _wall_push(message: str) -> bool:
    try:
        r = subprocess.run(["wall", message], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _outbox_push(w: dict, summary: str, message: str, home: Path) -> None:
    # The always-succeeds audit tier. One line per fire; every field is
    # grep-able — the push body's meta line maps 1:1 to this:
    #   time | project | id | condition | message
    # (message flattened, so the last n lines are the last n fires)
    message = " ".join(message.splitlines())
    with open(_outbox_file(home), "a") as fh:
        fh.write(f"{_now_str()} | {paths.project_name_for(home)} | {w['id']} | {summary} | {message}\n")


def _summary(w: dict) -> str:
    parts = []
    if w.get("at_seconds"):
        parts.append(f"at +{w['at_seconds']}s")
    for f in w.get("until_file") or []:
        parts.append(f"`{Path(f).name}` exists")
    if w.get("until_match"):
        parts.append(f"match `{w['until_match']}`")
    if w.get("until_port"):
        parts.append(f"port {w['until_port']}")
    if w.get("until_command"):
        cmd = w["until_command"].replace("\n", " ")
        parts.append(f"cmd `{cmd[:80]}`")
    return " / ".join(parts) or "watcher"


def _uri_scheme_push(prompt: str) -> bool:
    """Future hook: env ZOO_URI_SCHEME, e.g. `zoo` -> xdg-open zoo://prompt?text=..."""
    scheme = os.environ.get("ZOO_URI_SCHEME")
    if not scheme:
        return False
    url = f"{scheme}://prompt?text={urllib.parse.quote(prompt)}"
    try:
        r = subprocess.run(["xdg-open", url], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _fire_pending_prompt(wid: str, prompt: str, home: Path) -> None:
    if _uri_scheme_push(prompt):
        return  # injected directly; no pending file needed (the rule may go away)
    with _locked(home), open(_pending_file(home), "a") as fh:  # done rewrites this file
        fh.write(json.dumps({"id": wid, "ts": _now(), "prompt": prompt, "consumed": False},
                            ensure_ascii=False) + "\n")


def _prompt_lines(home: Path) -> list[tuple[str, dict | None, str]]:
    """(id, entry, raw line) per line; entry None = not a prompt record. An
    entry without an id (added by hand) is addressed by its line number."""
    try:
        lines = _pending_file(home).read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for i, raw in enumerate(lines, 1):
        try:
            e = json.loads(raw)
        except ValueError:
            e = None
        if not isinstance(e, dict) or not e.get("prompt"):
            e = None
        out.append((str((e or {}).get("id") or f"p{i}"), e, raw))
    return out


def _prompts(home: Path) -> str:
    todo = [(wid, e) for wid, e, _ in _prompt_lines(home) if e and not e.get("consumed")]
    if not todo:
        return "no pending prompts"
    out = []
    for wid, e in todo:
        ts = e.get("ts")
        when = f" (due {_time_str(ts)})" if isinstance(ts, (int, float)) else ""
        out.append(f"{wid}{when}: {e['prompt']}")
    out.append("After finishing one: notify(action=done, id=<its id>).")
    return "\n".join(out)


def _prompt_done(wid: str, home: Path) -> str:
    with _locked(home):
        lines = _prompt_lines(home)
        hits = [e for i, e, _ in lines if e and i == wid]
        if not hits:
            return f"Error: no prompt with id {wid}"
        if all(e.get("consumed") for e in hits):
            return f"{wid}: already done"
        for e in hits:
            e.update(consumed=True, consumed_at=_now())
        _write_atomic(_pending_file(home), "".join(
            (json.dumps(e, ensure_ascii=False) if e and i == wid else raw) + "\n" for i, e, raw in lines))
    return f"{wid}: done"


def _push(w: dict, hit_detail: str | None, home: Path) -> str | None:
    """Uniform, locatable format on every channel:

        title (ntfy Title / wall prefix):
            zoo-toolbox <project> <id>: <condition summary>
        body (ntfy message / wall rest / outbox message column):
            <your message>
            [id=<id> project=<project> hit=<what matched> at=<local time>]

    `id`+`project` in the body map 1:1 onto outbox.log lines and the
    `notify status` list — find any push by grepping either.

    Returns the ntfy outcome ("ok" / "FAILED: why"), None if ntfy is not set up.
    """
    # label from the root, not the request ContextVar: _push runs in the
    # worker thread, whose context is empty — and a worker must report the
    # project the watcher belongs to, even if another project's call is
    # in flight on another thread.
    project = paths.project_name_for(home)
    summary = _summary(w)
    title = f"zoo-toolbox {project} {w['id']}: {summary}"
    body = w.get("message") or ""
    meta = f"[id={w['id']} project={project}"
    if hit_detail:
        meta += f" hit={hit_detail}"
    meta += f" at={_now_str()}]"
    full = f"{body}\n{meta}" if body else meta
    # outbox FIRST: delivery tiers below must never be able to delay the
    # audit record (wall can stall on a box with many stale terminals).
    _outbox_push(w, summary, full, home)
    url = _ntfy_target(w)
    ntfy = None
    if url:
        err = _ntfy_push(url, title, full)
        ntfy = f"FAILED: {err}" if err else "ok"
    _wall_push(f"{title} :: {full}")
    if w.get("on_fire_prompt"):
        _fire_pending_prompt(w["id"], w["on_fire_prompt"], home)
    return ntfy


# ── watcher manager ──────────────────────────────────────────────────────────

class _Watcher:
    def __init__(self, rec: dict, cs: ConditionSet | None):
        self.rec = rec
        self.cs = cs
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._next_check = 0.0

    @property
    def state(self) -> str:
        return self.rec["state"]


class WatcherManager:
    """All watchers of ONE state root (one project's notify/ dir)."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self._watchers: dict[str, _Watcher] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._pool: list[threading.Thread] = []
        self._pool_lock = threading.Lock()

    # ── lifecycle ─────────────────────────────────────────────────────
    def reconcile(self) -> None:
        """Load the registry and revive pending watchers (the restart path).

        Collect under the lock, spawn outside it: _spawn takes the same lock."""
        to_spawn = []
        with self._lock:
            for rec in _load_watchers(self.home):
                wid = rec.get("id")
                if not wid or rec.get("state") != "pending" or wid in self._watchers:
                    continue
                to_spawn.append(rec)
        for rec in to_spawn:
            self._spawn(rec)

    def close(self) -> None:
        with self._lock:
            for w in self._watchers.values():
                w.stop.set()
        for t in self._pool:
            t.join(timeout=1.0)
        self._pool.clear()

    # ── ids / registry plumbing ───────────────────────────────────────
    def _add(self, rec: dict) -> None:
        """Mint the id and store the record in one locked step, so neither a
        concurrent call nor another server process can take the same id."""
        with _registry(self.home) as items:
            # _seq too: ids stay unique even if the file was deleted meanwhile
            self._seq = max([self._seq, *(_seq_of(r.get("id")) for r in items)]) + 1
            rec["id"] = f"n{self._seq}"
            items.append(rec)

    def _claim(self, w: _Watcher, state: str) -> bool:
        """Move a pending record to its final state; False if it already left
        pending (fired by another server, or cancelled)."""
        with _registry(self.home) as items:
            rec = _find(items, w.rec["id"])
            if rec is None:  # file deleted under us: still our watcher
                rec = dict(w.rec)
                items.append(rec)
            won = rec.get("state") == "pending"
            if won:
                rec["state"] = state
                rec["fired_at"] = _now()
        w.rec.update(rec)
        return won

    def _register(self, rec: dict) -> _Watcher:
        local = rec.get("host") in (None, HOST)
        try:
            cs = ConditionSet.parse(
                rec.get("until_file"), rec.get("until_match"),
                rec.get("until_port") if local else None,
                rec.get("until_command") if local else None,
            )
        except ConditionError:
            cs = None
        w = _Watcher(rec, cs)
        with self._lock:
            self._watchers[rec["id"]] = w
        return w

    # ── worker ────────────────────────────────────────────────────────
    def _spawn(self, rec: dict) -> _Watcher:
        """start must return in seconds — the worker only blocks itself."""
        w = self._register(rec)
        w.stop.clear()
        t = threading.Thread(target=self._loop, args=(w,), name=f"watch-{w.rec['id']}", daemon=True)
        w.thread = t
        with self._pool_lock:
            self._pool.append(t)
        t.start()
        return w

    def _loop(self, w: _Watcher) -> None:
        while not w.stop.is_set():
            now = _now()
            rec = w.rec
            # expiry
            exp = rec.get("expires_after") or 0
            if exp and now - rec["created"] > exp:
                self._finish(w, "expired")
                return
            # time trigger (1s precision)
            fire_at = rec.get("fire_at") or 0
            if fire_at and now >= fire_at:
                self._fire(w, None)
                return
            # condition trigger at its own poll interval
            if now >= w._next_check:
                w._next_check = now + max(1, float(rec.get("poll_seconds") or DEFAULT_POLL))
                # another server on this root may have fired or cancelled it
                disk = _find(_load_watchers(self.home), rec["id"])
                if disk and disk.get("state") != "pending":
                    rec.update(disk)
                    return
                try:
                    hit = w.cs.check() if w.cs else None
                except ConditionError:
                    continue
                if w.stop.is_set():  # stopped while the check was running
                    return
                if hit:
                    self._fire(w, hit.detail)
                    return
            # sleep ≤1s (at_seconds precision) or until the stop event
            next_wake = fire_at if (fire_at and fire_at > now) else now + 1
            if w.stop.wait(min(1.0, max(0.05, next_wake - now))):
                return

    def _fire(self, w: _Watcher, hit_detail: str | None) -> None:
        try:
            won = self._claim(w, "fired")
        except (OSError, ValueError) as e:
            # registry unusable: a possible duplicate beats a lost alert
            print(f"zoo-toolbox: cannot claim {w.rec['id']}: {e}", file=sys.stderr)
            w.rec["state"] = "fired"
            won = True
        w.stop.set()
        if not won:
            return
        ntfy = _push(w.rec, hit_detail, self.home)
        if ntfy:
            w.rec["ntfy"] = ntfy
            try:
                with _registry(self.home) as items:
                    rec = _find(items, w.rec["id"])
                    if rec:
                        rec["ntfy"] = ntfy
            except (OSError, ValueError):
                pass  # only the delivery note is lost

    def _finish(self, w: _Watcher, state: str) -> None:
        try:
            self._claim(w, state)
        except (OSError, ValueError) as e:
            print(f"zoo-toolbox: cannot mark {w.rec['id']} {state}: {e}", file=sys.stderr)
        w.stop.set()

    # ── public actions ────────────────────────────────────────────────
    def start(self, watch: dict) -> str:
        rec, err = _validate(watch)
        if err:
            return f"Error: {err}"
        rec["host"] = HOST
        rec["state"] = "pending"
        rec["created"] = _now()
        rec["fired_at"] = None
        at = rec.get("at_seconds")
        rec["fire_at"] = rec["created"] + at if at else None
        self._add(rec)
        self._spawn(rec)
        bits = [f"watcher {rec['id']} — {_summary(rec)}"]
        if rec.get("on_fire_prompt"):
            bits.append("(on fire: push + pending prompt for the next conversation)")
        return " ".join(bits)

    def status(self, n: int = DEFAULT_FINISHED) -> str:
        """All pending watchers + the newest n finished ones."""
        items = _read_watchers(self.home)
        if not items:
            return f"no watchers ({paths.project_name_for(self.home)})"
        items.sort(key=lambda r: _seq_of(r.get("id")))
        finished = [r for r in items if r.get("state") != "pending"]
        hidden = {id(r) for r in finished[:-max(1, int(n))]}
        out = [f"({len(hidden)} older finished not shown; n=<count> shows more)"] if hidden else []
        for r in items:
            if id(r) in hidden:
                continue
            # fired_at is the end time of any finished record, also cancelled/expired
            when = f" {r.get('state')}_at={_time_str(r['fired_at'])}" if r.get("fired_at") else ""
            if r.get("state") == "pending":
                when = f" since={_time_str(r['created'])}" if r.get("created") else ""
                when += f" due={_time_str(r['fire_at'])}" if r.get("fire_at") else ""
            ntfy = f" ntfy={r['ntfy']}" if r.get("ntfy") else ""
            host = f" host={r['host']}" if r.get("host") not in (None, HOST) else ""
            prompt = f"  on_fire_prompt={_flat(r['on_fire_prompt'])}" if r.get("on_fire_prompt") else ""
            out.append(f"{r.get('id')}  {r.get('state')}{when}{ntfy}{host}  {_summary(r)}"
                       f"  message={_flat(r.get('message') or '-')}{prompt}")
        return "\n".join(out)

    def cancel(self, wid: str) -> str:
        # through the registry, so it also stops a watcher another server runs
        if _find(_read_watchers(self.home), wid) is None:
            return f"Error: unknown watcher id {wid}"
        with _registry(self.home) as items:
            rec = _find(items, wid)
            state = rec.get("state") if rec else "gone"
            if state == "pending":
                rec["state"] = "cancelled"
                rec["fired_at"] = _now()
        with self._lock:
            w = self._watchers.get(wid)
        if state != "pending":
            return f"{wid}: already {state}; nothing to cancel"
        if w:
            w.stop.set()
            w.rec.update(rec)
        return f"{wid}: cancelled"

    def outbox(self, n: int = DEFAULT_OUTBOX) -> str:
        try:
            lines = _outbox_file(self.home).read_text().splitlines()
        except OSError:
            return "(outbox empty)"
        n = max(1, min(int(n), 200))
        tail = lines[-n:]
        return "\n".join(tail) if tail else "(outbox empty)"


def _seq_of(wid: str) -> int:
    m = re.match(r"^n(\d+)$", str(wid or ""))
    return int(m.group(1)) if m else 0


# ── start(watch) validation ──────────────────────────────────────────────────

def _validate(watch: Any) -> tuple[dict, str | None]:
    if not isinstance(watch, dict):
        return {}, "watch must be an object"
    for k in ("message", "topic", "on_fire_prompt", "until_match", "until_command"):
        if watch.get(k) is not None and not isinstance(watch[k], str):
            return {}, f"watch.{k} must be a string"
    message = (watch.get("message") or "").strip()
    if not message:
        return {}, "watch.message is required (the push text)"
    at = watch.get("at_seconds")
    if at is not None:
        try:
            at = int(at)
        except (TypeError, ValueError):
            return {}, "at_seconds must be an integer (seconds from now)"
        if not at >= 1:
            return {}, "at_seconds must be >= 1"
    poll = watch.get("poll_seconds", DEFAULT_POLL)
    try:
        poll = int(poll)
    except (TypeError, ValueError):
        return {}, "poll_seconds must be an integer"
    if not 1 <= poll <= 3600:
        return {}, "poll_seconds must be 1..3600"
    expires = watch.get("expires_after", 0)
    try:
        expires = int(expires)
    except (TypeError, ValueError):
        return {}, "expires_after must be an integer"
    if expires < 0:
        return {}, "expires_after must be >= 0"
    until_file = watch.get("until_file") or []
    if isinstance(until_file, str):
        until_file = [until_file]
    if not isinstance(until_file, list) or not all(isinstance(x, str) for x in until_file):
        return {}, "until_file must be a list of path strings"
    rec = {
        "message": message,
        "topic": watch.get("topic") or None,
        "on_fire_prompt": (watch.get("on_fire_prompt") or "").strip() or None,
        "at_seconds": at,
        "poll_seconds": poll,
        "expires_after": expires,
        "until_file": until_file,
        "until_match": watch.get("until_match") or None,
        "until_port": watch.get("until_port") or None,
        "until_command": watch.get("until_command") or None,
    }
    # at_seconds and/or at least one until_* — both together = OR.
    # A pure at_seconds watcher (remind) has no conditions: skip the parse.
    has_until = bool(rec["until_file"] or rec["until_match"] or rec["until_port"] or rec["until_command"])
    if not (at or has_until):
        return {}, "watch needs at_seconds and/or at least one until_* condition"
    if has_until:
        try:
            ConditionSet.parse(rec["until_file"], rec["until_match"], rec["until_port"],
                               rec["until_command"], seconds=600)
        except ConditionError as e:
            return {}, str(e)
    return rec, None


# ── per-root managers ────────────────────────────────────────────────────────

_mgrs: dict[str, WatcherManager] = {}
_mgrs_lock = threading.Lock()


def manager() -> WatcherManager:
    """The manager for the CURRENT call's state root (paths.home()).

    First use per root reconciles that project's registry (restart-safe).
    """
    return _manager_for(paths.home())


def reconcile_all() -> None:
    """Server start: revive pending watchers of EVERY project, not only the
    default one. A project without a registry file is left untouched."""
    for root in paths.all_roots():
        try:
            if (root / "notify" / "watchers.json").exists():
                _manager_for(root)
        except Exception as e:  # one broken project must not block the others
            print(f"zoo-toolbox: cannot resume watchers in {root}: {e}", file=sys.stderr)


def _manager_for(root: Path) -> WatcherManager:
    with _mgrs_lock:
        m = _mgrs.get(str(root))
        if m is None:
            m = WatcherManager(root)
            m.reconcile()
            _mgrs[str(root)] = m
        return m


def reset_for_tests() -> None:
    with _mgrs_lock:
        for m in _mgrs.values():
            m.close()
        _mgrs.clear()


def run(action: str, watch: dict | None = None, id: str | None = None,
        n: int | None = None, project: str | None = None) -> str:
    """project: which project's notify/ state to use (global-instance mode;
    the env ZOO_TOOLBOX_HOME pin always wins). See paths.py."""
    try:
        err = paths.check_project(project)
        if err:
            return f"Error: {err}"
        with paths.call_project(project):
            m = manager()
            if action == "start":
                if not isinstance(watch, dict):
                    return "Error: action=start needs the watch object"
                return m.start(watch)
            if action == "status":
                return m.status(int(n or DEFAULT_FINISHED))
            if action == "prompts":
                return _prompts(m.home)
            if action == "done":
                if not id:
                    return "Error: action=done needs the prompt id (see action=prompts)"
                return _prompt_done(id, m.home)
            if action == "cancel":
                if not id:
                    return "Error: action=cancel needs the watcher id"
                return m.cancel(id)
            if action == "outbox":
                return m.outbox(int(n or DEFAULT_OUTBOX))
            return "Error: action must be one of start | status | cancel | outbox | prompts | done"
    except Exception as e:  # every path returns a string; the server never dies
        return f"Error: {type(e).__name__}: {e}"
