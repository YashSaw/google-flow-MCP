"""flow daemon: ONE long-lived connection to Chrome, shared by every CLI command, test and MCP server.

Chrome asks "Allow remote debugging?" for every new connection. Each CLI command used to open its own,
so the user had to click Allow again and again. Now a small background process holds the single
connection and runs operations for its clients over a Unix socket (~/.flow-cli/daemon.sock; on Windows a token-protected 127.0.0.1 port):
one Allow per Chrome session.

Protocol: one JSON request per connection {"op": str, "kwargs": {...}}; the daemon answers with JSON lines:
zero or more {"progress": str}, then {"ok": true, "result": ...} or {"ok": false, "error": str, "type": str}.
Requests run one at a time (Flow has one prompt box).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

from cli_anything.flow.utils import flow_backend as BK

SOCK = Path(os.environ.get("FLOW_DAEMON_SOCK", BK.HOME / "daemon.sock"))
PID = BK.HOME / "daemon.pid"
LOG = BK.HOME / "daemon.log"
# Windows has no reliable Unix sockets: there the daemon listens on 127.0.0.1 (random port) and every
# request must carry a secret token kept in a file only this user can read.
USE_TCP = os.name == "nt" or os.environ.get("FLOW_DAEMON_TCP") == "1"
TCP_INFO = BK.HOME / "daemon.json"


def _tcp_info() -> dict | None:
    try:
        return json.loads(TCP_INFO.read_text())
    except Exception:
        return None


def _connect(timeout: float) -> socket.socket:
    if USE_TCP:
        info = _tcp_info()
        if not info:
            raise OSError("daemon not running")
        s = socket.create_connection(("127.0.0.1", info["port"]), timeout=timeout)
        s.sendall((json.dumps({"token": info["token"]}) + "\n").encode())
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(SOCK))
    return s


def _ops():
    from cli_anything.flow.core import flow_ops as F
    return {
        "status": F.status,
        "list_projects": F.list_projects,
        "open_project": F.open_project,
        "new_project": F.new_project,
        "rename_project": F.rename_project,
        "list_media": F.list_media,
        "download": F.download,
        "generate": F.generate,
        "clear_prompt_box": lambda b: F._clear_prompt_box(b.page()),
        "inspect": F.inspect,
        "ping": lambda b: {"pong": True, "mode": BK.browser_mode()},
    }


def _enforce_flow_only(browser) -> None:
    """HARD RULE: the tool's tab stays on Google Flow (Google sign-in redirects aside)."""
    from urllib.parse import urlparse
    try:
        page = browser.page()
        host = (urlparse(page.url).hostname or "").lower()
    except Exception:
        return
    if host and host not in ("flow.google.com", "accounts.google.com"):
        page.goto(BK.FLOW_URL, wait_until="domcontentloaded")
        raise BK.FlowError(f"the tool's tab left Google Flow ({host}); it was sent back to Flow. "
                           "This tool may only be used for Google Flow.")


# ---------------------------------------------------------------- server
def serve() -> None:
    BK.HOME.mkdir(parents=True, exist_ok=True)
    token = None
    if USE_TCP:
        import secrets
        token = secrets.token_hex(24)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        TCP_INFO.write_text(json.dumps({"port": srv.getsockname()[1], "token": token, "pid": os.getpid()}))
        try:
            os.chmod(TCP_INFO, 0o600)
        except OSError:
            pass
    else:
        if SOCK.exists():
            SOCK.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(SOCK))
        os.chmod(SOCK, 0o600)
    srv.listen(8)
    PID.write_text(str(os.getpid()))
    ops = _ops()
    browser = None
    relay = None
    mode = None

    def shutdown(*_):
        try:
            if browser:
                browser.close()
        finally:
            SOCK.unlink(missing_ok=True)
            TCP_INFO.unlink(missing_ok=True)
            PID.unlink(missing_ok=True)
            sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    while True:
        conn, _ = srv.accept()
        with conn:
            f = conn.makefile("rwb")

            def send(obj):
                f.write((json.dumps(obj, default=str) + "\n").encode())
                f.flush()

            try:
                if token is not None:
                    import hmac
                    hello = json.loads(f.readline() or b"{}")
                    if not hmac.compare_digest(str(hello.get("token", "")), token):
                        f.close()
                        continue  # not our client: drop silently
                req = json.loads(f.readline() or b"{}")
                op, kwargs = req.get("op"), req.get("kwargs") or {}
                if op in (None, "ping_socket"):  # liveness probe
                    continue
                if op == "reload":  # pick up code changes without dropping the Chrome connection
                    import importlib
                    from cli_anything.flow.core import options as _O, flow_ops as _F
                    importlib.reload(_O); importlib.reload(_F)
                    ops = _ops()
                    send({"ok": True, "result": "reloaded"})
                    continue
                if op == "shutdown":
                    send({"ok": True, "result": "bye"})
                    shutdown()
                if op not in ops:
                    send({"ok": False, "error": f"unknown op {op!r}", "type": "FlowError"})
                    continue
                # (Re)connect once; reuse across requests. Reconnect only if Chrome went away or the mode changed.
                cur_mode = BK.browser_mode()
                want_profile = (BK.load_config().get("profile") or os.environ.get("FLOW_CHROME_PROFILE") or "").strip() or None
                if relay is not None and relay.alive() and relay.profile != want_profile:
                    # Profile changed: same Chrome connection (no new Allow), new tab in the chosen profile.
                    if browser:
                        browser.close()
                    browser = None
                    relay.set_profile(want_profile)
                if relay is not None and not relay.alive():  # Chrome restarted: start over
                    relay = None
                    if browser:
                        browser.close()
                    browser = None
                if browser is None or mode != cur_mode or not browser._browser or not browser._browser.is_connected():
                    if browser:
                        browser.close()
                    if cur_mode == "existing":
                        # Only the tool's own tab is visible to Playwright (see utils/tab_relay.py).
                        if relay is None:
                            from cli_anything.flow.utils.tab_relay import TabRelay
                            relay = TabRelay(BK.existing_ws_url(), BK.HOME / "tab.json", profile=want_profile)
                            relay.start_in_thread()
                        try:
                            relay.prepare()
                        except Exception as e:
                            raise BK.FlowError(str(e).replace("RuntimeError: ", "")) from None
                        browser = BK.Browser(auto_start=False, endpoint=relay.url, scoped=True).connect()
                    else:
                        browser = BK.Browser(auto_start=True).connect()
                    mode = cur_mode
                if op == "generate":
                    kwargs["progress"] = lambda m: send({"progress": m})
                if op == "inspect" and kwargs.get("js") and os.environ.get("FLOW_DEBUG") != "1":
                    raise BK.FlowError("running page scripts is disabled (set FLOW_DEBUG=1 for debugging)")
                result = ops[op](browser, **kwargs)
                _enforce_flow_only(browser)
                send({"ok": True, "result": result})
            except SystemExit:
                raise
            except (BK.FlowError, ValueError) as e:
                send({"ok": False, "error": str(e), "type": type(e).__name__})
            except Exception as e:
                # A dead page/connection: drop it so the next request reconnects.
                if "closed" in str(e).lower() or "disconnected" in str(e).lower():
                    try:
                        browser.close()
                    except Exception:
                        pass
                    browser = None
                try:
                    send({"ok": False, "error": f"{type(e).__name__}: {str(e).splitlines()[0]}",
                          "type": "FlowError", "trace": traceback.format_exc(limit=4)})
                except Exception:
                    pass


# ---------------------------------------------------------------- client
def running() -> bool:
    if not USE_TCP and not SOCK.exists():
        return False
    try:
        with _connect(1) as s:
            if USE_TCP:  # make sure a live daemon (not a stale port) answers
                s.sendall(b'{"op": "ping_socket"}\n')
        return True
    except OSError:
        return False


def start(wait_s: float = 10) -> dict:
    if running():
        return {"status": "already_running", "socket": str(SOCK)}
    BK.HOME.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "ab")
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        p = subprocess.Popen([sys.executable, "-m", "cli_anything.flow.daemon"], stdout=log, stderr=log,
                             stdin=subprocess.DEVNULL, creationflags=flags)
    else:
        p = subprocess.Popen([sys.executable, "-m", "cli_anything.flow.daemon"], stdout=log, stderr=log,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if running():
            return {"status": "started", "pid": p.pid, "socket": str(SOCK)}
        time.sleep(0.1)
    raise BK.FlowError(f"flow daemon did not start; see {LOG}")


def stop() -> dict:
    if not running():
        return {"status": "not_running"}
    try:
        call("shutdown")
    except Exception:
        pass
    return {"status": "stopped"}


_ERRORS = {"NotSignedIn": BK.NotSignedIn, "HumanCheck": BK.HumanCheck, "ValueError": ValueError}


def call(op: str, progress=None, timeout: float = 3600, **kwargs):
    """Run an operation in the daemon (starting it if needed). Raises FlowError/ValueError like the direct call."""
    if op != "shutdown" and not running():
        start()
    with _connect(timeout) as s:
        s.settimeout(timeout)
        f = s.makefile("rwb")
        f.write((json.dumps({"op": op, "kwargs": kwargs}) + "\n").encode())
        f.flush()
        while True:
            line = f.readline()
            if not line:
                raise BK.FlowError("flow daemon closed the connection (see ~/.flow-cli/daemon.log)")
            msg = json.loads(line)
            if "progress" in msg:
                if progress:
                    progress(msg["progress"])
                continue
            if msg.get("ok"):
                return msg.get("result")
            raise _ERRORS.get(msg.get("type"), BK.FlowError)(msg.get("error"))


class Remote:
    """ops.list_projects(limit=5) -> daemon call. Same names as flow_ops, keyword arguments only."""

    def __getattr__(self, op):
        return lambda progress=None, **kw: call(op, progress=progress, **kw)


ops = Remote()

if __name__ == "__main__":
    serve()
