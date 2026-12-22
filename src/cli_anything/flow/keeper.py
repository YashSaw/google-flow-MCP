"""flow keeper: the ONE process that holds the Chrome connection, so the user clicks Allow once.

It only runs utils/tab_relay.py and changes rarely. The flow daemon (which does the work, and is what gets
updated or restarted) talks to it over 127.0.0.1 with a secret token. Restarting the daemon, updating the
tool or opening more chats never drops the Chrome connection, so none of them can cause an Allow prompt.
Only one keeper can run (keeper.lock); it ends at `browser disconnect`, or when the computer restarts.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

from cli_anything.flow.utils import flow_backend as BK
from cli_anything.flow.utils import proc

# Several copies of this tool can share one keeper (and one Allow) by pointing FLOW_KEEPER_HOME at the same folder.
HOME = Path(os.environ.get("FLOW_KEEPER_HOME", BK.HOME))
LOCK = HOME / "keeper.lock"
INFO = HOME / "keeper.json"
LOG = HOME / "keeper.log"


# ---------------------------------------------------------------- the process
def main() -> None:
    from cli_anything.flow.utils.tab_relay import TabRelay
    lock = proc.try_lock(LOCK)
    if lock is None:
        return  # another keeper is already running
    relay = TabRelay(BK.existing_ws_url, HOME / "tabs.json")

    def ready():
        tmp = INFO.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"port": relay.port, "token": relay.token, "pid": os.getpid()}, f)
        os.replace(tmp, INFO)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        asyncio.run(relay.serve_forever(ready))
    finally:
        INFO.unlink(missing_ok=True)
        lock.close()


# ---------------------------------------------------------------- used by the daemon
def _info() -> dict | None:
    try:
        return json.loads(INFO.read_text())
    except Exception:
        return None


def running() -> bool:
    return proc.is_locked(LOCK) and _info() is not None


def ensure(wait_s: float = 15) -> dict:
    if not proc.is_locked(LOCK):
        INFO.unlink(missing_ok=True)  # left by a keeper that was killed
        proc.spawn("cli_anything.flow.keeper", LOG)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if running():
            return _info()
        time.sleep(0.1)
    raise BK.FlowError(f"the Chrome connection keeper did not start; see {LOG}")


def call(op: str, timeout: float = 200, **kw) -> dict:
    from websockets.sync.client import connect
    info = ensure()
    try:
        with connect(f"ws://127.0.0.1:{info['port']}/{info['token']}/control", open_timeout=10, max_size=None) as ws:
            ws.send(json.dumps({"op": op, **kw}))
            res = json.loads(ws.recv(timeout=timeout))
    except (OSError, TimeoutError) as e:
        raise BK.FlowError(f"the Chrome connection keeper did not answer ({type(e).__name__}); retry") from None
    if not res.get("ok"):
        raise BK.FlowError(res.get("error"))
    return res["result"]


def stop() -> dict:
    """Give up the Chrome connection (the next use asks for Allow again)."""
    info = _info()
    if not running() or not info:
        return {"status": "not_connected"}
    os.kill(info["pid"], signal.SIGTERM)
    for _ in range(50):
        if not proc.is_locked(LOCK):
            break
        time.sleep(0.1)
    return {"status": "disconnected"}


if __name__ == "__main__":
    main()
