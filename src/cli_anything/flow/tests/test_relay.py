"""Tab relay tests against a fake Chrome (no real browser): Flow-only lock and tab isolation."""
import asyncio
import json
import threading

import pytest
import websockets

from cli_anything.flow.utils.tab_relay import TabRelay, url_allowed

OUR = "OURTAB"
OTHER = "USERTAB"


class FakeChrome:
    """Answers the handful of CDP calls the relay makes and records everything forwarded to it."""

    def __init__(self):
        self.received = []
        self.port = None
        self.ws = None
        self.ready = threading.Event()

    def start(self):
        threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True).start()
        assert self.ready.wait(5)

    async def _main(self):
        async def handler(ws):
            self.ws = ws
            async for raw in ws:
                m = json.loads(raw)
                self.received.append(m)
                meth, mid = m.get("method"), m.get("id")
                res = {}
                if meth == "Target.getTargets":
                    res = {"targetInfos": [{"targetId": OTHER, "type": "page", "url": "https://example.com/"}]}
                elif meth == "Target.createTarget":
                    res = {"targetId": OUR}
                elif meth == "Target.getTargetInfo":
                    res = {"targetInfo": {"targetId": OUR, "type": "page", "url": "https://flow.google.com/",
                                          "browserContextId": "CTX", "attached": False, "title": ""}}
                elif meth == "Target.attachToTarget":
                    res = {"sessionId": "S-" + m["params"]["targetId"]}
                reply = {"id": mid, "result": res}
                if "sessionId" in m:
                    reply["sessionId"] = m["sessionId"]
                await ws.send(json.dumps(reply))
                if meth == "Target.attachToTarget":  # Chrome also announces the attach (must not be duplicated)
                    await ws.send(json.dumps({"method": "Target.attachedToTarget", "params": {
                        "sessionId": "S-" + m["params"]["targetId"], "targetInfo": {"targetId": m["params"]["targetId"]},
                        "waitingForDebugger": False}}))
                    # and something happening in the user's own tab
                    await ws.send(json.dumps({"method": "Target.targetInfoChanged",
                                              "params": {"targetInfo": {"targetId": OTHER, "url": "https://example.com/x"}}}))
                    await ws.send(json.dumps({"method": "Page.frameNavigated", "sessionId": "S-" + OTHER, "params": {}}))

        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self.ready.set()
            await asyncio.Future()


@pytest.fixture
def relay(tmp_path):
    chrome = FakeChrome()
    chrome.start()
    r = TabRelay(f"ws://127.0.0.1:{chrome.port}", tmp_path / "tab.json")
    r.start_in_thread(timeout=10)
    return r, chrome


async def _session(url):
    """Connect like Playwright does, return (ws, page session id, messages seen by the client)."""
    ws = await websockets.connect(url)
    seen = []
    await ws.send(json.dumps({"id": 1, "method": "Target.setAutoAttach",
                              "params": {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}}))
    sid = None
    for _ in range(10):
        m = json.loads(await asyncio.wait_for(ws.recv(), 5))
        seen.append(m)
        if m.get("method") == "Target.attachedToTarget":
            sid = m["params"]["sessionId"]
            break
    return ws, sid, seen


async def _ask(ws, msg):
    await ws.send(json.dumps(msg))
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if m.get("id") == msg["id"]:
            return m


def test_url_allowed():
    assert url_allowed("https://flow.google.com/project/abc")
    assert url_allowed("about:blank")
    for bad in ["https://example.com", "http://flow.google.com/", "https://flow.google.com.evil.io/",
                "https://example.com/", "file:///etc/passwd", "javascript:alert(1)", "chrome://settings"]:
        assert not url_allowed(bad), bad


def test_attaches_only_our_tab_once(relay):
    r, chrome = relay

    async def go():
        ws, sid, seen = await _session(r.url)
        await asyncio.sleep(0.3)
        extra = []
        try:
            while True:
                extra.append(json.loads(await asyncio.wait_for(ws.recv(), 0.5)))
        except asyncio.TimeoutError:
            pass
        await ws.close()
        return sid, seen + extra

    sid, msgs = asyncio.run(go())
    assert sid == "S-" + OUR
    attached = [m for m in msgs if m.get("method") == "Target.attachedToTarget"]
    assert len(attached) == 1                                  # no duplicate announcement
    assert not any(OTHER in json.dumps(m) for m in msgs)       # nothing about the user's tab leaks through


def test_blocks_navigation_outside_flow(relay):
    r, chrome = relay

    async def go():
        ws, sid, _ = await _session(r.url)
        bad = await _ask(ws, {"id": 7, "sessionId": sid, "method": "Page.navigate", "params": {"url": "https://example.com/"}})
        good = await _ask(ws, {"id": 8, "sessionId": sid, "method": "Page.navigate",
                               "params": {"url": "https://flow.google.com/project/x"}})
        newtab = await _ask(ws, {"id": 9, "method": "Target.createTarget", "params": {"url": "https://example.com/"}})
        await ws.close()
        return bad, good, newtab

    bad, good, newtab = asyncio.run(go())
    assert "blocked" in bad["error"]["message"] and bad["sessionId"]
    assert "error" not in good
    assert "blocked" in newtab["error"]["message"]
    navs = [m["params"]["url"] for m in chrome.received if m.get("method") == "Page.navigate"]
    assert navs == ["https://flow.google.com/project/x"]       # the blocked ones never reached Chrome
    assert not any(m.get("method") == "Target.createTarget" and "example.com" in json.dumps(m) for m in chrome.received)


def test_browser_wide_commands_never_reach_chrome(relay):
    r, chrome = relay

    async def go():
        ws, sid, _ = await _session(r.url)
        replies = []
        for i, meth in enumerate(["Browser.setDownloadBehavior", "Target.setDiscoverTargets", "Browser.close"]):
            replies.append(await _ask(ws, {"id": 20 + i, "method": meth, "params": {}}))
        other = await _ask(ws, {"id": 30, "sessionId": "S-" + OTHER, "method": "Runtime.evaluate",
                                "params": {"expression": "document.cookie"}})
        await ws.close()
        return replies, other

    replies, other = asyncio.run(go())
    assert all("error" not in x for x in replies)
    sent = {m.get("method") for m in chrome.received}
    assert not sent & {"Browser.setDownloadBehavior", "Target.setDiscoverTargets", "Browser.close"}
    assert "error" in other                                    # the user's tab can't be scripted
    assert not any(m.get("sessionId") == "S-" + OTHER for m in chrome.received)


class TwoProfileChrome(FakeChrome):
    """Two open profiles: 'Personal' (ctx A) and 'Studio' (ctx B)."""
    NAMES = {"CTX-A": "Personal", "CTX-B": "Studio"}

    async def _main(self):
        made = {}

        async def handler(ws):
            async for raw in ws:
                m = json.loads(raw)
                self.received.append(m)
                meth, mid, p = m.get("method"), m.get("id"), m.get("params", {})
                res = {}
                if meth == "Target.getTargets":
                    res = {"targetInfos": [{"targetId": "T1", "type": "page", "url": "https://mail.example/", "browserContextId": "CTX-A"},
                                           {"targetId": "T2", "type": "page", "url": "https://bank.example/", "browserContextId": "CTX-B"}]}
                elif meth == "Target.createTarget":
                    tid = f"N{len(made)}"
                    made[tid] = (p.get("url"), p.get("browserContextId"))
                    res = {"targetId": tid}
                elif meth == "Target.getTargetInfo":
                    url, ctx = made.get(p["targetId"], ("", ""))
                    res = {"targetInfo": {"targetId": p["targetId"], "type": "page", "url": url, "browserContextId": ctx}}
                elif meth == "Target.attachToTarget":
                    res = {"sessionId": "S-" + p["targetId"]}
                elif meth == "Runtime.evaluate":
                    tid = m["sessionId"][2:]
                    res = {"result": {"type": "string", "value": self.NAMES[made[tid][1]]}}
                reply = {"id": mid, "result": res}
                if "sessionId" in m:
                    reply["sessionId"] = m["sessionId"]
                await ws.send(json.dumps(reply))

        self.made = made
        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self.ready.set()
            await asyncio.Future()


def test_opens_flow_tab_in_chosen_profile(tmp_path):
    chrome = TwoProfileChrome()
    chrome.start()
    r = TabRelay(f"ws://127.0.0.1:{chrome.port}", tmp_path / "tab.json", profile="studio")
    r.start_in_thread(timeout=10)
    info = r.prepare()
    assert info["browserContextId"] == "CTX-B" and info["url"].startswith("https://flow.google.com")
    # the user's tabs were never attached to or scripted
    assert not any(m.get("sessionId") in ("S-T1", "S-T2") for m in chrome.received)
    assert not any(m.get("method") == "Target.attachToTarget" and m["params"]["targetId"] in ("T1", "T2")
                   for m in chrome.received)
    # second time: reuses the same tab, asks Chrome only about that tab
    before = len(chrome.received)
    assert r.prepare()["targetId"] == info["targetId"]
    assert [m["method"] for m in chrome.received[before:]] == ["Target.getTargetInfo"]


def test_missing_profile_gives_clear_error(tmp_path):
    chrome = TwoProfileChrome()
    chrome.start()
    r = TabRelay(f"ws://127.0.0.1:{chrome.port}", tmp_path / "tab.json", profile="Work")
    r.start_in_thread(timeout=10)
    with pytest.raises(RuntimeError, match="'Work' is not open.*Personal, Studio"):
        r.prepare()


def test_whole_browser_session_is_played_by_the_relay(relay):
    """Playwright's new_cdp_session (used for downloads) asks for one: it must work, and stay locked to our tab."""
    r, chrome = relay

    async def go():
        ws, sid, _ = await _session(r.url)
        root = (await _ask(ws, {"id": 40, "method": "Target.attachToBrowserTarget"}))["result"]["sessionId"]
        ours = await _ask(ws, {"id": 41, "sessionId": root, "method": "Target.attachToTarget",
                               "params": {"targetId": OUR, "flatten": True}})
        other = await _ask(ws, {"id": 42, "sessionId": root, "method": "Target.attachToTarget",
                                "params": {"targetId": OTHER, "flatten": True}})
        nav = await _ask(ws, {"id": 43, "sessionId": root, "method": "Target.createTarget",
                              "params": {"url": "https://example.com/"}})
        dl = await _ask(ws, {"id": 44, "sessionId": root, "method": "Browser.setDownloadBehavior", "params": {}})
        ver = await _ask(ws, {"id": 45, "sessionId": root, "method": "Browser.getVersion"})
        page = await _ask(ws, {"id": 46, "sessionId": sid, "method": "Target.attachToTarget", "params": {"targetId": OTHER}})
        gone = await _ask(ws, {"id": 47, "method": "Target.detachFromTarget", "params": {"sessionId": root}})
        await ws.close()
        return root, ours, other, nav, dl, ver, page, gone

    root, ours, other, nav, dl, ver, page, gone = asyncio.run(go())
    assert ours["result"]["sessionId"] and ours["sessionId"] == root
    assert "error" in other and "error" in nav and "error" in page
    assert "error" not in dl and "error" not in gone and ver["sessionId"] == root
    sent = json.dumps(chrome.received)
    assert "attachToBrowserTarget" not in sent and "setDownloadBehavior" not in sent and OTHER not in sent and root not in sent
