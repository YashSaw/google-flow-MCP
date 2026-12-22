"""Tab relay: lets Playwright see ONE Chrome tab (the tool's Flow tab) and nothing else.

Why: Playwright's connect_over_cdp attaches to every tab in the browser and applies its defaults to all of
them: it forced the user's pages to light mode (prefers-color-scheme) and redirected every download to a
temp folder. The relay sits between Playwright and Chrome:

    Playwright  <->  ws://127.0.0.1:<relay port>/devtools/browser  <->  relay  <->  the user's Chrome

- It holds the single real connection (one "Allow" per Chrome session).
- It creates (or reuses) one background Flow tab and attaches Playwright only to that tab.
- Browser-wide commands that would touch other tabs (auto-attach, discovery, download behaviour) are
  answered by the relay itself and never reach Chrome; browser-level events about other tabs are dropped.
- When Playwright disconnects, the relay detaches its sessions, so every emulation it set is cleared.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import threading
from pathlib import Path

import websockets

FLOW_URL = "https://flow.google.com/"
# HARD RULE: the tool may only open Google Flow. Any navigation or new tab elsewhere is refused here,
# below Playwright, so no chat, prompt or code path can point the tool at another site.
ALLOWED_HOSTS = {"flow.google.com"}


def url_allowed(url: str) -> bool:
    from urllib.parse import urlparse
    if not url or url in ("about:blank",):
        return True
    u = urlparse(url)
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS


class TabRelay:
    def __init__(self, upstream_url: str, state_file: Path, profile: str | None = None):
        self.upstream_url = upstream_url
        self.state_file = state_file
        self.profile = (profile or "").strip() or None  # Chrome profile name to work in (None = Chrome's default)
        self.context: str | None = None             # that profile's browserContextId
        self.loop: asyncio.AbstractEventLoop | None = None
        self.port: int | None = None
        self.up = None
        self._ids = itertools.count(1_000_000_000)
        self._pending: dict[int, asyncio.Future] = {}
        self._filters: dict[int, str] = {}          # client request id -> how to filter its response
        self.targets: set[str] = set()              # our tab(s)
        self.sessions: set[str] = set()             # sessions owned by the connected client
        self.top_sessions: set[str] = set()
        self.client = None
        self.ready = threading.Event()
        self.error: BaseException | None = None

    # ------------------------------------------------------------ lifecycle
    def start_in_thread(self, timeout: float = 120) -> int:
        t = threading.Thread(target=self._run, name="flow-tab-relay", daemon=True)
        t.start()
        if not self.ready.wait(timeout):
            raise RuntimeError("tab relay did not start (did Chrome ask to Allow the connection?)")
        if self.error:
            raise self.error
        return self.port

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/browser"

    def alive(self) -> bool:
        return self.up is not None and self.error is None

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except BaseException as e:  # surfaced to the daemon
            self.error = e
            self.ready.set()

    async def _main(self):
        self.up = await websockets.connect(self.upstream_url, max_size=None, ping_interval=None,
                                           open_timeout=110)
        reader = asyncio.ensure_future(self._read_upstream())
        server = await websockets.serve(self._client_handler, "127.0.0.1", 0, max_size=None, ping_interval=None)
        self.port = server.sockets[0].getsockname()[1]
        self.ready.set()
        await reader  # ends when Chrome goes away
        self.error = ConnectionError("Chrome connection closed")
        server.close()

    # ------------------------------------------------------------ upstream helpers
    async def _call(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        mid = next(self._ids)
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = self.loop.create_future()
        self._pending[mid] = fut
        await self.up.send(json.dumps(msg))
        res = await asyncio.wait_for(fut, 60)
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error']}")
        return res.get("result", {})

    def prepare(self) -> dict:
        """Find or open the tool's Flow tab now (from the daemon thread), so problems such as a closed
        profile come back as a clear error instead of a hung connection."""
        return asyncio.run_coroutine_threadsafe(self._ensure_tab(), self.loop).result(120)

    def set_profile(self, profile: str | None) -> None:
        """Switch to another Chrome profile: close the tool's old tab; the next client gets a new one."""
        async def go():
            for t in list(self.targets):
                try:
                    await self._call("Target.closeTarget", {"targetId": t})
                except Exception:
                    pass
            self.targets = set()
        asyncio.run_coroutine_threadsafe(go(), self.loop).result(30)
        self.profile = (profile or "").strip() or None
        self.context = None

    async def _profile_name(self, ctx: str) -> str:
        """Display name of the Chrome profile behind a browser context, read from Chrome's own settings page
        in a short-lived background tab (no website is opened, no user tab is touched)."""
        tid = (await self._call("Target.createTarget", {"url": "chrome://settings/manageProfile",
                                                       "browserContextId": ctx, "background": True}))["targetId"]
        try:
            sid = (await self._call("Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
            js = """(() => { const walk = n => { if (!n) return null;
                       if (n.tagName === 'INPUT' && n.value) return n.value;
                       if (n.shadowRoot) { const r = walk(n.shadowRoot); if (r) return r; }
                       for (const c of n.children || []) { const r = walk(c); if (r) return r; } return null; };
                     return walk(document.documentElement); })()"""
            for _ in range(20):
                r = await self._call("Runtime.evaluate", {"expression": js, "returnByValue": True}, sid)
                name = (r.get("result") or {}).get("value")
                if name:
                    return name
                await asyncio.sleep(0.25)
            return ""
        finally:
            await self._call("Target.closeTarget", {"targetId": tid})

    async def _find_profile(self) -> str:
        """browserContextId of the chosen profile. Chrome's target list is used only for its profile ids;
        tab addresses and titles in it are discarded unread."""
        infos = (await self._call("Target.getTargets")).get("targetInfos", [])
        ctxs = list(dict.fromkeys(t.get("browserContextId") for t in infos if t.get("type") == "page"))
        del infos
        seen = []
        for ctx in ctxs:
            name = await self._profile_name(ctx)
            seen.append(name)
            if name.strip().lower() == self.profile.lower():
                return ctx
        raise RuntimeError(
            f"The Chrome profile '{self.profile}' is not open. Open a Chrome window with that profile "
            f"(profile menu at the top right of Chrome), then retry. Open profiles: {', '.join(n for n in seen if n) or 'none found'}.")

    async def _ensure_tab(self) -> dict:
        """Reuse the tool's tab if it still exists (asking Chrome about that tab only), else open a new
        background Flow tab, in the chosen profile if one is set."""
        state = {}
        try:
            state = json.loads(self.state_file.read_text())
        except Exception:
            pass
        info = None
        if state.get("targetId") and state.get("profile") == self.profile:
            try:
                info = (await self._call("Target.getTargetInfo", {"targetId": state["targetId"]}))["targetInfo"]
                if info.get("type") != "page":
                    info = None
            except Exception:
                info = None  # closed
        if info is None:
            params = {"url": FLOW_URL, "background": True}
            if self.profile:
                params["browserContextId"] = await self._find_profile()
            tid = (await self._call("Target.createTarget", params))["targetId"]
            info = (await self._call("Target.getTargetInfo", {"targetId": tid}))["targetInfo"]
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({"targetId": tid, "profile": self.profile}))
        self.context = info.get("browserContextId")
        self.targets = {info["targetId"]}
        return info

    async def _attach_for_client(self, target_id: str):
        sid = (await self._call("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        info = (await self._call("Target.getTargetInfo", {"targetId": target_id}))["targetInfo"]
        info["attached"] = True
        self.sessions.add(sid)
        self.top_sessions.add(sid)
        await self._to_client({"method": "Target.attachedToTarget",
                               "params": {"sessionId": sid, "targetInfo": info, "waitingForDebugger": False}})

    async def _to_client(self, msg: dict):
        if self.client is not None:
            try:
                await self.client.send(json.dumps(msg))
            except Exception:
                pass

    # ------------------------------------------------------------ upstream -> client
    async def _read_upstream(self):
        async for raw in self.up:
            msg = json.loads(raw)
            mid = msg.get("id")
            if mid is not None and mid in self._pending:
                fut = self._pending.pop(mid)
                if not fut.done():
                    fut.set_result(msg)
                continue
            if mid is not None:  # a response to the client
                new_sid = (msg.get("result") or {}).get("sessionId")
                if new_sid and (msg.get("sessionId") in self.sessions or msg.get("sessionId") is None):
                    self.sessions.add(new_sid)  # a session attached through one of ours stays ours
                how = self._filters.pop(mid, None)
                if how == "getTargets" and "result" in msg:
                    msg["result"]["targetInfos"] = [t for t in msg["result"].get("targetInfos", [])
                                                    if t.get("targetId") in self.targets]
                await self._to_client(msg)
                continue
            await self._route_event(msg)

    async def _route_event(self, msg: dict):
        sid = msg.get("sessionId")
        method = msg.get("method", "")
        params = msg.get("params", {})
        if sid is not None:
            if sid not in self.sessions:
                return  # someone else's session (e.g. another tool or extension)
            if method == "Target.detachedFromTarget" and params.get("sessionId") in self.top_sessions:
                self.top_sessions.discard(params.get("sessionId"))
            if method == "Target.attachedToTarget":
                self.sessions.add(params["sessionId"])
            elif method == "Target.detachedFromTarget":
                self.sessions.discard(params.get("sessionId"))
            await self._to_client(msg)
            return
        # browser-level event: only about our tab
        tid = (params.get("targetInfo") or {}).get("targetId") or params.get("targetId")
        if method == "Target.detachedFromTarget" and params.get("sessionId") in self.sessions:
            self.sessions.discard(params["sessionId"])
            self.top_sessions.discard(params["sessionId"])
            await self._to_client(msg)
        elif method == "Target.attachedToTarget":
            return  # the relay announces its own attach to the client itself (avoids a duplicate)
        elif method.startswith("Target.") and tid in self.targets:
            if method == "Target.targetDestroyed":
                self.targets.discard(tid)
            await self._to_client(msg)
        # everything else (other tabs, browser-wide downloads, ...) is dropped

    # ------------------------------------------------------------ client -> upstream
    async def _client_handler(self, ws):
        if self.client is not None:
            await ws.close(code=1013, reason="relay busy: one client at a time")
            return
        self.client = ws
        self._attach_lock = asyncio.Lock()
        try:
            info = await self._ensure_tab()
            async for raw in ws:
                msg = json.loads(raw)
                await self._from_client(msg, info)
        finally:
            self.client = None
            for sid in list(self.top_sessions):  # clears every emulation/override Playwright set
                try:
                    await self._call("Target.detachFromTarget", {"sessionId": sid})
                except Exception:
                    pass
            self.sessions.clear()
            self.top_sessions.clear()

    async def _reply(self, mid, result=None, error=None):
        msg = {"id": mid}
        if error:
            msg["error"] = {"code": -32000, "message": error}
        else:
            msg["result"] = result or {}
        await self._to_client(msg)

    async def _from_client(self, msg: dict, info: dict):
        mid, method, sid = msg.get("id"), msg.get("method", ""), msg.get("sessionId")
        params = msg.get("params", {})
        if sid is not None:
            if method == "Page.navigate" and not url_allowed(params.get("url", "")):
                await self._to_client({"id": mid, "sessionId": sid, "error": {"code": -32000,
                    "message": f"blocked: this tool may only open Google Flow (https://flow.google.com), not {params.get('url')}"}})
                return
            if sid in self.sessions:
                await self.up.send(json.dumps(msg))
            else:
                await self._to_client({"id": mid, "sessionId": sid,
                                       "error": {"code": -32000, "message": "session not available through the Flow tab relay"}})
            return
        if method == "Target.setAutoAttach":
            await self._reply(mid)
            async with self._attach_lock:
                if not self.top_sessions:
                    info = await self._ensure_tab()
                    await self._attach_for_client(info["targetId"])
        elif method in ("Target.setDiscoverTargets", "Browser.setDownloadBehavior",
                        "Target.setRemoteLocations", "Browser.grantPermissions", "Browser.resetPermissions"):
            await self._reply(mid)  # browser-wide: never applied to the user's Chrome
        elif method == "Target.getTargets":
            self._filters[mid] = "getTargets"
            await self.up.send(json.dumps(msg))
        elif method == "Target.createTarget":
            if not url_allowed(params.get("url", "")):
                await self._reply(mid, error="blocked: this tool may only open Google Flow (https://flow.google.com)")
                return
            extra = {"browserContextId": self.context} if self.profile and self.context else {}
            res = await self._call("Target.createTarget", {**params, **extra, "background": True})
            self.targets.add(res["targetId"])
            await self._reply(mid, res)
            await self._attach_for_client(res["targetId"])
        elif method == "Target.attachToTarget":
            if params.get("targetId") not in self.targets:
                await self._reply(mid, error="target not available through the Flow tab relay")
                return
            try:
                res = await self._call("Target.attachToTarget", params)
            except Exception as e:
                await self._reply(mid, error=str(e))
                return
            self.sessions.add(res["sessionId"])      # e.g. new_cdp_session(page): ours, cleaned up on disconnect
            self.top_sessions.add(res["sessionId"])
            await self._reply(mid, res)
        elif method in ("Target.closeTarget", "Target.activateTarget", "Browser.getWindowForTarget"):
            if params.get("targetId") in self.targets:
                await self.up.send(json.dumps(msg))
            else:
                await self._reply(mid, error="target not available through the Flow tab relay")
        elif method == "Target.detachFromTarget":
            if params.get("sessionId") in self.sessions:
                self.sessions.discard(params["sessionId"])
                self.top_sessions.discard(params["sessionId"])
                await self.up.send(json.dumps(msg))
            else:
                await self._reply(mid, error="session not available through the Flow tab relay")
        elif method in ("Browser.close", "Browser.crash"):
            await self._reply(mid)  # never close the user's browser
        else:
            await self.up.send(json.dumps(msg))
