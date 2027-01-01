"""Point every test at a throwaway ZOO_TOOLBOX_HOME and reset the notify
manager between tests (the registry is per-home state)."""
from __future__ import annotations

import time
import uuid
from collections.abc import Callable

import pytest


def unique() -> str:
    return f"zt{uuid.uuid4().hex[:8]}"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The per-test ZOO_TOOLBOX_HOME (auto-applied via the autouse wrapper)."""
    h = tmp_path / "toolbox"
    (h / "tmux").mkdir(parents=True)
    (h / "notify").mkdir(parents=True)
    monkeypatch.setenv("ZOO_TOOLBOX_HOME", str(h))
    monkeypatch.delenv("NTFY_URL", raising=False)
    monkeypatch.delenv("ZOO_URI_SCHEME", raising=False)
    from zoo_toolbox import notify

    # the real wall would broadcast to every terminal on this machine
    monkeypatch.setattr(notify, "_wall_push", lambda message: True)
    notify.reset_for_tests()
    yield h
    notify.reset_for_tests()


@pytest.fixture(autouse=True)
def _home_always(home):
    """Every test gets an isolated home even if it doesn't ask for one."""
    yield home


@pytest.fixture
def poll_until() -> Callable:
    """Poll a predicate for up to `timeout` seconds; return its value when true."""

    def _poll(pred, timeout=10.0, interval=0.1):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = pred()
            if v:
                return v
            time.sleep(interval)
        raise AssertionError(f"condition not met within {timeout}s")

    return _poll
