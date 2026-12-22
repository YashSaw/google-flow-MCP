"""Backend for Google Flow (https://flow.google.com): the real Flow web app, driven in a real Chrome.

Flow has no public API. Its page talks to Google through obfuscated `batchexecute` RPCs guarded by
reCAPTCHA Enterprise, so this harness never replays those calls. It drives the real Flow page instead,
through the Chrome DevTools Protocol (Playwright `connect_over_cdp`), in a dedicated Chrome profile:

    ~/.flow-cli/chrome-profile      (override with FLOW_CLI_HOME)
    remote debugging port 9333      (override with FLOW_CDP_PORT)

The person signs in to Google ONCE in that window (`cli-anything-flow browser start`, then sign in by
hand). The tool never types passwords and never solves human checks: if Flow shows one, it stops and
says so.
"""
from __future__ import annotations

import json
import os
import sys
import shutil
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

FLOW_URL = "https://flow.google.com/"
HOME = Path(os.environ.get("FLOW_CLI_HOME", Path.home() / ".flow-cli"))
PROFILE_DIR = HOME / "chrome-profile"
PORT = int(os.environ.get("FLOW_CDP_PORT", "9333"))

IS_WINDOWS = os.name == "nt"
if IS_WINDOWS:
    CHROME_CANDIDATES = [
        str(Path(os.environ.get(v, "")) / "Google/Chrome/Application/chrome.exe")
        for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if os.environ.get(v)
    ]
else:
    CHROME_CANDIDATES = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium",
    ]


class FlowError(RuntimeError):
    """A clear, agent-readable failure."""


class NotSignedIn(FlowError):
    pass


class HumanCheck(FlowError):
    pass


def find_chrome() -> str:
    env = os.environ.get("FLOW_CHROME")
    if env and Path(env).exists():
        return env
    for c in CHROME_CANDIDATES:
        if Path(c).exists():
            return c
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    raise FlowError(
        "Google Chrome not found. Install it from https://www.google.com/chrome/ "
        "or set FLOW_CHROME to the Chrome executable."
    )


def cdp_endpoint() -> str:
    return f"http://127.0.0.1:{PORT}"


def cdp_alive(timeout: float = 1.0) -> dict | None:
    try:
        with urllib.request.urlopen(cdp_endpoint() + "/json/version", timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def start_browser(url: str = FLOW_URL, wait_s: float = 20.0) -> dict:
    """Launch the dedicated Flow Chrome (or reuse it if already running)."""
    info = cdp_alive()
    if info:
        ensure_window(url)
        return {"status": "already_running", "port": PORT, "browser": info.get("Browser"), "profile": str(PROFILE_DIR)}
    chrome = find_chrome()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    log = open(HOME / "chrome.log", "ab")
    proc = subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={PORT}",
            f"--user-data-dir={PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=ChromeWhatsNewUI",
            url,
        ],
        stdout=log, stderr=log,
        **({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS
           else {"start_new_session": True}),
    )
    deadline = time.time() + wait_s
    while time.time() < deadline:
        info = cdp_alive()
        if info:
            (HOME / "chrome.pid").write_text(str(proc.pid))
            return {"status": "started", "pid": proc.pid, "port": PORT, "browser": info.get("Browser"), "profile": str(PROFILE_DIR)}
        if proc.poll() is not None:
            break
        time.sleep(0.4)
    raise FlowError(
        f"Chrome did not open its control port {PORT}. If another app uses that port, set FLOW_CDP_PORT. "
        f"Log: {HOME / 'chrome.log'}"
    )


def stop_browser() -> dict:
    """Close the dedicated Flow Chrome (only the one this tool started; the user's Chrome is never closed)."""
    if not cdp_alive():
        return {"status": "not_running"}
    import signal
    pid_file = HOME / "chrome.pid"
    try:
        pid = int(pid_file.read_text())
        if IS_WINDOWS:  # the pid file is only written for the Chrome this tool started
            subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True)
        else:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
            if f"--remote-debugging-port={PORT}" in cmd and str(PROFILE_DIR) in cmd:
                os.kill(pid, signal.SIGTERM)
    except Exception:
        pass
    for _ in range(25):
        if not cdp_alive():
            pid_file.unlink(missing_ok=True)
            return {"status": "stopped"}
        time.sleep(0.2)
    return {"status": "stop_requested"}


def ensure_window(url: str = FLOW_URL) -> None:
    """On macOS Chrome keeps running after its last window is closed; CDP can't attach then. Reopen one."""
    try:
        with urllib.request.urlopen(cdp_endpoint() + "/json/list", timeout=2) as r:
            targets = json.loads(r.read())
        if any(t.get("type") == "page" for t in targets):
            return
        req = urllib.request.Request(cdp_endpoint() + "/json/new?" + url, method="PUT")
        urllib.request.urlopen(req, timeout=5).read()
        time.sleep(1.5)
    except Exception:
        pass


# ---------------------------------------------------------------- existing-Chrome mode
# Use the person's everyday Chrome (already signed in). Chrome 136+ blocks debugging flags on the default
# profile, so the person turns it on themselves at chrome://inspect/#remote-debugging ("Allow remote
# debugging for this browser instance", Chrome 144+). Chrome then listens on 127.0.0.1 and writes the
# websocket path to <user data dir>/DevToolsActivePort; each new connection may show an Allow prompt.
CONFIG_PATH = HOME / "config.json"
def _default_user_data() -> Path:
    if IS_WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "Google/Chrome/User Data"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    return Path.home() / ".config/google-chrome"


CHROME_USER_DATA = Path(os.environ.get("FLOW_CHROME_USER_DATA", _default_user_data()))


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def browser_mode() -> str:
    # Default: the person's own Chrome (already signed in), through the Flow-only tab relay.
    return os.environ.get("FLOW_BROWSER_MODE") or load_config().get("mode") or "existing"


def _chrome_listen_ports() -> list[int]:
    """Ports the user's main Chrome listens on (not our dedicated one)."""
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP@127.0.0.1", "-sTCP:LISTEN", "-a", "-c", "Google"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    ports = []
    for line in out.splitlines()[1:]:
        try:
            port = int(line.split()[-2].rsplit(":", 1)[1])
        except Exception:
            continue
        if port != PORT and port not in ports:
            ports.append(port)
    return ports


def existing_ws_url() -> str:
    """Websocket URL of the user's own Chrome, or a clear error saying how to switch it on."""
    override = os.environ.get("FLOW_CDP_URL") or load_config().get("cdp_url")
    if override:
        return override
    f = CHROME_USER_DATA / "DevToolsActivePort"
    try:
        lines = f.read_text().split()
        if len(lines) >= 2:
            return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    except Exception:
        pass  # unreadable (macOS privacy) or absent: try the listening ports
    for port in [9222] + _chrome_listen_ports():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
                ws = json.loads(r.read()).get("webSocketDebuggerUrl")
                if ws:
                    return ws
        except Exception:
            continue
    # chrome://inspect mode serves no /json endpoints, but accepts the bare browser path.
    for port in [9222] + _chrome_listen_ports():
        import socket
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return f"ws://127.0.0.1:{port}/devtools/browser"
    raise FlowError(
        "Your Chrome is not accepting tool connections (it was probably restarted). In Chrome open "
        "chrome://inspect/#remote-debugging and tick 'Allow remote debugging for this browser instance', then "
        "retry and click Allow when Chrome asks (once per Chrome session). Call flow_setup_help for the full "
        "explanation."
    )


class Browser:
    """A Playwright connection to Chrome (dedicated Flow profile, or the user's own Chrome in 'existing' mode)."""

    def __init__(self, auto_start: bool = True, endpoint: str | None = None, scoped: bool = False,
                 mark: str = "flow-cli"):
        """endpoint: connect here instead of discovering Chrome (the daemon passes its tab relay).
        scoped: the endpoint shows only the tool's own tab (no browser-wide settings needed)."""
        self.auto_start = auto_start
        self.endpoint = endpoint
        self.scoped = scoped
        self.mark = mark  # window.name of our own tab (dedicated mode: one per slot)
        self._pw = None
        self._browser = None
        self._page = None

    def connect(self):
        if self._browser is not None and self._browser.is_connected():
            return self
        self.mode = browser_mode()
        if self.endpoint:
            target = self.endpoint
        elif self.mode == "existing":
            raise FlowError("In existing-Chrome mode the tool connects only through its Flow-tab relay "
                            "(the flow daemon); direct whole-browser connections are disabled.")
        else:
            if not cdp_alive():
                if not self.auto_start:
                    raise FlowError("Flow Chrome is not running. Run: cli-anything-flow browser start")
                start_browser()
            ensure_window()
            target = cdp_endpoint()
        from playwright.sync_api import sync_playwright
        if self._pw is None:
            self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(target, timeout=60000)
        except Exception as e:
            raise FlowError(f"could not attach to Chrome ({self.mode} mode): {str(e).splitlines()[0]}. "
                            "If Chrome showed an Allow prompt, click Allow and retry.")
        self._page = None
        if not self.scoped:
            self.release_downloads()
        return self

    def release_downloads(self):
        """Playwright's CDP attach redirects EVERY download in the browser to its temp folder (random names,
        no extension). Give the user's Chrome its normal download behaviour back; our own tab opts in per
        download (see flow_ops.download)."""
        try:
            s = self._browser.new_browser_cdp_session()
            s.send("Browser.setDownloadBehavior", {"behavior": "default", "eventsEnabled": True})
            s.detach()
        except Exception:
            pass

    @property
    def context(self):
        self.connect()
        ctxs = self._browser.contexts
        return ctxs[0] if ctxs else self._browser.new_context()

    def page(self):
        """The Flow tab (reused across calls), created if needed."""
        self.connect()
        if self._page is not None and not self._page.is_closed():
            return self._page
        if self.scoped:  # the relay shows exactly one tab: the tool's own
            pages = self.context.pages
            self._page = pages[0] if pages else self.context.new_page()
            if "flow.google.com" not in self._page.url:
                self._page.goto(FLOW_URL, wait_until="domcontentloaded")
            try:  # follow the user's system light/dark setting instead of Playwright's forced "light"
                self._page.emulate_media(color_scheme="null", reduced_motion="null", forced_colors="null")
            except Exception:
                pass
            self._page.set_default_timeout(30000)
            return self._page
        # Our own tab, marked with window.name, so the user's tabs are never touched.
        for p in self.context.pages:
            try:
                if "flow.google.com" in p.url and p.evaluate("window.name") == self.mark:
                    self._page = p
                    break
            except Exception:
                continue
        else:
            self._page = self.context.new_page()
            self._page.goto(FLOW_URL, wait_until="domcontentloaded")
            self._page.evaluate("n => { window.name = n; }", self.mark)
        self._page.set_default_timeout(30000)
        return self._page

    def close(self):
        """Disconnect only. The Chrome window (and its sign-in) stays open."""
        try:
            if self._pw is not None:
                self._pw.stop()
        finally:
            self._pw = self._browser = self._page = None


@contextmanager
def flow_browser(auto_start: bool = True):
    b = Browser(auto_start=auto_start)
    try:
        yield b.connect()
    finally:
        b.close()
