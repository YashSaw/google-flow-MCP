"""Persistent CLI state: current project and a log of generations (~/.flow-cli/session.json)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from cli_anything.flow.utils.flow_backend import HOME

SESSION_PATH = Path(os.environ.get("FLOW_CLI_SESSION", HOME / "session.json"))
MAX_HISTORY = 200


def _locked_save_json(path, data, **dump_kwargs) -> None:
    """Write JSON with an exclusive lock; truncate only inside the lock."""
    try:
        f = open(path, "r+")
    except FileNotFoundError:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        f = open(path, "w")
    with f:
        locked = False
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            locked = True
        except (ImportError, OSError):
            pass
        try:
            f.seek(0)
            f.truncate()
            json.dump(data, f, **dump_kwargs)
            f.flush()
        finally:
            if locked:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def empty_session() -> dict:
    return {"version": 1, "project": None, "history": []}


def load_session(path: Path | str | None = None) -> dict:
    p = Path(path or SESSION_PATH)
    if not p.exists():
        return empty_session()
    try:
        data = json.loads(p.read_text() or "{}")
    except json.JSONDecodeError:
        return empty_session()
    base = empty_session()
    base.update({k: v for k, v in data.items() if k in base})
    if not isinstance(base["history"], list):
        base["history"] = []
    return base


def save_session(data: dict, path: Path | str | None = None, dry_run: bool = False) -> None:
    if dry_run:
        return
    data["history"] = data.get("history", [])[-MAX_HISTORY:]
    _locked_save_json(Path(path or SESSION_PATH), data, indent=2)


def set_project(data: dict, project_id: str | None, title: str | None = None) -> dict:
    data["project"] = {"id": project_id, "title": title} if project_id else None
    return data


def current_project_id(data: dict) -> str | None:
    p = data.get("project") or {}
    return p.get("id")


def record(data: dict, kind: str, **fields) -> dict:
    entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind}
    entry.update(fields)
    data.setdefault("history", []).append(entry)
    return entry


def update(fn, path: Path | str | None = None) -> dict:
    """Read-change-write under one lock, so chats working at the same time don't lose each other's entries."""
    from cli_anything.flow.utils.proc import file_lock
    p = Path(path or SESSION_PATH)
    with file_lock(p.with_suffix(".lock")):
        data = load_session(p)
        fn(data)
        save_session(data, p)
    return data
