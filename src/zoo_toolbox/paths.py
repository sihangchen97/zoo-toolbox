"""State root resolution: every project's state lives in that project.

    <workspace>/.roo/toolbox/   (tmux/ + notify/)

Two registration modes:

1. **Pinned** (recommended; one entry in Zoo's global mcp_settings.json with env
   ZOO_TOOLBOX_HOME=${workspaceFolder}/.roo/toolbox, which Zoo expands per
   window): the pin decides every call; the `project` argument is ignored.
2. **Unpinned** (no env, for clients that expand nothing): every call must name its project; the
   mapping lives in ~/.roo/toolbox/projects.json:

       {"projects": {"zoo-toolbox": "/vol/juneleung-solar/dev/zoo-toolbox"}}

There is no default project and no shared fallback root: a call that does not
say where it belongs is an error, never a write into some other project.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


def registry_path() -> Path:
    # Path.home() is env-dynamic (HOME), so tests can point it anywhere.
    return Path.home() / ".roo" / "toolbox" / "projects.json"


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


def known_projects() -> dict[str, str]:
    """name -> workspace, from the registry ({} if missing or unreadable)."""
    try:
        data = json.loads(registry_path().read_text())
        return dict(data.get("projects") or {})
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _root_of(workspace: str) -> Path:
    return Path(workspace).expanduser().absolute() / ".roo" / "toolbox"


def _pin() -> Path | None:
    p = os.environ.get("ZOO_TOOLBOX_HOME")
    return Path(p).expanduser().absolute() if p else None


def home() -> Path:
    """The state root for the current call (see module docstring)."""
    pin = _pin()
    if pin:
        return pin
    name = _CTX.get()
    err = check_project(name)
    if err:
        raise ValueError(err)
    return _root_of(known_projects()[name])


def all_roots() -> list[Path]:
    """Every state root this server serves."""
    pin = _pin()
    return [pin] if pin else list(dict.fromkeys(_root_of(ws) for ws in known_projects().values()))


def ensure_dir(root: Path, name: str) -> Path:
    """<root>/<name>, created on first use. The root ignores itself in git, so
    no project has to list it in its own .gitignore."""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    ignore = root / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
    return d


def workspace_default() -> Path:
    """The workspace a launch runs in when cwd is omitted.

    <ws>/.roo/toolbox by convention, so the workspace is two levels up."""
    h = home()
    if h.name == "toolbox":
        return h.parent.parent if h.parent.name == ".roo" else h.parent
    return h


def project_name_for(root: Path) -> str:
    """Which project a given state root belongs to — used in every push title
    and outbox line so notifications are identifiable.

    <ws>/.roo/toolbox -> the workspace's basename; <dir>/toolbox (tests)
    -> <dir>.

    Takes the root explicitly so a background worker (which has no request
    context) can label a push with the project it actually belongs to — not
    whatever a concurrent/preceding request left in the ContextVar.
    """
    if root.name == "toolbox":
        root = root.parent.parent if root.parent.name == ".roo" else root.parent
    return root.name or str(root)


def check_project(name: str | None) -> str | None:
    """Validate a `project` argument; returns an error string or None.

    With the env ZOO_TOOLBOX_HOME pin the argument is simply ignored (the
    pin wins for every call); in global mode a missing or unknown name is a
    mistake, not a fallback — silently re-targeting state would be worse
    than an error."""
    if _pin():
        return None
    known = known_projects()
    hint = f" (registered: {', '.join(sorted(known))})" if known else ""
    if not name:
        return (f"project= is required{hint} — this server is not pinned to one project. Projects are "
                f"registered in {registry_path()}; or pin the server with env ZOO_TOOLBOX_HOME")
    if name not in known:
        return (f"unknown project {name!r}{hint} — register it in "
                f"{registry_path()} as \"projects\": {{\"{name}\": \"/abs/workspace\"}}")
    if not Path(known[name]).expanduser().is_dir():
        return f"project {name!r}: workspace does not exist: {known[name]} (fix {registry_path()})"
    return None
