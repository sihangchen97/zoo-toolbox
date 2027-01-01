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
additionally appends {ts, prompt, consumed:false} to the project's
notify/pending_prompts.jsonl; a my_zoo rule (rules/pending-prompts.md) makes the
agent consume them at the start of a conversation. If env ZOO_URI_SCHEME is set
(a future `zoo://prompt?text=...`), xdg-open is tried first and the pending file
is skipped on success.

Per-project state: one WatcherManager per state root (paths.home()). The
watcher registry (notify/watchers.json) is the source of truth for THAT root:
`at_seconds` is stored as an ABSOLUTE fire time, so a server restart reconciles
instead of resetting — an already-due watcher fires on startup, an expired one
is marked. Workers carry their own root (no thread-context assumptions), so a
global single instance safely serves every registered project.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import paths
from .conditions import ConditionError, ConditionSet

DEFAULT_POLL = 5
DEFAULT_OUTBOX = 10


def _now() -> float:
    return time.time()


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())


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

def _load_watchers(home: Path) -> list[dict]:
    try:
        raw = _watchers_file(home).read_text()
        if not raw.strip():
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_watchers(items: list[dict], home: Path) -> None:
    # unique tmp: persist is now serialized under the manager lock, but a
    # fixed tmp name would still let a crashed prior run's file, or any
    # off-lock caller, collide with this one on os.replace.
    p = _watchers_file(home)
    tmp = p.with_name(f".{p.name}.tmp-{threading.get_ident()}-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1))
    os.replace(tmp, p)


# ── push tiers ───────────────────────────────────────────────────────────────

def _ntfy_target(watch: dict) -> str | None:
    t = watch.get("topic") or os.environ.get("NTFY_URL") or None
    if not t:
        return None
    t = t.strip()
    return t if t.startswith("http") else "https://ntfy.sh/" + t.strip("/")


def _ntfy_push(url: str, title: str, message: str) -> bool:
    try:
        req = urllib.request.Request(
            url, data=message.encode("utf-8"),
            headers={"Title": title[:100], "Content-Type": "text/plain"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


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


def _fire_pending_prompt(prompt: str, home: Path) -> None:
    if _uri_scheme_push(prompt):
        return  # injected directly; no pending file needed (the rule may go away)
    with open(_pending_file(home), "a") as fh:
        fh.write(json.dumps({"ts": _now(), "prompt": prompt, "consumed": False}, ensure_ascii=False) + "\n")


def _push(w: dict, hit_detail: str | None, home: Path) -> None:
    """Uniform, locatable format on every channel:

        title (ntfy Title / wall prefix):
            zoo-toolbox <project> <id>: <condition summary>
        body (ntfy message / wall rest / outbox message column):
            <your message>
            [id=<id> project=<project> hit=<what matched> at=<local time>]

    `id`+`project` in the body map 1:1 onto outbox.log lines and the
    `notify status` list — find any push by grepping either.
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
    if url and not _ntfy_push(url, title, full):
        pass  # degrade silently: outbox already has the record
    _wall_push(f"{title} :: {full}")
    if w.get("on_fire_prompt"):
        _fire_pending_prompt(w["on_fire_prompt"], home)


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

        Collect under the lock, spawn outside it: _spawn -> _persist takes
        the same lock, and the two must never nest."""
        to_spawn = []
        with self._lock:
            for rec in _load_watchers(self.home):
                wid = rec.get("id")
                if not wid or rec.get("state") != "pending":
                    continue
                if wid in self._watchers:
                    continue
                self._seq = max(self._seq, _seq_of(wid))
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
    def _new_id(self) -> str:
        # MCP handles calls concurrently: the id must be minted under the
        # lock, or two start() calls race on _seq and clobber each other's
        # watcher in the registry (dict is keyed by id).
        with self._lock:
            self._seq += 1
            return f"n{self._seq}"

    def _register(self, rec: dict) -> _Watcher:
        cs = None
        try:
            cs = ConditionSet.parse(
                rec.get("until_file"), rec.get("until_match"),
                rec.get("until_port"), rec.get("until_command"),
            )
        except ConditionError:
            cs = None
        w = _Watcher(rec, cs)
        with self._lock:
            self._watchers[w.rec["id"]] = w
        self._persist()
        return w

    def _persist(self) -> None:
        # snapshot AND write under the same lock: two concurrent start()s each
        # persist, and letting the write out of the lock lets a slower thread
        # land an older snapshot last (or collide on the tmp path).
        with self._lock:
            items = sorted(self._watchers.values(), key=lambda w: _seq_of(w.rec["id"]))
            _save_watchers([w.rec for w in items], self.home)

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
            if w.cs and now >= w._next_check:
                w._next_check = now + max(1, float(rec.get("poll_seconds") or DEFAULT_POLL))
                try:
                    hit = w.cs.check()
                except ConditionError:
                    continue
                if hit:
                    self._fire(w, hit.detail)
                    return
            # sleep ≤1s (at_seconds precision) or until the stop event
            next_wake = fire_at if (fire_at and fire_at > now) else now + 1
            if w.stop.wait(min(1.0, max(0.05, next_wake - now))):
                return

    def _fire(self, w: _Watcher, hit_detail: str | None) -> None:
        if w.state != "pending":
            return
        w.rec["state"] = "fired"
        w.rec["fired_at"] = _now()
        self._persist()
        _push(w.rec, hit_detail, self.home)
        w.stop.set()

    def _finish(self, w: _Watcher, state: str) -> None:
        if w.state != "pending":
            return
        w.rec["state"] = state
        w.rec["fired_at"] = _now()
        self._persist()
        w.stop.set()

    # ── public actions ────────────────────────────────────────────────
    def start(self, watch: dict) -> str:
        rec, err = _validate(watch)
        if err:
            return f"Error: {err}"
        rec["id"] = self._new_id()
        rec["state"] = "pending"
        rec["created"] = _now()
        rec["fired_at"] = None
        at = rec.get("at_seconds")
        rec["fire_at"] = rec["created"] + at if at else None
        w = self._spawn(rec)
        bits = [f"watcher {rec['id']} — {_summary({**rec, '_cs': w.cs})}"]
        if rec.get("on_fire_prompt"):
            bits.append("(on fire: push + pending prompt for the next conversation)")
        return " ".join(bits)

    def status(self) -> str:
        items = list(self._watchers.values())
        # the registry may hold records of a dead process — merge those in
        seen = {w.rec["id"] for w in items}
        for rec in _load_watchers(self.home):
            if rec.get("id") not in seen:
                items.append(_Watcher(rec, None))
        if not items:
            return f"no watchers ({paths.project_name_for(self.home)})"
        out = []
        for w in sorted(items, key=lambda w: _seq_of(w.rec["id"])):
            r = w.rec
            fired = f" fired={time.strftime('%F %T', time.localtime(r['fired_at']))}" if r.get("fired_at") else ""
            out.append(f"{r['id']}  {r['state']}{fired}  {_summary({**r, '_cs': w.cs})}  message={r.get('message') or '-'}")
        return "\n".join(out)

    def cancel(self, wid: str) -> str:
        with self._lock:
            w = self._watchers.get(wid)
        if w is None:
            for rec in _load_watchers(self.home):
                if rec.get("id") == wid:
                    return f"Error: {wid} is not a live watcher (registry says {rec.get('state')})"
            return f"Error: unknown watcher id {wid}"
        if w.state != "pending":
            return f"{wid}: already {w.state}; nothing to cancel"
        w.stop.set()
        w.rec["state"] = "cancelled"
        w.rec["fired_at"] = _now()
        self._persist()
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
    m = re.match(r"^n(\d+)$", wid or "")
    return int(m.group(1)) if m else 0


# ── start(watch) validation ──────────────────────────────────────────────────

def _validate(watch: Any) -> tuple[dict, str | None]:
    if not isinstance(watch, dict):
        return {}, "watch must be an object"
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
    root = paths.home()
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
                return m.status()
            if action == "cancel":
                if not id:
                    return "Error: action=cancel needs the watcher id"
                return m.cancel(id)
            if action == "outbox":
                return m.outbox(int(n or DEFAULT_OUTBOX))
            return "Error: action must be one of start | status | cancel | outbox"
    except Exception as e:  # every path returns a string; the server never dies
        return f"Error: {type(e).__name__}: {e}"
