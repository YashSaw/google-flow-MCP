"""Many chats at once: one Chrome connection, one worker, up to 10 tabs. No real browser."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import websockets

from cli_anything.flow import daemon as D
from cli_anything.flow.core import session as S
from cli_anything.flow.utils import proc
from cli_anything.flow.utils.tab_relay import TabRelay

ROOT = str(Path(__file__).resolve().parents[3])


class Chrome:
    """Fake Chrome: every tab is separate; echoes which session a script ran in."""

    def __init__(self, accept_delay=0.0):
        self.accept_delay, self.connections, self.tabs, self.received = accept_delay, 0, {}, []
        self.sockets = []
        self.ready = threading.Event()
        threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True).start()
        assert self.ready.wait(5)

    async def _allow(self, conn, request):
        self.connections += 1                       # = one Allow prompt
        await asyncio.sleep(self.accept_delay)      # the user takes a moment to click

    async def _main(self):
        self.loop = asyncio.get_running_loop()

        async def handler(ws):
            self.sockets.append(ws)
            async for raw in ws:
                m = json.loads(raw)
                self.received.append(m)
                meth, p, res = m["method"], m.get("params", {}), {}
                if meth == "Target.createTarget":
                    tid = f"T{len(self.tabs)}"
                    self.tabs[tid] = p["url"]
                    res = {"targetId": tid}
                elif meth == "Target.getTargetInfo":
                    if p["targetId"] not in self.tabs:
                        await ws.send(json.dumps({"id": m["id"], "error": {"message": "No target"}}))
                        continue
                    res = {"targetInfo": {"targetId": p["targetId"], "type": "page", "url": self.tabs[p["targetId"]]}}
                elif meth == "Target.attachToTarget":
                    res = {"sessionId": "S-" + p["targetId"]}
                elif meth == "Target.getTargets":
                    res = {"targetInfos": [{"targetId": t, "type": "page"} for t in self.tabs]}
                elif meth == "Runtime.evaluate":
                    await asyncio.sleep(0.01)
                    res = {"ran_in": m["sessionId"], "expression": p["expression"]}
                out = {"id": m["id"], "result": res}
                if "sessionId" in m:
                    out["sessionId"] = m["sessionId"]
                await ws.send(json.dumps(out))
        async with websockets.serve(handler, "127.0.0.1", 0, process_request=self._allow) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self.url = f"ws://127.0.0.1:{self.port}"
            self.ready.set()
            await asyncio.Future()

    def drop(self):
        for ws in self.sockets:
            asyncio.run_coroutine_threadsafe(ws.close(), self.loop).result(5)


async def _client(url):
    ws = await websockets.connect(url)
    await ws.send(json.dumps({"id": 1, "method": "Target.setAutoAttach", "params": {}}))
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if m.get("method") == "Target.attachedToTarget":
            return ws, m["params"]["sessionId"]


async def _ask(ws, msg):
    await ws.send(json.dumps(msg))
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if m.get("id") == msg["id"]:
            return m


# ------------------------------------------------------------ the shared Chrome connection
def test_ten_clients_share_one_connection_and_never_mix(tmp_path):
    chrome = Chrome(accept_delay=0.3)
    r = TabRelay(chrome.url, tmp_path / "tab.json")
    r.start_in_thread(10)

    async def go():
        clients = await asyncio.gather(*[_client(r.url_for(str(i))) for i in range(10)])

        async def work(i, ws, sid):
            for n in range(2, 32):  # all ten use the SAME message ids, as Playwright does
                m = await _ask(ws, {"id": n, "sessionId": sid, "method": "Runtime.evaluate",
                                    "params": {"expression": f"{i}:{n}"}})
                assert m["result"] == {"ran_in": sid, "expression": f"{i}:{n}"}
        await asyncio.gather(*[work(i, *c) for i, c in enumerate(clients)])
        foreign = await _ask(clients[0][0], {"id": 99, "sessionId": clients[1][1], "method": "Runtime.evaluate",
                                             "params": {"expression": "x"}})
        targets = await _ask(clients[0][0], {"id": 100, "method": "Target.getTargets"})
        for ws, _ in clients:
            await ws.close()
        return {sid for _, sid in clients}, foreign, targets

    sids, foreign, targets = asyncio.run(go())
    assert len(sids) == 10 and chrome.connections == 1
    assert "error" in foreign                                  # one chat can't touch another chat's tab
    assert len(targets["result"]["targetInfos"]) == 1          # or even see it


def test_chats_arriving_before_allow_share_one_prompt(tmp_path):
    chrome = Chrome(accept_delay=1.0)
    r = TabRelay(chrome.url, tmp_path / "tab.json")
    threading.Thread(target=r.start_in_thread, args=(10,), daemon=True).start()
    assert r.ready.wait(5)

    async def one(i):
        ws, sid = await _client(r.url_for(str(i)))
        await ws.close()

    async def go():
        await asyncio.gather(*[one(i) for i in range(10)])
    asyncio.run(go())
    assert chrome.connections == 1


def test_waiting_too_long_keeps_the_same_prompt(tmp_path):
    chrome = Chrome(accept_delay=1.0)
    r = TabRelay(chrome.url, tmp_path / "tab.json")
    with pytest.raises(RuntimeError, match="click Allow"):
        r.start_in_thread(0.2)
    asyncio.run_coroutine_threadsafe(r.ensure_upstream(5), r.loop).result(6)
    assert chrome.connections == 1


def test_refused_prompt_is_not_repeated_for_every_waiting_chat(tmp_path):
    calls = []

    def refuse():
        calls.append(1)
        return "ws://127.0.0.1:9"  # nothing listens there
    r = TabRelay(refuse, tmp_path / "tab.json")
    for _ in range(5):
        with pytest.raises(RuntimeError, match="refused"):
            if r.loop is None:
                r.start_in_thread(5)
            else:
                asyncio.run_coroutine_threadsafe(r.ensure_upstream(5), r.loop).result(6)
    assert len(calls) == 1


def test_reconnects_after_chrome_restart(tmp_path):
    chrome = Chrome()
    r = TabRelay(chrome.url, tmp_path / "tab.json")
    r.start_in_thread(10)
    r.prepare("0")
    chrome.drop()
    for _ in range(50):
        if not r.alive():
            break
        time.sleep(0.05)
    assert not r.alive()
    r.prepare("0")
    assert r.alive() and chrome.connections == 2


# ------------------------------------------------------------ the queue
class FakeSlot(D.Slot):
    def work(self, job):
        self.sched.ops[job.op](self, job)
        job.send({"ok": True, "result": self.n})


def _sched(op, slots=10):
    return D.Scheduler(slots, slot_cls=FakeSlot, ops={"generate": op})


def _job(project, out, gone=lambda: False):
    return D.Job("generate", {}, project, out.append, gone)


def test_ten_projects_run_at_the_same_time():
    together = threading.Barrier(10, timeout=5)
    s = _sched(lambda slot, job: together.wait())  # passes only if all ten are inside at once
    jobs = [_job(f"p{i}", []) for i in range(10)]
    for j in jobs:
        s.submit(j)
    assert all(j.done.wait(6) for j in jobs)
    assert not together.broken and len(s.slots) == 10


def test_same_project_runs_in_order_never_together():
    order, inside, lock = [], [], threading.Lock()

    def op(slot, job):
        with lock:
            inside.append(1)
            assert len(inside) == 1
        time.sleep(0.02)
        order.append(job.t)
        inside.pop()
    s = _sched(op)
    outs = [[] for _ in range(8)]
    jobs = [_job("same", o) for o in outs]
    for j in jobs:
        s.submit(j)
    assert all(j.done.wait(5) for j in jobs)
    assert order == [j.t for j in jobs]
    assert "waiting in line" in outs[-1][0]["progress"]


def test_more_chats_than_tabs_wait_instead_of_failing():
    s = _sched(lambda slot, job: time.sleep(0.05))
    outs = [[] for _ in range(35)]
    jobs = [_job(f"p{i}", o) for i, o in enumerate(outs)]
    for j in jobs:
        s.submit(j)
    assert all(j.done.wait(5) for j in jobs)
    assert all(o[-1]["ok"] for o in outs) and len(s.slots) == 10


def test_stopped_chat_does_not_start_its_waiting_job():
    ran = []
    s = _sched(lambda slot, job: (ran.append(job.project), time.sleep(0.1)), slots=1)
    a, b, c = _job("a", []), _job("b", [], gone=lambda: True), _job("c", [])
    for j in (a, b, c):
        s.submit(j)
    assert all(j.done.wait(3) for j in (a, b, c))
    assert ran == ["a", "c"]


# ------------------------------------------------------------ processes
def _env(tmp):
    # a short socket path (macOS limits it) and a private lock, away from the real daemon
    return {**{k: v for k, v in os.environ.items() if not k.startswith("FLOW_")}, "HOME": str(tmp),
            "FLOW_CLI_HOME": str(tmp / ".flow-cli"), "PYTHONPATH": ROOT}


def test_burst_of_starts_leaves_one_daemon():
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="fl", dir="/tmp" if os.name != "nt" else None))
    (tmp / ".flow-cli").mkdir()
    code = "from cli_anything.flow import daemon as D; print(D.call('queue')['max_tabs'])"
    try:
        ps = [subprocess.Popen([sys.executable, "-c", code], env=_env(tmp), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True) for _ in range(10)]
        res = [p.communicate(timeout=60) for p in ps]
        assert [o.strip() for o, _ in res] == ["10"] * 10, res
        pid = int((tmp / ".flow-cli/daemon.pid").read_text())
        # a second daemon started on purpose gives way at once
        assert subprocess.run([sys.executable, "-m", "cli_anything.flow.daemon"], env=_env(tmp), timeout=30).returncode == 0
        assert int((tmp / ".flow-cli/daemon.pid").read_text()) == pid
        stop = "from cli_anything.flow import daemon as D; print(D.stop())"
        out = subprocess.run([sys.executable, "-c", stop], env=_env(tmp), capture_output=True, text=True, timeout=30)
        assert "stopped" in out.stdout, out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_history_survives_ten_writers(tmp_path):
    p = tmp_path / "session.json"
    ts = [threading.Thread(target=lambda i=i: [S.update(lambda s: S.record(s, "x", n=i), p) for _ in range(10)])
          for i in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(S.load_session(p)["history"]) == 100


def test_lock_is_exclusive(tmp_path):
    f = proc.try_lock(tmp_path / "l")
    assert proc.is_locked(tmp_path / "l")
    f.close()
    assert not proc.is_locked(tmp_path / "l")
