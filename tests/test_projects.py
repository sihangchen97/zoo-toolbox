"""Global single-instance mode: no ZOO_TOOLBOX_HOME, project chosen per call
via ~/.roo/toolbox/projects.json. The env pin always wins over project=, and
without a pin a call that names no project is an error (no default, no fallback).
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from zoo_toolbox import notify, paths, tmux_task


def test_env_pin_wins(monkeypatch, home):
    # env set (per-project registration): project= is simply ignored
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(home))
    r = notify.run("start", watch={"at_seconds": 60, "message": "m"},
                   project="totally_unknown")
    assert r.startswith("watcher n1 — at +60s")


def test_unknown_project_is_an_error(monkeypatch, tmp_path):
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    # point HOME at an empty dir: the registry (and fallback root) live under it
    fake_home = tmp_path
    monkeypatch.setenv("HOME", str(fake_home))
    r = notify.run("start", watch={"at_seconds": 60, "message": "m"}, project="ghost")
    assert r.startswith("Error: unknown project 'ghost'")
    assert str(paths.registry_path()) in r


def test_registry_routes_state(monkeypatch, tmp_path):
    fake_home = tmp_path
    ws1 = fake_home / "ws1"
    ws2 = fake_home / "ws2"
    for ws in (ws1, ws2):
        (ws / ".roo").mkdir(parents=True)
    reg = fake_home / ".roo" / "toolbox" / "projects.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"default": "ws1",  # an old file: "default" is ignored
                               "projects": {"ws1": str(ws1), "ws2": str(ws2)}}))
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    notify.reset_for_tests()

    for r in (notify.run("start", watch={"at_seconds": 600, "message": "lost?"}), notify.run("status"),
              tmux_task.run("list"), tmux_task.run("launch", session="x", command="true")):
        assert r.startswith("Error: project= is required (registered: ws1, ws2)")
    assert [p.name for p in reg.parent.iterdir()] == ["projects.json"]  # nothing written outside a project
    assert tmux_task.run("peek", session="no_such_session_zt").startswith("Error: session no_such")  # needs none
    assert notify.run("start", watch={"at_seconds": 600, "message": "a"}, project="ws1").startswith("watcher n1 — at +600s")
    assert notify.run("start", watch={"at_seconds": 600, "message": "b"}, project="ws2").startswith("watcher n1 — at +600s")
    assert (ws1 / ".roo" / "toolbox" / "notify" / "watchers.json").exists()
    assert (ws2 / ".roo" / "toolbox" / "notify" / "watchers.json").exists()
    # status sees only its own project's watcher
    for p, msg in (("ws1", "a"), ("ws2", "b")):
        st = notify.run("status", project=p)
        assert st.startswith("n1  pending since=") and st.endswith(f"  at +600s  message={msg}") and " due=" in st
    notify.reset_for_tests()


def test_fire_labeled_with_its_own_project(monkeypatch, tmp_path):
    """Regression: a fire happens in the WORKER thread, after the start() call's
    context has ended — the push must still carry the project that started it,
    not the registry default (which a cross-project fire would otherwise show)."""
    fake_home = tmp_path
    ws1 = fake_home / "alpha"
    ws2 = fake_home / "beta"
    for ws in (ws1, ws2):
        (ws / ".roo").mkdir(parents=True)
    reg = fake_home / ".roo" / "toolbox" / "projects.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"projects": {"alpha": str(ws1), "beta": str(ws2)}}))
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    notify.reset_for_tests()

    f = ws2 / "go.txt"
    # watcher n1 in alpha, watcher n1 in beta
    assert notify.run("start", watch={"at_seconds": 1, "message": "alpha fires"}, project="alpha") == "watcher n1 — at +1s"
    assert notify.run("start", watch={"until_file": [str(f)], "message": "beta fires",
                                      "poll_seconds": 1}, project="beta").startswith("watcher n1")
    # beta fires first (file), alpha second (time) — from worker threads
    threading.Timer(0.5, lambda: f.write_text("1")).start()
    import time as _t
    deadline = _t.time() + 15
    def read(p):
        try:
            return p.read_text()
        except OSError:
            return ""
    def both():
        a = read(ws1 / ".roo" / "toolbox" / "notify" / "outbox.log")
        b = read(ws2 / ".roo" / "toolbox" / "notify" / "outbox.log")
        return "alpha fires" in a and "beta fires" in b
    while _t.time() < deadline and not both():
        _t.sleep(0.2)
    assert both()
    a = read(ws1 / ".roo" / "toolbox" / "notify" / "outbox.log")
    b = read(ws2 / ".roo" / "toolbox" / "notify" / "outbox.log")
    # the worker must label with ITS OWN root:
    assert "| alpha | n1 |" in a
    assert "project=alpha" in a
    assert "| beta | n1 |" in b
    assert "project=beta" in b
    notify.reset_for_tests()


def test_concurrent_starts_get_distinct_ids(home):
    """Regression: MCP calls are concurrent — two start()s racing must not mint
    the same watcher id (the registry is keyed by id, a collision clobbers)."""
    results = []
    barrier = threading.Barrier(4)

    def starter(i):
        barrier.wait()
        results.append(notify.run("start", watch={"at_seconds": 3600, "message": f"m{i}"}))

    ts = [threading.Thread(target=starter, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    import re
    ids = [re.match(r"watcher (n\d+)", r).group(1) for r in results]
    assert len(ids) == len(set(ids)), f"ids collided: {ids}"
    assert len(ids) == 4
    # all four are pending in the registry
    import json
    ws = json.loads((home / "notify" / "watchers.json").read_text())
    assert {w["id"] for w in ws} == set(ids)
    for w in ws:
        notify.run("cancel", id=w["id"])


def test_restart_revives_every_project(monkeypatch, tmp_path, poll_until):
    """Regression: server start used to revive only one project."""
    reg = tmp_path / ".roo" / "toolbox" / "projects.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"projects": {
        n: str(tmp_path / n) for n in ("a", "b", "gone")}}))
    (tmp_path / "b").mkdir()
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    notify.reset_for_tests()
    notify.run("start", watch={"at_seconds": 1, "message": "b is due"}, project="b")
    notify.reset_for_tests()
    notify.reconcile_all()
    log = tmp_path / "b" / ".roo" / "toolbox" / "notify" / "outbox.log"
    poll_until(lambda: log.exists() and "b is due" in log.read_text())
    assert not (tmp_path / "gone").exists()  # never recreate a workspace that is gone
    assert "does not exist" in notify.run("status", project="gone")


def test_shipped_config_and_rule():
    """The two files other projects copy."""
    root = Path(__file__).parent.parent
    cfg = json.loads((root / ".roo" / "mcp.json").read_text())["mcpServers"]["zoo-toolbox"]
    assert cfg["env"]["ZOO_TOOLBOX_HOME"] == "${workspaceFolder}/.roo/toolbox"
    assert cfg["timeout"] > 600
    assert (root / ".roo" / "rules" / "toolbox-resume.md").exists()
