"""Small process helpers: file locks that work on macOS, Linux and Windows, and detached start of our helpers."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path


def try_lock(path: Path):
    """Take an exclusive lock and keep it while the returned file stays open. None if someone else holds it.
    The system releases it when the process ends, however it ends, so it can never be left behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def is_locked(path: Path) -> bool:
    f = try_lock(path)
    if f is None:
        return True
    f.close()
    return False


@contextmanager
def file_lock(path: Path, timeout: float = 20):
    deadline = time.time() + timeout
    while (f := try_lock(path)) is None:
        if time.time() > deadline:
            raise TimeoutError(f"{path} stayed locked")
        time.sleep(0.02)
    try:
        yield
    finally:
        f.close()


def python_exe() -> str:
    """A Python that has our dependencies. A script run with another Python must not start a broken helper."""
    if all(importlib.util.find_spec(m) for m in ("websockets", "playwright")):
        return sys.executable
    sub = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    for d in Path(__file__).resolve().parents:
        for venv in (".venv", "venv"):
            if (d / venv / sub).exists():
                return str(d / venv / sub)
    raise RuntimeError("the Flow tool's own Python environment was not found; run its installer again")


def spawn(module: str, log: Path) -> int:
    """Start `python -m module` detached from this process."""
    log.parent.mkdir(parents=True, exist_ok=True)
    kw = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
           | subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True})
    root = str(Path(__file__).resolve().parents[3])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(x for x in (root, os.environ.get("PYTHONPATH")) if x)}
    with open(log, "ab") as out:
        return subprocess.Popen([python_exe(), "-m", module], stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                cwd=str(Path.home()), env=env, **kw).pid
