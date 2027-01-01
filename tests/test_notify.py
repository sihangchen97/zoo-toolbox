"""notify tests — the new module (no .ts original to port from).

Covered: start validation, at-only (remind), event (until_*), combined,
fire -> ntfy (a local HTTP server stands in) -> outbox + pending prompt,
status / cancel / outbox actions, expires_after, and — the regression the
spec demands — reconcile: a watcher due before a restart fires on startup,
an expired one is marked without firing.
"""
from __future__ import annotations

import json
import time
import threading
import http.server
import socket

from zoo_toolbox import notify


def _watchers(home) -> list[dict]:
    try:
        return json.loads((home / "notify" / "watchers.json").read_text())
    except (OSError, ValueError):
        return []


def _outbox(home) -> str:
    try:
        return (home / "notify" / "outbox.log").read_text()
    except OSError:
        return ""


def test_start_validation(home):
    assert notify.run("start", watch={"message": ""}).startswith("Error")
    assert notify.run("start", watch={"message": "x"}).startswith("Error")  # no trigger
    assert notify.run("start", watch={"message": "x", "until_match": "a"}).startswith("Error")
    assert notify.run("start", watch={"message": "x", "until_file": ["rel.txt"]}).startswith("Error")
    assert notify.run("start").startswith("Error")
    assert notify.run("bogus").startswith("Error")


def test_remind_at_only_fires(home, poll_until):
    out = notify.run("start", watch={"at_seconds": 1, "message": "one second up"})
    assert out.startswith("watcher n1 — at +1s")
    m = notify.manager()
    poll_until(lambda: m.status().split()[1] == "fired", timeout=10)
    assert "one second up" in _outbox(home)
    ws = _watchers(home)
    assert ws[0]["state"] == "fired" and ws[0]["fired_at"]


def test_event_until_file_fires(home, poll_until):
    f = home / "go.txt"
    notify.run("start", watch={"until_file": [str(f)], "message": "file is here",
                               "poll_seconds": 1})
    threading.Timer(0.8, lambda: f.write_text("1")).start()
    m = notify.manager()
    poll_until(lambda: "hit" in _outbox(home), timeout=10)
    assert str(f) in _outbox(home)


def test_on_fire_prompt_pending(home, poll_until):
    notify.run("start", watch={"at_seconds": 1, "message": "m",
                               "on_fire_prompt": "check the job"})
    poll_until(lambda: (home / "notify" / "pending_prompts.jsonl").exists(), timeout=10)
    entry = json.loads((home / "notify" / "pending_prompts.jsonl").read_text().splitlines()[-1])
    assert entry == {"ts": entry["ts"], "prompt": "check the job", "consumed": False}


def test_ntfy_push_home(monkeypatch, home, poll_until):
    # a local HTTP server stands in for ntfy
    captured = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            captured.append((self.path, self.headers.get("Title"), self.rfile.read(n).decode()))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    monkeypatch.setenv("NTFY_URL", f"http://127.0.0.1:{port}/defaulttopic")
    notify.reset_for_tests()
    f = home / "ntfy_flag"
    notify.run("start", watch={"until_file": [str(f)], "message": "push me", "poll_seconds": 1})
    threading.Timer(0.8, lambda: f.write_text("1")).start()
    poll_until(lambda: len(captured) >= 1, timeout=10)
    srv.shutdown()
    path, title, body = captured[0]
    assert path == "/defaulttopic"
    assert "n1" in title and "toolbox" in title  # 'zoo-toolbox <project> n1: ...'
    assert body.startswith("push me\n[id=n1 project=")  # uniform meta line
    assert "hit=" in body and " at=" in body


def test_topic_override(monkeypatch, home, poll_until):
    captured = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            captured.append((self.path, self.rfile.read(n).decode()))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    monkeypatch.setenv("NTFY_URL", f"http://127.0.0.1:{port}/global")
    notify.reset_for_tests()
    f = home / "topic_flag"
    notify.run("start", watch={"until_file": [str(f)], "message": "x",
                               "topic": f"http://127.0.0.1:{port}/perwatch", "poll_seconds": 1})
    threading.Timer(0.8, lambda: f.write_text("1")).start()
    poll_until(lambda: len(captured) >= 1, timeout=10)
    srv.shutdown()
    assert captured[0][0] == "/perwatch"


def test_no_ntfy_configured_still_outbox(home, poll_until):
    # no NTFY_URL (conftest cleared it): ntfy skipped, outbox still written
    f = home / "nope"
    notify.run("start", watch={"until_file": [str(f)], "message": "silent push", "poll_seconds": 1})
    threading.Timer(0.8, lambda: f.write_text("1")).start()
    poll_until(lambda: "silent push" in _outbox(home), timeout=10)


def test_cancel(home):
    notify.run("start", watch={"at_seconds": 600, "message": "later"})
    assert notify.run("cancel", id="n1") == "n1: cancelled"
    assert _watchers(home)[0]["state"] == "cancelled"
    # cancel twice / unknown
    assert notify.run("cancel", id="n1").endswith("nothing to cancel")
    assert notify.run("cancel", id="n99").startswith("Error: unknown watcher")


def test_status_and_outbox(home, poll_until):
    notify.run("start", watch={"at_seconds": 600, "message": "a"})
    st = notify.run("status")
    assert st.startswith("n1  pending")
    # empty outbox
    assert notify.run("outbox") == "(outbox empty)"


def test_expires_after(home, poll_until):
    notify.run("start", watch={"until_file": [str(home / "never")], "message": "gone",
                               "expires_after": 2, "poll_seconds": 1})
    m = notify.manager()
    poll_until(lambda: m.status().split()[1] == "expired", timeout=15)
    assert "gone" not in _outbox(home)


def test_reconcile_fires_due_on_startup(home, poll_until):
    """The spec's core restart guarantee: fire_at in the past -> fires on load."""
    rec = {"message": "leftover job done", "topic": None, "on_fire_prompt": "resume",
           "at_seconds": 60, "poll_seconds": 5, "expires_after": 0,
           "until_file": [], "until_match": None, "until_port": None, "until_command": None,
           "id": "n7", "state": "pending", "created": time.time() - 120,
           "fired_at": None, "fire_at": time.time() - 30}
    (home / "notify").mkdir(parents=True, exist_ok=True)
    (home / "notify" / "watchers.json").write_text(json.dumps([rec]))
    m = notify.manager()
    # poll the OUTBOX (not the status): a fire is complete when the
    # always-succeeds record has been written, status flips a hair before
    poll_until(lambda: "leftover job done" in _outbox(home), timeout=10)
    assert "fired" in m.status()
    entry = json.loads((home / "notify" / "pending_prompts.jsonl").read_text().splitlines()[-1])
    assert entry["prompt"] == "resume"


def test_reconcile_expired_not_fired(home, poll_until):
    rec = {"message": "too late", "topic": None, "on_fire_prompt": None,
           "at_seconds": 60, "poll_seconds": 5, "expires_after": 30,
           "until_file": [], "until_match": None, "until_port": None, "until_command": None,
           "id": "n8", "state": "pending", "created": time.time() - 100,
           "fired_at": None, "fire_at": time.time() - 40}
    (home / "notify").mkdir(parents=True, exist_ok=True)
    (home / "notify" / "watchers.json").write_text(json.dumps([rec]))
    m = notify.manager()
    poll_until(lambda: "expired" in m.status(), timeout=10)
    assert "too late" not in _outbox(home)


def test_seq_continues_after_reconcile(home, poll_until):
    rec = {"message": "old", "topic": None, "on_fire_prompt": None,
           "at_seconds": 600, "poll_seconds": 5, "expires_after": 0,
           "until_file": [], "until_match": None, "until_port": None, "until_command": None,
           "id": "n12", "state": "pending", "created": time.time(),
           "fired_at": None, "fire_at": time.time() + 600}
    (home / "notify").mkdir(parents=True, exist_ok=True)
    (home / "notify" / "watchers.json").write_text(json.dumps([rec]))
    m = notify.manager()
    poll_until(lambda: len(m._watchers) == 1, timeout=5)
    out = m.start({"at_seconds": 600, "message": "new"})
    assert out.startswith("watcher n13")  # not n1: the registry's seq is respected
    m.cancel("n12")


def test_uri_scheme_hook(monkeypatch, home, poll_until):
    """env ZOO_URI_SCHEME set: pending prompt is injected (xdg-open) instead of
    the pending file. xdg-open likely doesn't exist -> hook fails -> pending
    file is the documented fallback."""
    monkeypatch.setenv("ZOO_URI_SCHEME", "zoo")
    f = home / "hook_flag"
    notify.run("start", watch={"until_file": [str(f)], "message": "m",
                               "on_fire_prompt": "via uri", "poll_seconds": 1})
    threading.Timer(0.8, lambda: f.write_text("1")).start()
    poll_until(lambda: (home / "notify" / "outbox.log").exists(), timeout=10)
