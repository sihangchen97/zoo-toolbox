"""Global single-instance mode: no ZOO_TOOLBOX_HOME, project chosen per call
via ~/.roo/toolbox/projects.json. The env pin always wins over project=.
"""
from __future__ import annotations

import json
from pathlib import Path

from zoo_toolbox import notify, paths, tmux_task


def test_env_pin_wins(monkeypatch, home):
    # env set (per-project registration): project= is simply ignored
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(home))
    r = notify.run("start", watch={"at_seconds": 60, "message": "m"},
                   project="totally_unknown")
    assert r.startswith("watcher n1 — at +60s")


def test_unknown_project_is_an_error(monkeypatch):
    import tempfile
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    # point HOME at an empty dir: the registry (and fallback root) live under it
    fake_home = Path(tempfile.mkdtemp())
    monkeypatch.setenv("HOME", str(fake_home))
    r = notify.run("start", watch={"at_seconds": 60, "message": "m"}, project="ghost")
    assert r.startswith("Error: unknown project 'ghost'")
    assert str(paths.registry_path()) in r


def test_registry_routes_state(monkeypatch):
    import tempfile
    fake_home = Path(tempfile.mkdtemp())
    ws1 = fake_home / "ws1"
    ws2 = fake_home / "ws2"
    for ws in (ws1, ws2):
        (ws / ".roo").mkdir(parents=True)
    reg = fake_home / ".roo" / "toolbox" / "projects.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"default": "ws1",
                               "projects": {"ws1": str(ws1), "ws2": str(ws2)}}))
    monkeypatch.delenv("ZOO_TOOLBOX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    notify.reset_for_tests()

    # default project (omitted) -> ws1; explicit project= -> ws2
    assert notify.run("start", watch={"at_seconds": 600, "message": "a"}).startswith("watcher n1 — at +600s")
    assert notify.run("start", watch={"at_seconds": 600, "message": "b"}, project="ws2").startswith("watcher n1 — at +600s")
    assert (ws1 / ".roo" / "toolbox" / "notify" / "watchers.json").exists()
    assert (ws2 / ".roo" / "toolbox" / "notify" / "watchers.json").exists()
    # status sees only its own project's watcher
    assert notify.run("status") == "n1  pending  at +600s  message=a"
    assert notify.run("status", project="ws2") == "n1  pending  at +600s  message=b"
    notify.reset_for_tests()
