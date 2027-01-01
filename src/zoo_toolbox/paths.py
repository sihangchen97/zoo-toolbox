"""State root resolution — one server instance, per-project state.

Two registration modes:

1. **Per-project** (.roo/mcp.json with env ZOO_TOOLBOX_HOME=<ws>/.roo/toolbox):
   the env pin wins for every call; the `project` argument is ignored.
2. **Global single instance** (global mcp_settings.json, no env): the caller
   names the project per call (`project=` argument); the mapping lives in
   ~/.roo/toolbox/projects.json:

       {
         "default": "my_zoo",                     # used when project= is omitted
         "projects": {
           "my_zoo": "/abs/path/to/my_zoo",
           "zoo-toolbox": "/vol/juneleung-solar/dev/zoo-toolbox"
         }
       }

   -> state at <workspace>/.roo/toolbox/ (tmux/ + notify/, per project).
   No registry entry (and no env) -> the shared fallback ~/.roo/toolbox,
   labeled "no-workspace" in every push.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

def _fallback_root() -> Path:
    # Path.home() is env-dynamic (HOME), so tests can point it anywhere.
    return Path.home() / ".roo" / "toolbox"


def registry_path() -> Path:
    return _fallback_root() / "projects.json"

# The project for THIS tool call (set by each module's run() entry point).
# ContextVar, not a global: concurrent MCP calls stay isolated.
_CTX = ContextVar("zoo_toolbox_project", default=None)


@contextmanager
def call_project(name: str | None):
    """Set the project for the duration of the block (one tool call)."""
    tok = _CTX.set(name)
    try:
        yield
    finally:
        _CTX.reset(tok)


def _registry() -> dict:
    try:
        data = json.loads(registry_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def home() -> Path:
    """The state root for the current call (see module docstring)."""
    p = os.environ.get("ZOO_TOOLBOX_HOME")
    if p:
        return Path(p).expanduser().absolute()
    reg = _registry()
    name = _CTX.get() or reg.get("default")
    projects = reg.get("projects") or {}
    if name and name in projects:
        return Path(projects[name]).expanduser().absolute() / ".roo" / "toolbox"
    return _fallback_root()


def tmux_dir() -> Path:
    return home() / "tmux"


def notify_dir() -> Path:
    return home() / "notify"


def ensure_dirs() -> None:
    tmux_dir().mkdir(parents=True, exist_ok=True)
    notify_dir().mkdir(parents=True, exist_ok=True)


def workspace_default() -> Path:
    """The workspace a launch runs in when cwd is omitted.

    <ws>/.roo/toolbox by convention, so the workspace is two levels up;
    the bare fallback root has no workspace.
    """
    h = home()
    if h.name == "toolbox":
        return h.parent.parent if h.parent.name == ".roo" else h.parent
    return h


def project_name_for(root: Path) -> str:
    """Which project a given state root belongs to — used in every push title
    and outbox line so notifications are identifiable.

    <ws>/.roo/toolbox -> the workspace's basename; <dir>/toolbox (tests)
    -> <dir>; the bare fallback root -> a marker, not a meaningless "~".

    Takes the root explicitly so a background worker (which has no request
    context) can label a push with the project it actually belongs to — not
    whatever a concurrent/preceding request left in the ContextVar.
    """
    if root == _fallback_root():  # before the name rule: it also ends in .roo/toolbox
        return "no-workspace"
    if root.name == "toolbox":
        return (root.parent.name if root.parent.name != ".roo" else root.parent.parent.name) or "no-workspace"
    return root.name or "no-workspace"


def project_name() -> str:
    """The project of the CURRENT call's state root (see project_name_for)."""
    return project_name_for(home())


def known_projects() -> dict[str, str]:
    """name -> workspace (registry as-is; for the `project` hint in errors)."""
    return dict(_registry().get("projects") or {})


def all_roots() -> list[Path]:
    """Every state root this server may serve: the env pin alone, or the
    default + the shared fallback + every registered project."""
    roots = [home()]
    if not os.environ.get("ZOO_TOOLBOX_HOME"):
        roots.append(_fallback_root())
        roots += [Path(ws).expanduser().absolute() / ".roo" / "toolbox" for ws in known_projects().values()]
    return list(dict.fromkeys(roots))


def check_project(name: str | None) -> str | None:
    """Validate a `project` argument; returns an error string or None.

    With the env ZOO_TOOLBOX_HOME pin the argument is simply ignored (the
    pin wins for every call); in global mode an unknown name is a mistake,
    not a fallback — silently re-targeting state would be worse than an
    error."""
    if not name:
        return None
    if os.environ.get("ZOO_TOOLBOX_HOME"):
        return None
    known = known_projects()
    if name not in known:
        hint = f" (registered: {', '.join(sorted(known))})" if known else ""
        return (f"unknown project {name!r}{hint} — register it in "
                f"{registry_path()} as \"projects\": {{\"{name}\": \"/abs/workspace\"}}")
    return None
