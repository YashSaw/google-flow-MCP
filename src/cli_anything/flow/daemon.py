"""flow daemon: does the work for every chat, CLI command and MCP server, up to 10 of them at the same time.

    chats --(Unix socket)--> daemon --(10 slots, one Flow tab each)--> keeper --(one Allow)--> Chrome

- The Chrome connection lives in a separate process (keeper.py). Restarting this daemon never needs an Allow.
- Each slot is a thread with its own Flow tab and Playwright connection. Different projects run in parallel.
- Work on the SAME project runs one at a time, in order (one prompt box, and new results are recognised by
  being new in that project), so chats can never mix up each other's files.
- Only one daemon can run (daemon.lock). A client that can't get through waits; it never starts a second one.

Protocol: one JSON request per connection {"op": str, "kwargs": {...}, "client": str}; the daemon answers with
JSON lines: zero or more {"progress": str}, then {"ok": true, "result": ...} or {"ok": false, "error", "type"}.
"""
from __future__ import annotations

import collections
import json
import os
import queue
import signal
import socket
import struct
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

from cli_anything.flow.utils import flow_backend as BK
from cli_anything.flow.utils import proc

SOCK = Path(os.environ.get("FLOW_DAEMON_SOCK", BK.HOME / "daemon.sock"))
LOCK = SOCK.with_suffix(".lock")
PID = BK.HOME / "daemon.pid"
LOG = BK.HOME / "daemon.log"
# Windows has no reliable Unix sockets: there the daemon listens on 127.0.0.1 (random port) and every
# request must carry a secret token kept in a file only this user can read.
USE_TCP = os.name == "nt" or os.environ.get("FLOW_DAEMON_TCP") == "1"
TCP_INFO = BK.HOME / "daemon.json"

MAX_SLOTS = int(os.environ.get("FLOW_MAX_TABS", "10"))
SLOT_PREFIX = os.environ.get("FLOW_SLOT_PREFIX", "")  # set it when several copies share one keeper
IDLE_CLOSE_S = 600  # an unused slot closes its tab after this long
CLIENT = uuid.uuid4().hex  # this process, as the daemon knows it

# Ops that work inside a project; without a project id they mean "the one this chat used last".
PROJECT_OPS = {"list_media", "download", "generate", "clear_prompt_box", "rename_project"}
# Ops safe to repeat if the tab died underneath them (never generation: it costs credits).
RETRY_OPS = {"status", "list_projects", "open_project", "list_media", "inspect", "ping"}


def _connect(timeout: float) -> socket.socket:
    if USE_TCP:
        try:
            info = json.loads(TCP_INFO.read_text())
        except Exception:
            raise ConnectionRefusedError("daemon not running") from None
        s = socket.create_connection(("127.0.0.1", info["port"]), timeout=timeout)
        s.sendall((json.dumps({"token": info["token"]}) + "\n").encode())
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(SOCK))
    except BaseException:
        s.close()
        raise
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
        "clear_prompt_box": F.clear_prompt_box,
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


# ---------------------------------------------------------------- jobs and slots
class Job:
    def __init__(self, op: str, kwargs: dict, project: str | None, send, gone):
        self.op, self.kwargs, self.project = op, kwargs, project
        self.send, self.gone = send, gone  # answer the client / has the client hung up?
        self.done = threading.Event()
        self.t = time.time()


class Slot(threading.Thread):
    """One worker with its own Flow tab. Playwright's sync API must stay on the thread that created it."""

    def __init__(self, sched: "Scheduler", n: int):
        super().__init__(name=f"flow-slot-{n}", daemon=True)
        self.sched, self.n = sched, n
        self.inbox: queue.Queue = queue.Queue()
        self.browser: BK.Browser | None = None
        self.key = None            # (mode, profile) the browser was opened for
        self.last_project: str | None = None
        self.busy: Job | None = None

    def run(self):
        while True:
            try:
                job = self.inbox.get(timeout=IDLE_CLOSE_S)
            except queue.Empty:
                if self.sched.retire(self):
                    self.disconnect(close_tab=True)
                    return
                continue
            if job is None:
                self.disconnect(close_tab=False)
                return
            try:
                self.work(job)
            finally:
                job.done.set()
                self.sched.finished(self, job)

    def disconnect(self, close_tab: bool):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        self.browser = None
        if close_tab and self.key and self.key[0] == "existing":
            try:
                from cli_anything.flow import keeper
                if keeper.running():
                    keeper.call("close_slot", slot=f"{SLOT_PREFIX}{self.n}", timeout=20)
            except Exception:
                pass

    def connect(self):
        mode = BK.browser_mode()
        profile = (BK.load_config().get("profile") or os.environ.get("FLOW_CHROME_PROFILE") or "").strip() or None
        b = self.browser
        if b and self.key == (mode, profile) and b._browser and b._browser.is_connected():
            return b
        self.disconnect(close_tab=False)
        if mode == "existing":
            from cli_anything.flow import keeper
            url = keeper.call("prepare", slot=f"{SLOT_PREFIX}{self.n}", profile=profile)["url"]
            b = BK.Browser(auto_start=False, endpoint=url, scoped=True)
        else:
            b = BK.Browser(auto_start=True, mark="flow-cli" if self.n == 0 else f"flow-cli-{self.n}")
        self.browser = b
        b.connect()
        self.key = (mode, profile)
        return b

    def work(self, job: Job):
        for attempt in (1, 2):
            try:
                b = self.connect()
                kwargs = dict(job.kwargs)
                if job.op == "generate":
                    kwargs["progress"] = lambda m: job.send({"progress": m})
                if job.op == "inspect" and kwargs.get("js") and os.environ.get("FLOW_DEBUG") != "1":
                    raise BK.FlowError("running page scripts is disabled (set FLOW_DEBUG=1 for debugging)")
                if job.project and job.op in PROJECT_OPS:
                    kwargs["project_id"] = job.project
                result = self.sched.ops[job.op](b, **kwargs)
                _enforce_flow_only(b)
                job.send({"ok": True, "result": result})
                return
            except (BK.FlowError, ValueError) as e:
                job.send({"ok": False, "error": str(e), "type": type(e).__name__})
                return
            except Exception as e:
                text = (str(e) or type(e).__name__).splitlines()[0]
                dead = any(w in str(e).lower() for w in ("closed", "disconnected", "crashed"))
                if dead:
                    self.disconnect(close_tab=False)
                    if attempt == 1 and job.op in RETRY_OPS:
                        continue
                print(time.strftime("%F %T"), f"slot {self.n} {job.op} {job.project}: {traceback.format_exc()}",
                      file=sys.stderr, flush=True)
                job.send({"ok": False, "error": f"{type(e).__name__}: {text}", "type": "FlowError",
                          "trace": traceback.format_exc(limit=4)})
                return


class Scheduler:
    """Gives each job a slot: never two jobs on one project at once, otherwise first come, first served."""

    def __init__(self, max_slots: int = MAX_SLOTS, slot_cls=Slot, ops: dict | None = None):
        self.max_slots, self.slot_cls = max_slots, slot_cls
        self.ops = ops if ops is not None else _ops()
        self.lock = threading.RLock()
        self.slots: dict[int, Slot] = {}
        self.waiting: collections.deque[Job] = collections.deque()
        self.active: set[str] = set()     # projects being worked on
        self.stopping = False

    def submit(self, job: Job):
        with self.lock:
            self.waiting.append(job)
            self._dispatch()
            if job in self.waiting:
                why = (f"another job is using project {job.project}" if job.project in self.active
                       else f"all {self.max_slots} Flow tabs are busy")
            else:
                why = None
        if why:
            job.send({"progress": f"waiting in line: {why}"})

    def _pick(self, job: Job) -> Slot | None:
        free = [s for s in self.slots.values() if s.busy is None]
        for s in free:  # a tab that already shows this project is fastest
            if job.project and s.last_project == job.project:
                return s
        if job.project and len(self.slots) < self.max_slots:
            fresh = next((s for s in free if s.last_project is None), None)
            if fresh:
                return fresh
        if free:
            return free[0]
        if len(self.slots) < self.max_slots:
            n = next(i for i in range(self.max_slots) if i not in self.slots)
            s = self.slots[n] = self.slot_cls(self, n)
            s.start()
            return s
        return None

    def _dispatch(self):
        blocked = set()  # projects with an earlier job still waiting: keep their order
        for job in list(self.waiting):
            if job.gone():  # the chat was stopped while waiting: don't spend credits for nobody
                self.waiting.remove(job)
                job.done.set()
                continue
            if job.project and (job.project in self.active or job.project in blocked):
                blocked.add(job.project)
                continue
            slot = self._pick(job)
            if slot is None:
                return
            self.waiting.remove(job)
            if job.project:
                self.active.add(job.project)
            slot.busy = job
            slot.last_project = job.project
            slot.inbox.put(job)

    def finished(self, slot: Slot, job: Job):
        with self.lock:
            slot.busy = None
            self.active.discard(job.project)
            self._dispatch()

    def retire(self, slot: Slot) -> bool:
        with self.lock:
            if slot.busy is not None or not slot.inbox.empty():
                return False
            self.slots.pop(slot.n, None)
            return True

    def info(self) -> dict:
        with self.lock:
            return {"max_tabs": self.max_slots, "open_tabs": len(self.slots), "waiting": len(self.waiting),
                    "running": [{"tab": s.n, "op": s.busy.op, "project": s.busy.project,
                                 "seconds": round(time.time() - s.busy.t)}
                                for s in self.slots.values() if s.busy]}


# ---------------------------------------------------------------- server
def _peer(conn) -> str | None:
    """Which process is calling (clients from before 1.1 don't say)."""
    try:
        if sys.platform == "darwin":
            return f"pid{struct.unpack('i', conn.getsockopt(0, 2, 4))[0]}"          # LOCAL_PEERPID
        if sys.platform.startswith("linux"):
            return f"pid{struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, 17, 12))[0]}"  # SO_PEERCRED
    except OSError:
        pass
    return None


class Server:
    def __init__(self, sched: Scheduler | None = None):
        self.sched = sched or Scheduler()
        self.token = None
        self.srv = None
        self.inode = None
        self.projects: collections.OrderedDict[str, str] = collections.OrderedDict()  # client -> its last project

    def bind(self):
        if USE_TCP:
            import secrets
            self.token = secrets.token_hex(24)
            self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.srv.bind(("127.0.0.1", 0))
            fd = os.open(TCP_INFO, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"port": self.srv.getsockname()[1], "token": self.token, "pid": os.getpid()}, f)
        else:
            SOCK.unlink(missing_ok=True)
            self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.srv.bind(str(SOCK))
            os.chmod(SOCK, 0o600)
            self.inode = SOCK.stat().st_ino
        self.srv.listen(128)
        self.srv.settimeout(2)

    def _socket_lost(self) -> bool:
        try:
            return not USE_TCP and SOCK.stat().st_ino != self.inode
        except OSError:
            return True

    def serve(self):
        self.bind()
        PID.write_text(str(os.getpid()))
        while not self.sched.stopping:
            try:
                conn, _ = self.srv.accept()
            except (TimeoutError, socket.timeout):
                if self._socket_lost():  # an old leftover helper removed our socket file: put it back
                    self.srv.close()
                    self.bind()
                continue
            conn.settimeout(None)
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def cleanup(self):
        if not self._socket_lost():
            SOCK.unlink(missing_ok=True)
        TCP_INFO.unlink(missing_ok=True)
        PID.unlink(missing_ok=True)

    def handle(self, conn):
        f = conn.makefile("rwb")
        wlock = threading.Lock()

        def send(obj):
            try:
                with wlock:
                    f.write((json.dumps(obj, default=str) + "\n").encode())
                    f.flush()
            except (OSError, ValueError):
                pass  # the client hung up

        def gone():
            try:
                conn.setblocking(False)
                try:
                    return conn.recv(1, socket.MSG_PEEK) == b""
                finally:
                    conn.setblocking(True)
            except BlockingIOError:
                return False
            except OSError:
                return True

        try:
            if self.token is not None:
                import hmac
                hello = json.loads(f.readline() or b"{}")
                if not hmac.compare_digest(str(hello.get("token", "")), self.token):
                    return
            req = json.loads(f.readline() or b"{}")
            op, kwargs = req.get("op"), req.get("kwargs") or {}
            if op in (None, "ping_socket"):  # liveness probe
                return
            if op == "reload":  # pick up code changes in the Flow steps
                import importlib
                from cli_anything.flow.core import options as _O, flow_ops as _F
                importlib.reload(_O)
                importlib.reload(_F)
                self.sched.ops = _ops()
                send({"ok": True, "result": "reloaded"})
                return
            if op == "queue":
                send({"ok": True, "result": self.sched.info()})
                return
            if op == "shutdown":
                info = self.sched.info()
                if info["running"] and not kwargs.get("force"):
                    send({"ok": False, "type": "FlowError", "error":
                          f"{len(info['running'])} chat(s) are using Flow right now, so it was not stopped. "
                          "Wait for them, or use --force."})
                    return
                self.sched.stopping = True
                self.cleanup()
                send({"ok": True, "result": "bye"})
                os._exit(0)
            if op not in self.sched.ops:
                send({"ok": False, "error": f"unknown op {op!r}", "type": "FlowError"})
                return
            client = req.get("client") or _peer(conn)
            project = kwargs.get("project_id")
            if project:
                from cli_anything.flow.core import options as O
                project = O.parse_project_id(project) or project
            elif op in PROJECT_OPS:
                project = self.projects.get(client)
                if not project:
                    raise BK.FlowError("no project given. Pass project=<id or link> (each chat works in its own "
                                       "project; see flow_list_projects or flow_new_project).")
            if project and client:
                self.projects[client] = project
                self.projects.move_to_end(client)
                while len(self.projects) > 500:
                    self.projects.popitem(last=False)
            job = Job(op, kwargs, project, send, gone)
            self.sched.submit(job)
            job.done.wait()
        except (BK.FlowError, ValueError) as e:
            send({"ok": False, "error": str(e), "type": type(e).__name__})
        except Exception as e:
            send({"ok": False, "error": f"{type(e).__name__}: {e}", "type": "FlowError"})
        finally:
            for x in (f, conn):
                try:
                    x.close()
                except OSError:
                    pass


def serve() -> None:
    import playwright.sync_api  # noqa: F401  (fail here, before taking over, if the environment is wrong)
    BK.HOME.mkdir(parents=True, exist_ok=True)
    lock = proc.try_lock(LOCK)
    if lock is None:
        return  # one daemon only
    server = Server()

    def bye(*_):
        server.cleanup()
        os._exit(0)

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    server.serve()


# ---------------------------------------------------------------- client
def running() -> bool:
    """True while a daemon lives, however busy it is (its lock is held)."""
    if proc.is_locked(LOCK):
        return True
    try:  # a daemon from before 1.1 has no lock
        with _connect(1) as s:
            if USE_TCP:
                s.sendall(b'{"op": "ping_socket"}\n')
        return True
    except OSError:
        return False


def start(wait_s: float = 20) -> dict:
    if running():
        return {"status": "already_running", "socket": str(SOCK)}
    pid = proc.spawn("cli_anything.flow.daemon", LOG)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            _connect(1).close()
            return {"status": "started", "pid": pid, "socket": str(SOCK)}
        except OSError:
            time.sleep(0.1)
    raise BK.FlowError(f"flow daemon did not start; see {LOG}")


def stop(force: bool = False) -> dict:
    """Stop the worker. The Chrome connection stays, so starting again needs no Allow."""
    if not running():
        return {"status": "not_running"}
    try:
        call("shutdown", force=force)
    except BK.FlowError as e:
        if "using Flow right now" in str(e):
            raise
    except Exception:
        pass
    for _ in range(50):
        if not proc.is_locked(LOCK):
            break
        time.sleep(0.1)
    return {"status": "stopped"}


_ERRORS = {"NotSignedIn": BK.NotSignedIn, "HumanCheck": BK.HumanCheck, "ValueError": ValueError}


def _open(wait_s: float = 30) -> socket.socket:
    """Connect to the daemon, starting it if there is none. A busy moment means wait, not start another."""
    deadline = time.time() + wait_s
    while True:
        try:
            return _connect(10)
        except OSError:
            if time.time() > deadline:
                raise BK.FlowError(f"the flow daemon is not answering; see {LOG}") from None
            if not proc.is_locked(LOCK):
                start()
            time.sleep(0.2)


def call(op: str, progress=None, timeout: float = 7200, **kwargs):
    """Run an operation in the daemon (starting it if needed). Raises FlowError/ValueError like the direct call."""
    with _open() as s:
        s.settimeout(timeout)
        f = s.makefile("rwb")
        f.write((json.dumps({"op": op, "kwargs": kwargs, "client": CLIENT}) + "\n").encode())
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
