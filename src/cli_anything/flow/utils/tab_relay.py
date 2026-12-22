"""Tab relay: ONE Chrome connection, shared by up to MAX_SLOTS automation clients, each seeing only its own tab.

Why: Playwright's connect_over_cdp attaches to every tab in the browser and applies its defaults to all of
them (forced light mode, redirected downloads), and Chrome asks "Allow" for every new connection.

    Playwright (slot 0) <-+
    Playwright (slot 1) <-+-> ws://127.0.0.1:<port>/<token>/devtools/browser/<slot> <-> relay <-> user's Chrome
    ...                 <-+

- The relay holds the single real connection: one "Allow" per Chrome session, however many chats work.
- Each slot has its own background Flow tab. A client can neither see nor touch other slots' tabs, nor any
  of the user's tabs.
- Browser-wide commands that would touch other tabs are answered here and never reach Chrome.
- When a client disconnects, its sessions are detached, so every emulation it set is cleared.
- Local clients must know the random token (kept in a file only this user can read).
"""
from __future__ import annotations

import asyncio
import hmac
import itertools
import json
import secrets
import threading
import time
from pathlib import Path

import websockets

FLOW_URL = "https://flow.google.com/"
# HARD RULE: the tool may only open Google Flow. Any navigation or new tab elsewhere is refused here,
# below Playwright, so no chat, prompt or code path can point the tool at another site.
ALLOWED_HOSTS = {"flow.google.com"}
# Never accepted inside a page session either: they could reach past the tool's own tab.
PAGE_FORBIDDEN = {"Target.createTarget", "Target.attachToTarget", "Target.attachToBrowserTarget",
                  "Target.exposeDevToolsProtocol", "Target.getTargets", "Browser.close", "Browser.crash",
                  "Browser.setDownloadBehavior"}
ALLOW_WAIT_S = 100        # how long one request waits for the user's Allow click
ALLOW_PROMPT_S = 1800     # how long the SAME prompt is kept pending (later requests join it, no second prompt)
DENIED_COOLDOWN_S = 20    # after a refusal, don't prompt again at once for every waiting chat

ALLOW_MSG = ("Chrome is waiting for you to click Allow (one click, for all chats). Click Allow in Chrome, then "
             "retry. Do not restart the tool: the same prompt stays valid.")


def url_allowed(url: str) -> bool:
    from urllib.parse import urlparse
    if not url or url in ("about:blank",):
        return True
    u = urlparse(url)
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS


class Slot:
    """One automation client and its own tab."""

    def __init__(self, name: str):
        self.name = name
        self.profile: str | None = None
        self.context: str | None = None
        self.targets: set[str] = set()
        self.sessions: set[str] = set()
        self.top_sessions: set[str] = set()
        self.virtual: set[str] = set()  # "whole browser" sessions, played by the relay and filtered like the rest
        self.ws = None
        self.tab_lock = asyncio.Lock()
        self.attach_lock = asyncio.Lock()

    async def send(self, msg: dict):
        if self.ws is not None:
            try:
                await self.ws.send(json.dumps(msg))
            except Exception:
                pass

    async def reply(self, mid, result=None, error=None, sid=None):
        msg = {"id": mid}
        if sid is not None:
            msg["sessionId"] = sid
        if error:
            msg["error"] = {"code": -32000, "message": error}
        else:
            msg["result"] = result or {}
        await self.send(msg)


class TabRelay:
    def __init__(self, upstream_url, state_file: Path, profile: str | None = None):
        """upstream_url: Chrome's websocket address, or a function returning it."""
        self.upstream_url = upstream_url
        self.state_file = Path(state_file)
        self.profile = (profile or "").strip() or None
        self.token = secrets.token_urlsafe(24)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.port: int | None = None
        self.up = None
        self.connects = 0                              # how many times Chrome was asked (= Allow prompts)
        self._connecting: asyncio.Task | None = None
        self._last_fail: tuple[float, str] | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}  # the relay's own calls
        self._fwd: dict[int, tuple] = {}               # upstream id -> (slot, client's id, method)
        self._owner: dict[str, Slot] = {}              # sessionId -> slot
        self._ctx: dict[str, str] = {}                 # profile name -> browserContextId
        self._ctx_lock: asyncio.Lock | None = None
        self.slots: dict[str, Slot] = {}
        self.ready = threading.Event()

    # ------------------------------------------------------------ lifecycle
    def start_in_thread(self, timeout: float = 120) -> int:
        """Serve and connect to Chrome from a background thread (tests, embedding)."""
        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.serve_forever())
        threading.Thread(target=run, name="flow-tab-relay", daemon=True).start()
        if not self.ready.wait(15):
            raise RuntimeError("tab relay did not start")
        asyncio.run_coroutine_threadsafe(self.ensure_upstream(timeout), self.loop).result(timeout + 5)
        return self.port

    async def serve_forever(self, on_ready=None):
        self.loop = asyncio.get_running_loop()
        self._ctx_lock = asyncio.Lock()
        async with websockets.serve(self._client_handler, "127.0.0.1", 0, max_size=None, ping_interval=None) as server:
            self.port = server.sockets[0].getsockname()[1]
            if on_ready:
                on_ready()
            self.ready.set()
            await asyncio.Future()

    def url_for(self, slot: str = "0") -> str:
        return f"ws://127.0.0.1:{self.port}/{self.token}/devtools/browser/{slot}"

    @property
    def url(self) -> str:
        return self.url_for("0")

    def alive(self) -> bool:
        return self.up is not None

    # ------------------------------------------------------------ the one Chrome connection
    async def ensure_upstream(self, wait_s: float = ALLOW_WAIT_S):
        """Connected? Else connect. All callers share one attempt, so Chrome shows one prompt at most."""
        if self.up is not None:
            return
        if self._connecting is None or self._connecting.done():
            if self._last_fail and time.time() - self._last_fail[0] < DENIED_COOLDOWN_S:
                raise RuntimeError(self._last_fail[1])
            self._connecting = asyncio.ensure_future(self._connect())
        done, _ = await asyncio.wait({self._connecting}, timeout=wait_s)
        if not done:
            raise RuntimeError(ALLOW_MSG)
        self._connecting.result()

    async def _connect(self):
        try:
            url = self.upstream_url
            if callable(url):
                url = await asyncio.get_running_loop().run_in_executor(None, url)
            self.connects += 1
            up = await websockets.connect(url, max_size=None, ping_interval=None, open_timeout=ALLOW_PROMPT_S)
        except Exception as e:
            text = str(e) or type(e).__name__
            if "not accepting" not in text:
                text = (f"Chrome refused the connection ({text}). If you clicked Don't allow or closed the prompt, "
                        "retry and click Allow.")
            self._last_fail = (time.time(), text)
            raise RuntimeError(text) from None
        self._last_fail = None
        self.up = up
        asyncio.ensure_future(self._read_upstream(up))

    async def _upstream_lost(self):
        self.up = None
        self._ctx.clear()
        self._owner.clear()
        self._fwd.clear()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("Chrome connection closed"))
        self._pending.clear()
        for s in list(self.slots.values()):
            s.sessions.clear()
            s.top_sessions.clear()
            s.targets.clear()
            if s.ws is not None:
                asyncio.ensure_future(s.ws.close(code=1012, reason="Chrome connection closed"))

    async def _call(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        if self.up is None:
            raise RuntimeError("Chrome connection closed")
        mid = next(self._ids)
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self.up.send(json.dumps(msg))
            res = await asyncio.wait_for(fut, 60)
        finally:
            self._pending.pop(mid, None)
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error']}")
        return res.get("result", {})

    async def _forward(self, slot: Slot, msg: dict, via: str | None = None):
        """Send a client's message on. Every client numbers its messages from 1, so give it our own id."""
        if self.up is None:
            await slot.reply(msg.get("id"), error="Chrome connection closed", sid=via or msg.get("sessionId"))
            return
        mid = next(self._ids)
        self._fwd[mid] = (slot, msg.get("id"), msg.get("method"), via)
        await self.up.send(json.dumps({**msg, "id": mid}))

    # ------------------------------------------------------------ profiles and tabs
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

    async def _find_profile(self, profile: str) -> str:
        """browserContextId of the chosen profile (looked up once per Chrome session). Chrome's target list is
        used only for its profile ids; tab addresses and titles in it are discarded unread."""
        async with self._ctx_lock:
            key = profile.lower()
            if key in self._ctx:
                return self._ctx[key]
            infos = (await self._call("Target.getTargets")).get("targetInfos", [])
            ctxs = list(dict.fromkeys(t.get("browserContextId") for t in infos if t.get("type") == "page"))
            del infos
            seen = []
            for ctx in ctxs:
                try:
                    name = await self._profile_name(ctx)
                except Exception:
                    continue  # some contexts can't open tabs (e.g. another tool's private session): skip them
                seen.append(name)
                if name.strip().lower() == key:
                    self._ctx[key] = ctx
                    return ctx
            raise RuntimeError(
                f"The Chrome profile '{profile}' is not open. Open a Chrome window with that profile "
                f"(profile menu at the top right of Chrome), then retry. Open profiles: "
                f"{', '.join(n for n in seen if n) or 'none found'}.")

    def _load_tabs(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except Exception:
            return {}

    def _save_tab(self, slot: Slot, tid: str | None):
        state = self._load_tabs()
        tabs = state.get("tabs", {})
        if tid:
            tabs[slot.name] = {"targetId": tid, "profile": slot.profile}
        else:
            tabs.pop(slot.name, None)
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({"tabs": tabs}))

    def _slot(self, name: str) -> Slot:
        if name not in self.slots:
            self.slots[name] = Slot(name)
            self.slots[name].profile = self.profile
        return self.slots[name]

    async def _ensure_tab(self, slot: Slot) -> dict:
        """Reuse the slot's tab if it still exists (asking Chrome about that tab only), else open a new
        background Flow tab, in the chosen profile if one is set."""
        await self.ensure_upstream()
        async with slot.tab_lock:
            saved = self._load_tabs().get("tabs", {}).get(slot.name) or {}
            info = None
            if saved.get("targetId") and saved.get("profile") == slot.profile:
                try:
                    info = (await self._call("Target.getTargetInfo", {"targetId": saved["targetId"]}))["targetInfo"]
                    if info.get("type") != "page":
                        info = None
                except Exception:
                    info = None  # closed
            if info is None:
                for attempt in (1, 2):
                    params = {"url": FLOW_URL, "background": True}
                    if slot.profile:
                        params["browserContextId"] = await self._find_profile(slot.profile)
                    try:
                        tid = (await self._call("Target.createTarget", params))["targetId"]
                        break
                    except RuntimeError:  # the profile's window was closed and reopened: look it up again
                        if attempt == 2 or not slot.profile:
                            raise
                        self._ctx.pop(slot.profile.lower(), None)
                info = (await self._call("Target.getTargetInfo", {"targetId": tid}))["targetInfo"]
                self._save_tab(slot, tid)
            slot.context = info.get("browserContextId")
            slot.targets.add(info["targetId"])
            return info

    def prepare(self, slot: str = "0") -> dict:
        """Find or open the slot's Flow tab now (from another thread), so problems such as a closed profile
        come back as a clear error instead of a hung connection."""
        return asyncio.run_coroutine_threadsafe(self._ensure_tab(self._slot(slot)), self.loop).result(180)

    async def set_slot_profile(self, slot: Slot, profile: str | None):
        profile = (profile or "").strip() or None
        if slot.profile != profile:
            await self.close_slot(slot)
            slot.profile = profile

    async def close_slot(self, slot: Slot):
        """Close the slot's own tab(s)."""
        saved = (self._load_tabs().get("tabs", {}).get(slot.name) or {}).get("targetId")
        if self.up is not None:
            for t in slot.targets | ({saved} if saved else set()):
                try:
                    await self._call("Target.closeTarget", {"targetId": t})
                except Exception:
                    pass
        slot.targets = set()
        slot.context = None
        self._save_tab(slot, None)

    async def _attach(self, slot: Slot, target_id: str):
        sid = (await self._call("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        self._own(slot, sid, top=True)
        info = (await self._call("Target.getTargetInfo", {"targetId": target_id}))["targetInfo"]
        info["attached"] = True
        await slot.send({"method": "Target.attachedToTarget",
                         "params": {"sessionId": sid, "targetInfo": info, "waitingForDebugger": False}})

    def _own(self, slot: Slot, sid: str, top: bool = False):
        slot.sessions.add(sid)
        self._owner[sid] = slot
        if top:
            slot.top_sessions.add(sid)

    def _disown(self, sid: str):
        slot = self._owner.pop(sid, None)
        if slot:
            slot.sessions.discard(sid)
            slot.top_sessions.discard(sid)

    # ------------------------------------------------------------ Chrome -> clients
    async def _read_upstream(self, up):
        try:
            async for raw in up:
                msg = json.loads(raw)
                mid = msg.get("id")
                if mid is None:
                    await self._route_event(msg)
                    continue
                fut = self._pending.pop(mid, None)
                if fut is not None:
                    if not fut.done():
                        # Own the session before any of its events can arrive.
                        fut.set_result(msg)
                    continue
                slot, client_id, method, via = self._fwd.pop(mid, (None, None, None, None))
                if slot is None:
                    continue
                new_sid = (msg.get("result") or {}).get("sessionId")
                if new_sid:
                    self._own(slot, new_sid)  # attached through one of the slot's sessions: stays the slot's
                if method == "Target.getTargets" and "result" in msg:
                    msg["result"]["targetInfos"] = [t for t in msg["result"].get("targetInfos", [])
                                                    if t.get("targetId") in slot.targets]
                await slot.send({**msg, "id": client_id, **({"sessionId": via} if via else {})})
        except Exception:
            pass
        finally:
            if self.up is up:
                await self._upstream_lost()

    async def _route_event(self, msg: dict):
        sid, method, params = msg.get("sessionId"), msg.get("method", ""), msg.get("params", {})
        if sid is not None:
            slot = self._owner.get(sid)
            if slot is None:
                return  # someone else's session
            if method == "Target.attachedToTarget":
                self._own(slot, params["sessionId"])
            elif method == "Target.detachedFromTarget":
                self._disown(params.get("sessionId"))
            await slot.send(msg)
            return
        if method == "Target.attachedToTarget":
            return  # the relay announces its own attach to the client itself (avoids a duplicate)
        if method == "Target.detachedFromTarget":
            slot = self._owner.get(params.get("sessionId"))
            if slot:
                self._disown(params["sessionId"])
                await slot.send(msg)
            return
        tid = (params.get("targetInfo") or {}).get("targetId") or params.get("targetId")
        if method.startswith("Target.") and tid:
            for slot in self.slots.values():
                if tid in slot.targets:
                    if method == "Target.targetDestroyed":
                        slot.targets.discard(tid)
                    await slot.send(msg)
        # everything else (other tabs, browser-wide downloads, ...) is dropped

    # ------------------------------------------------------------ clients -> Chrome
    async def _client_handler(self, ws):
        parts = ws.request.path.strip("/").split("/")
        if not parts or not hmac.compare_digest(parts[0].encode(), self.token.encode()):
            await ws.close(code=1008, reason="not authorized")
            return
        if parts[1:] == ["control"]:
            await self._control(ws)
            return
        if len(parts) != 4 or parts[1:3] != ["devtools", "browser"]:
            await ws.close(code=1008, reason="unknown path")
            return
        slot = self._slot(parts[3])
        if slot.ws is not None:  # a dead worker's leftover: the newcomer takes over its own slot
            await slot.ws.close(code=1012, reason="replaced")
            await self._release(slot)
        slot.ws = ws
        try:
            await self._ensure_tab(slot)
            async for raw in ws:
                await self._from_client(slot, json.loads(raw))
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            if slot.ws is ws:
                await self._release(slot)

    async def _release(self, slot: Slot):
        slot.ws = None
        slot.virtual.clear()
        for sid in list(slot.top_sessions):  # clears every emulation/override Playwright set
            try:
                await self._call("Target.detachFromTarget", {"sessionId": sid})
            except Exception:
                pass
        for sid in list(slot.sessions):
            self._disown(sid)

    async def _control(self, ws):
        """Requests from the flow daemon: {"op": "status" | "prepare" | "close_slot", ...}."""
        async for raw in ws:
            try:
                req = json.loads(raw)
                op = req.get("op")
                if op == "status":
                    out = {"connected": self.up is not None, "connects": self.connects,
                           "waiting_for_allow": bool(self._connecting and not self._connecting.done()),
                           "tabs": {n: len(s.targets) for n, s in self.slots.items() if s.targets}}
                elif op == "prepare":
                    slot = self._slot(str(req["slot"]))
                    await self.ensure_upstream()
                    await self.set_slot_profile(slot, req.get("profile"))
                    await self._ensure_tab(slot)
                    out = {"url": self.url_for(slot.name)}
                elif op == "close_slot":
                    if self.up is not None:
                        await self.close_slot(self._slot(str(req["slot"])))
                    out = {}
                else:
                    raise RuntimeError(f"unknown op {op!r}")
                await ws.send(json.dumps({"ok": True, "result": out}))
            except websockets.exceptions.ConnectionClosed:
                return
            except Exception as e:
                await ws.send(json.dumps({"ok": False, "error": str(e) or type(e).__name__}))

    async def _from_client(self, slot: Slot, msg: dict):
        mid, method, sid = msg.get("id"), msg.get("method", ""), msg.get("sessionId")
        params = msg.get("params", {})
        via = sid if sid in slot.virtual else None
        if sid is not None and via is None:
            if method == "Page.navigate" and not url_allowed(params.get("url", "")):
                await slot.reply(mid, sid=sid, error="blocked: this tool may only open Google Flow "
                                 f"(https://flow.google.com), not {params.get('url')}")
            elif method in PAGE_FORBIDDEN:
                await slot.reply(mid, sid=sid, error=f"{method} is not available through the Flow tab relay")
            elif sid in slot.sessions:
                await self._forward(slot, msg)
            else:
                await slot.reply(mid, sid=sid, error="session not available through the Flow tab relay")
            return
        plain = {k: v for k, v in msg.items() if k != "sessionId"}
        if method == "Target.setAutoAttach":
            await slot.reply(mid, sid=via)
            async with slot.attach_lock:
                if not slot.top_sessions:
                    info = await self._ensure_tab(slot)
                    await self._attach(slot, info["targetId"])
        elif method in ("Target.setDiscoverTargets", "Browser.setDownloadBehavior", "Target.setRemoteLocations",
                        "Browser.grantPermissions", "Browser.resetPermissions",
                        "Browser.close", "Browser.crash"):
            await slot.reply(mid, sid=via)  # browser-wide: never applied to the user's Chrome
        elif method == "Target.createTarget":
            if not url_allowed(params.get("url", "")):
                await slot.reply(mid, sid=via, error="blocked: this tool may only open Google Flow (https://flow.google.com)")
                return
            extra = {"browserContextId": slot.context} if slot.profile and slot.context else {}
            res = await self._call("Target.createTarget", {**params, **extra, "background": True})
            slot.targets.add(res["targetId"])
            self._save_tab(slot, res["targetId"])
            await slot.reply(mid, res, sid=via)
            await self._attach(slot, res["targetId"])
        elif method == "Target.attachToBrowserTarget":
            # Playwright asks for this before each download. A real one could reach every tab, so the relay plays it.
            new = f"flow-relay-{next(self._ids)}"
            slot.virtual.add(new)
            await slot.reply(mid, {"sessionId": new}, sid=via)
        elif method == "Target.attachToTarget":
            if params.get("targetId") not in slot.targets:
                await slot.reply(mid, sid=via, error="target not available through the Flow tab relay")
                return
            try:
                res = await self._call("Target.attachToTarget", params)
            except Exception as e:
                await slot.reply(mid, sid=via, error=str(e))
                return
            self._own(slot, res["sessionId"], top=True)  # e.g. new_cdp_session(page): cleaned up on disconnect
            await slot.reply(mid, res, sid=via)
        elif method in ("Target.closeTarget", "Target.activateTarget", "Browser.getWindowForTarget",
                        "Target.getTargetInfo") and params.get("targetId"):
            if params["targetId"] in slot.targets:
                await self._forward(slot, plain, via)
            else:
                await slot.reply(mid, sid=via, error="target not available through the Flow tab relay")
        elif method == "Target.detachFromTarget":
            if params.get("sessionId") in slot.virtual:
                slot.virtual.discard(params["sessionId"])
                await slot.reply(mid, sid=via)
                await slot.send({"method": "Target.detachedFromTarget", "params": {"sessionId": params["sessionId"]}})
            elif params.get("sessionId") in slot.sessions:
                self._disown(params["sessionId"])
                await self._forward(slot, plain, via)
            else:
                await slot.reply(mid, sid=via, error="session not available through the Flow tab relay")
        elif method in ("Browser.getVersion", "Target.getTargets", "Target.getBrowserContexts",
                        "Target.getTargetInfo"):
            await self._forward(slot, plain, via)
        else:  # anything else at browser level could reach beyond our tab
            await slot.reply(mid, sid=via, error=f"{method} is not available through the Flow tab relay")
