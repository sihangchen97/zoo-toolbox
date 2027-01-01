"""notify: background event/time watchers -> phone push (absorbs remind + schedule_prompt).

Why background: this machine is headless (no DISPLAY; wall only reaches logged-in
terminals) and MCP is one-way, so "the condition held / the time came up" must go
to a REAL push channel, and the watcher must not occupy a conversation turn.

One watcher = an at_seconds time trigger and/or the shared condition set
(until_file/until_match/until_port/until_command, OR semantics — same engine as
wait_for). On fire: three-tier degraded push

  1. ntfy — target = watch.topic ?? env NTFY_URL (topic name or full URL); skipped if neither
  2. wall — local terminals; skipped when it fails
  3. outbox.log — append `time | id | condition | message`; ALWAYS succeeds

on_fire_prompt additionally appends {ts, prompt, consumed:false} to
notify/pending_prompts.jsonl; a my_zoo rule (rules/pending-prompts.md) makes the
agent consume them at the start of a conversation. If env ZOO_URI_SCHEME is set
(a future `zoo://prompt?text=...`), xdg-open is tried first and the pending file
is skipped on success.

The registry (notify/watchers.json) is the source of truth: `at_seconds` is
stored as an ABSOLUTE fire time, so a server restart reconciles instead of
resetting — an already-due watcher fires on startup, an expired one is marked.

shortcut: one worker thread per watcher (a small pool), but a slow until_command
(subprocess, capped at 60s) can delay its own watcher's next poll only — other
watchers are unaffected.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import paths
from .conditions import ConditionError, ConditionSet

# shortcut: one worker thread per watcher; a slow until_command (capped at 60s
# inside conditions.command_ok) only delays ITS OWN watcher's next poll.
DEFAULT_POLL = 5
DEFAULT_OUTBOX = 10


def _now() -> float:
    return time.time()


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())


def _dir() -> Path:
    d = paths.notify_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _watchers_file() -> Path:
    return _dir() / "watchers.json"


def _outbox_file() -> Path:
    return _dir() / "outbox.log"


def _pending_file() -> Path:
    return _dir() / "pending_prompts.jsonl"


# ── registry (atomic) ────────────────────────────────────────────────────────

def _load_watchers() -> list[dict]:
    try:
        raw = _watchers_file().read_text()
        if not raw.strip():
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_watchers(items: list[dict]) -> None:
    p = _watchers_file()
    tmp = p.with_suffix(".json.tmp")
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


def _outbox_push(wid: str, summary: str, message: str) -> None:
    # Tier 3: append-only, always succeeds.
    with open(_outbox_file(), "a") as fh:
        fh.write(f"{_now_str()} | {wid} | {summary} | {message}\n")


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


def _fire_pending_prompt(prompt: str) -> None:
    if _uri_scheme_push(prompt):
        return  # injected directly; no pending file needed (the rule may go away)
    with open(_pending_file(), "a") as fh:
        fh.write(json.dumps({"ts": _now(), "prompt": prompt, "consumed": False}, ensure_ascii=False) + "\n")


def _push(w: dict, hit_detail: str | None) -> None:
    title = f"zoo-toolbox {w['id']}: {_summary(w)}"
    body = w.get("message") or ""
    if hit_detail:
        body = f"{body}\n[hit: {hit_detail}]" if body else f"[hit: {hit_detail}]"
    # outbox FIRST: it is the "always succeeds" record — delivery tiers below
    # must never be able to delay it (wall can stall on a box with many stale
    # terminals; a stuck delivery must not eat the audit trail).
    _outbox_push(w["id"], _summary(w), body)
    url = _ntfy_target(w)
    if url and not _ntfy_push(url, title, body):
        pass  # degrade silently: outbox already has the record
    _wall_push(f"{title} :: {body}")
    if w.get("on_fire_prompt"):
        _fire_pending_prompt(w["on_fire_prompt"])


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
    def __init__(self) -> None:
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
            for rec in _load_watchers():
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
        with self._lock:
            items = sorted(self._watchers.values(), key=lambda w: _seq_of(w.rec["id"]))
        _save_watchers([w.rec for w in items])

    # ── worker ────────────────────────────────────────────────────────
    def _spawn(self, rec: dict) -> "_Watcher":
        """start must return in seconds — the worker (and its pool slot)
        only block themselves, never the caller."""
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
        _push(w.rec, hit_detail)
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
            bits.append("(on fire: phone push + pending prompt for the next conversation)")
        return " ".join(bits)

    def status(self) -> str:
        items = list(self._watchers.values())
        # the registry may hold watchers of a dead process — merge those in
        seen = {w.rec["id"] for w in items}
        for rec in _load_watchers():
            if rec.get("id") not in seen:
                items.append(_Watcher(rec, None))
        if not items:
            return "no watchers"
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
            for rec in _load_watchers():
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
            lines = _outbox_file().read_text().splitlines()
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


# ── module singleton ─────────────────────────────────────────────────────────

_mgr: WatcherManager | None = None
_mgr_lock = threading.Lock()


def manager() -> WatcherManager:
    """The process-wide manager; first use reconciles the registry (restart)."""
    global _mgr
    with _mgr_lock:
        if _mgr is None:
            m = WatcherManager()
            m.reconcile()
            _mgr = m
        return _mgr


def reset_for_tests() -> None:
    global _mgr
    with _mgr_lock:
        if _mgr is not None:
            _mgr.close()
            _mgr = None


def run(action: str, watch: dict | None = None, id: str | None = None, n: int | None = None) -> str:
    try:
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
