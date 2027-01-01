"""State root resolution.

<workspace>/.roo/toolbox/
├── tmux/    <session>.cmd/.sh/.log/.log.prev/.host + sentinel .done/.failed/.killed
│            + tasks_registry.log
└── notify/  watchers.json + outbox.log + pending_prompts.jsonl

The root is pinned by env ZOO_TOOLBOX_HOME (set in the project's .roo/mcp.json,
absolute path) so each project's instance manages its own state. Fallback
~/.roo/toolbox is only for the no-config case (tests point env at a temp dir).
"""
from __future__ import annotations

import os
from pathlib import Path

_HOME = Path.home() / ".roo" / "toolbox"


def home() -> Path:
    p = os.environ.get("ZOO_TOOLBOX_HOME")
    return Path(p).expanduser().absolute() if p else _HOME


def tmux_dir() -> Path:
    return home() / "tmux"


def notify_dir() -> Path:
    return home() / "notify"


def ensure_dirs() -> None:
    tmux_dir().mkdir(parents=True, exist_ok=True)
    notify_dir().mkdir(parents=True, exist_ok=True)


def workspace_default() -> Path:
    """The workspace a launch runs in when cwd is omitted.

    ZOO_TOOLBOX_HOME is <workspace>/.roo/toolbox by convention, so the
    workspace is two levels up; the fallback root has no workspace.
    """
    h = home()
    if h.name == "toolbox" and h.parent.name == ".roo":
        return h.parent.parent
    return h
