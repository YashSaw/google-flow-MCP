"""Operations on the real Flow page: sign-in check, projects, media tiles, generation, download.

Selectors use Flow's own Angular element names (flow-prompt-box, flow-grid-tile-container, ...) and
aria-labels, which are far steadier than CSS classes. Every wait is bounded and fails with a clear message.
"""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from pathlib import Path

from cli_anything.flow.core import options as O
from cli_anything.flow.utils.flow_backend import FLOW_URL, FlowError, HumanCheck, NotSignedIn
from cli_anything.flow.utils.proc import try_lock

PROMPT_BOX = "flow-prompt-box"
EDITOR = "flow-prompt-box .ProseMirror"
OVERLAY = ".cdk-overlay-container"
TILE = "flow-grid-tile-container"

# JS that reads every tile in one round trip (fast; no screenshots).
_TILES_JS = r"""
() => [...document.querySelectorAll('flow-grid-tile-container')].map((t, i) => {
  const img = t.querySelector('img');
  const vid = t.querySelector('video');
  const kind = t.querySelector('flow-video-tile') ? 'video' : (t.querySelector('flow-image-tile') ? 'image' : 'unknown');
  const prompt = (t.querySelector('flow-expandable-prompt')?.innerText || '').trim();
  const info = (t.querySelector('flow-batch-info')?.innerText || '').trim();
  const src = vid?.currentSrc || vid?.src || '';
  const thumb = img?.currentSrc || img?.src || '';
  return {
    index: i,
    name: t.getAttribute('aria-label') || '',
    kind,
    prompt,
    info: info.replace(/\s+/g, ' ').slice(0, 300),
    text: (t.innerText || '').replace(/\s+/g, ' ').slice(0, 300),
    thumbnail: thumb.startsWith('data:') ? '' : thumb,
    video_src: src.startsWith('blob:') ? '' : src,
    has_media: !!((img && img.complete && img.naturalWidth > 0) || (vid && vid.readyState > 0)),
  };
})
"""


# ---------------------------------------------------------------- basics

def _overlay(page):
    return page.locator(OVERLAY)


def _esc(page, n: int = 1):
    for _ in range(n):
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)


def check_human_check(page) -> None:
    """Stop if Google shows a visible human check (we never try to solve one)."""
    frames = page.locator('iframe[src*="recaptcha"][src*="bframe"]')
    for i in range(frames.count()):
        if frames.nth(i).is_visible():
            raise HumanCheck(
                "Flow is showing a human check (reCAPTCHA). Solve it yourself in the Flow Chrome window, "
                "then run the command again."
            )


def signed_in_state(page) -> dict:
    url = page.url
    if "accounts.google.com" in url:
        return {"signed_in": False, "reason": "Google sign-in page is showing", "url": url}
    if url.rstrip("/").endswith("/about") or page.get_by_role("button", name="Create with Google Flow").count():
        return {"signed_in": False, "reason": "Flow landing page (signed out)", "url": url}
    return {"signed_in": True, "url": url}


def ensure_signed_in(page) -> None:
    st = signed_in_state(page)
    if not st["signed_in"]:
        raise NotSignedIn(
            f"Not signed in to Flow ({st['reason']}). In the Flow Chrome window "
            "(cli-anything-flow browser start), sign in to Google once, then retry."
        )


# Buttons that only close a tour or announcement. Never "Accept"/"Agree"/"Continue": those are the user's to click.
_SKIP_LABELS = ("Skip", "Skip tour", "Got it", "Not now", "Maybe later", "No thanks", "Dismiss", "Close")
_HOME_READY = 'a[href*="/project/"], flow-home-page, button:has-text("Create with Google Flow")'


def dismiss_popups(page) -> list[str]:
    """Close Flow's walkthroughs and what's-new boxes ("1 / 3 Welcome to the new Flow homepage ... Next Skip")."""
    closed = []
    for _ in range(4):
        label = page.evaluate(
            """(labels) => {
                 const boxes = [...document.querySelectorAll('[role=dialog],[role=alertdialog],flow-home-walkthrough,[class*=walkthrough]')]
                   .filter(d => d.getClientRects().length || d.querySelector('button')?.getClientRects().length);
                 for (const want of labels) for (const box of boxes) for (const b of box.querySelectorAll('button')) {
                   const names = [b.innerText, b.getAttribute('aria-label')].map(x => (x || '').trim().toLowerCase());
                   if (b.getClientRects().length && names.includes(want.toLowerCase())) { b.click(); return want; } }
                 return null; }""", list(_SKIP_LABELS))
        if not label:
            break
        closed.append(label)
        page.wait_for_timeout(500)
    return closed


def goto_home(b) -> object:
    page = b.page()
    if not page.url.rstrip("/") == FLOW_URL.rstrip("/"):
        page.goto(FLOW_URL, wait_until="domcontentloaded")
    try:
        page.wait_for_selector(_HOME_READY, state="attached", timeout=25000)
    except Exception:
        pass
    ensure_signed_in(page)
    dismiss_popups(page)
    return page


def status(b) -> dict:
    page = b.page()
    if "flow.google.com" not in page.url:
        page.goto(FLOW_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
    st = signed_in_state(page)
    st["project_id"] = O.parse_project_id(page.url)
    st["title"] = page.title()
    return st


def inspect(b, js: str | None = None) -> dict:
    """What the tool's Flow tab shows right now (for diagnosing a step that timed out).
    js: optional expression evaluated in the tab (debugging only)."""
    page = b.page()
    if js:
        return {"js": page.evaluate(js)}
    return page.evaluate(
        """() => { const tags = {}; document.querySelectorAll('*').forEach(e => { const n = e.tagName.toLowerCase();
                     if (n.startsWith('flow-')) tags[n] = (tags[n] || 0) + 1; });
                   const pb = document.querySelector('flow-prompt-box'); const r = pb && pb.getBoundingClientRect();
                   return { url: location.href, title: document.title, visibility: document.visibilityState,
                     prompt_box: pb ? [Math.round(r.width), Math.round(r.height)] : null,
                     dialogs: [...document.querySelectorAll('[role=dialog],[role=alertdialog]')].map(d => (d.innerText || '').replace(/\\s+/g, ' ').slice(0, 200)),
                     overlay: (document.querySelector('.cdk-overlay-container')?.innerText || '').replace(/\\s+/g, ' ').slice(0, 300),
                     prompt_box_text: pb ? pb.innerText.replace(/\\s+/g, ' ').slice(0, 300) : null,
                     prompt_box_media: pb ? [...pb.querySelectorAll('img,video,canvas,[style*="background-image"]')].map(e => e.tagName + ':' + (e.complete === undefined ? '' : e.complete) + ':' + (e.naturalWidth || '') + ':' + (e.getAttribute('src') || '').slice(0, 40)) : null,
                     prompt_box_tags: pb ? [...new Set([...pb.querySelectorAll('*')].filter(e => e.tagName.includes('-') && !e.tagName.startsWith('MAT')).map(e => e.tagName.toLowerCase()))] : null,
                     flow_tags: Object.keys(tags) }; }""")


# ---------------------------------------------------------------- projects

def list_projects(b, limit: int = 50) -> list[dict]:
    page = goto_home(b)
    deadline = time.time() + 20
    while not page.locator('a[href*="/project/"]').count():
        if time.time() > deadline:
            return []  # an account with no projects yet
        dismiss_popups(page)
        page.wait_for_timeout(500)
    rows = page.evaluate(
        """() => [...document.querySelectorAll('a[href*="/project/"]')].map(a => ({
              href: a.getAttribute('href'),
              title: (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim()
           }))"""
    )
    out, seen = [], set()
    for r in rows:
        pid = O.parse_project_id(r["href"])
        if pid and pid not in seen:
            seen.add(pid)
            title = r["title"].removeprefix("Open project:").strip()
            out.append({"id": pid, "title": title, "url": f"{FLOW_URL}project/{pid}"})
    return out[:limit]


def open_project(b, project_id: str) -> dict:
    pid = O.parse_project_id(project_id)
    if not pid:
        raise FlowError(f"not a Flow project id or link: {project_id!r}")
    page = b.page()
    if O.parse_project_id(page.url) != pid:
        page.goto(f"{FLOW_URL}project/{pid}", wait_until="domcontentloaded")
    ensure_signed_in(page)
    try:
        page.wait_for_selector(PROMPT_BOX, timeout=30000)
        dismiss_popups(page)
    except Exception:
        raise FlowError(f"project {pid} did not load (no prompt box). Check the id, or open it in Flow.")
    return {"id": pid, "title": page.title().replace("Google Flow - ", ""), "url": page.url}


def new_project(b) -> dict:
    page = goto_home(b)
    btn = page.get_by_text(re.compile(r"^\s*(add\s*)?(new|create|start a new) project\s*$", re.I)).or_(
        page.locator('button[aria-label*="new project" i], a[aria-label*="new project" i]'))
    deadline = time.time() + 30  # the page draws its buttons after it loads
    while True:
        dismiss_popups(page)
        shown = [btn.nth(i) for i in range(btn.count()) if btn.nth(i).is_visible()]
        if shown:
            break
        if time.time() > deadline:
            raise FlowError("could not find Flow's 'New project' button on the home page within 30 s "
                            "(Flow may have changed its page again: run `inspect`)")
        page.wait_for_timeout(500)
    shown[0].click()
    page.wait_for_url("**/project/**", timeout=30000)
    pid = O.parse_project_id(page.url)
    # A new project can open on a first-run walkthrough over the chat page; load the project page itself.
    try:
        page.wait_for_selector(PROMPT_BOX, state="attached", timeout=15000)
    except Exception:
        pass
    dismiss_popups(page)
    _esc(page, 2)
    if not page.locator(PROMPT_BOX).count() or "/chat/" in page.url:
        page.goto(f"{FLOW_URL}project/{pid}", wait_until="domcontentloaded")
        page.wait_for_selector(PROMPT_BOX, state="attached", timeout=30000)
    return {"id": pid, "title": page.title().replace("Google Flow - ", ""), "url": page.url}


def rename_project(b, project_id: str, title: str) -> dict:
    open_project(b, project_id)
    page = b.page()
    field = page.locator('input[aria-label="Editable text"]').first
    field.click()
    field.fill(title)
    field.press("Enter")
    page.wait_for_timeout(800)
    return {"id": O.parse_project_id(page.url), "title": title}


# ---------------------------------------------------------------- media

_SCROLLER_JS = r"""
() => { let sc = document.querySelector('flow-grid-tile-container');
        while (sc && !(sc.scrollHeight > sc.clientHeight + 10 && /auto|scroll/.test(getComputedStyle(sc).overflowY))) sc = sc.parentElement;
        return sc; }
"""


def _tile_key(t: dict) -> str:
    return t.get("thumbnail") or t.get("video_src") or f"{t['name']}|{t['prompt'][:60]}"


def _scan_tiles(page, stop_key: str | None = None, max_steps: int = 400) -> list[dict]:
    """Flow's grid is virtual (only on-screen tiles exist). Scroll top->bottom collecting every tile,
    ordered by position (newest first). Stops early once `stop_key` is seen (and leaves it on screen)."""
    page.evaluate(f"({_SCROLLER_JS})()?.scrollTo(0, 0)")
    page.wait_for_timeout(400)
    seen: dict[str, dict] = {}
    last_top = -1
    for _ in range(max_steps):
        rows = page.evaluate(
            """() => { const sc = (""" + _SCROLLER_JS + """)(); const top = sc ? sc.scrollTop : 0;
                       const pos = [...document.querySelectorAll('flow-grid-tile-container')].map(t => {
                         const r = t.getBoundingClientRect(); return [r.top + top, r.left]; });
                       return {top, bottom: sc ? sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 5 : true,
                               step: sc ? sc.clientHeight * 0.8 : 0, pos}; }""")
        tiles = page.evaluate(_TILES_JS)
        for t, (y, x) in zip(tiles, rows["pos"]):
            t.update(O.classify_tile(t["text"], t["has_media"]))
            k = _tile_key(t)
            if k not in seen:
                t["_y"], t["_x"] = y, x
                seen[k] = t
            if stop_key and k == stop_key:
                break
        else:
            if rows["bottom"] or rows["top"] == last_top:
                break
            last_top = rows["top"]
            page.evaluate(f"(() => {{ const sc = ({_SCROLLER_JS})(); if (sc) sc.scrollTop += {rows['step']}; }})()")
            page.wait_for_timeout(500)
            continue
        break  # found stop_key
    out = sorted(seen.values(), key=lambda t: (round(t["_y"]), t["_x"]))
    for i, t in enumerate(out):
        t["index"] = i
        t["key"] = _tile_key(t)
        t.pop("_y", None)
        t.pop("_x", None)
    return out


def list_media(b, project_id: str | None = None, limit: int | None = None) -> list[dict]:
    """Every tile in the project (scrolls the virtual grid), newest first, with a stable `key`."""
    if project_id:
        open_project(b, project_id)
    page = b.page()
    try:
        page.wait_for_selector(TILE, state="attached", timeout=8000)
    except Exception:
        return []
    tiles = _scan_tiles(page)
    page.evaluate(f"({_SCROLLER_JS})()?.scrollTo(0, 0)")
    return tiles[:limit] if limit else tiles


def _tile(page, index: int | None = None, key: str | None = None):
    """Scroll the virtual grid until the tile (#index in list_media order, or its key) is on screen."""
    if key is None:
        tiles = _scan_tiles(page)
        if index is None or index >= len(tiles):
            raise FlowError(f"no media tile #{index} (project has {len(tiles)})")
        key = tiles[index]["key"]
    for attempt in range(3):  # the grid redraws while it scrolls, so a tile can slip away: look again
        _scan_tiles(page, stop_key=key)
        page.wait_for_timeout(300 * attempt)
        if key.startswith("http"):
            # Locate by the tile's own media URL: the virtual grid recycles slots, so a position (nth) can
            # point at a different item after any scroll.
            loc = page.locator(TILE).filter(has=page.locator(f'img[src="{key}"], video[src="{key}"]'))
            if loc.count():
                return loc.first
        for i, t in enumerate(page.evaluate(_TILES_JS)):
            if _tile_key(t) == key:
                return page.locator(TILE).nth(i)
    raise FlowError(f"could not bring tile #{index} on screen")


def _unique(path: Path) -> Path:
    """Never overwrite: Flow often gives several results the same name."""
    if not path.exists():
        return path
    for n in range(2, 1000):
        cand = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not cand.exists():
            return cand
    raise FlowError(f"too many files named like {path.name}")


@contextmanager
def _saving_to(page, cdp, folder: Path):
    """Point Chrome's downloads at `folder` until our download has begun.

    Chrome keeps this setting per PROFILE, not per tab: two tabs setting it at once would swap files. So only
    one download starts at a time (across chats and copies of the tool), and the setting is put back right away."""
    lock_path = Path.home() / ".flow-cli" / "download.lock"
    deadline = time.time() + 900
    while (lock := try_lock(lock_path)) is None:
        if time.time() > deadline:
            raise FlowError("other downloads kept Flow busy for 15 minutes; try again")
        page.wait_for_timeout(100)
    try:
        cdp.send("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(folder)})
        yield
    finally:
        try:
            cdp.send("Page.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            pass
        lock.close()


def download(b, index: int | None = None, out_path: str | Path = ".", quality: str | None = None,
             project_id: str | None = None, key: str | None = None) -> dict:
    """Download tile #index (0 = newest) through Flow's own Download button.

    Chrome is told where to save only for the moment our download starts (see _saving_to). The file lands in a private temp folder and is then moved to out_path."""
    import shutil
    import tempfile
    if project_id:
        open_project(b, project_id)
    page = b.page()
    # Hold the tile element itself: on hover Flow swaps the tile's picture for a playing video, so a
    # locator that finds the tile by its picture would lose it mid-step.
    t = _tile(page, index, key).element_handle(timeout=10000)
    t.evaluate("el => el.scrollIntoView({block: 'center'})")  # keep it clear of the floating prompt box
    page.wait_for_timeout(300)
    try:
        t.hover(timeout=5000)
    except Exception:
        pass  # covered; the Download button is still clickable directly below
    btn = t.query_selector('button[aria-label="Download"]')
    if btn is None:
        raise FlowError(f"tile #{index} has no Download button (is it still generating?)")
    out_path = Path(out_path).expanduser()
    tmp = Path(tempfile.mkdtemp(prefix="flow-dl-"))
    begun: list[dict] = []  # Chrome tells only OUR tab about downloads OUR tab starts
    cdp = page.context.new_cdp_session(page)
    cdp.on("Page.downloadWillBegin", lambda e: begun.append(e))
    cdp.send("Page.enable")
    got = None
    try:
        with _saving_to(page, cdp, tmp):
            try:
                btn.click(timeout=3000)
            except Exception:  # hidden until hover, or covered by the prompt box: click it directly
                btn.dispatch_event("click")
            page.wait_for_timeout(700)
            items = _overlay(page).locator('[role="menuitem"]')
            if not begun and items.count():  # some media open a size menu first
                pick = None
                if quality:
                    m = items.filter(has_text=quality)
                    pick = m.first if m.count() else None
                (pick or items.first).click()
            deadline = time.time() + 180
            while time.time() < deadline and not (begun and any(tmp.iterdir())):
                page.wait_for_timeout(100)
        while begun and time.time() < deadline:
            files = list(tmp.iterdir())
            done = [f for f in files if not f.name.endswith(".crdownload") and f.stat().st_size > 0]
            if done and len(done) == len(files):
                want = begun[0].get("suggestedFilename")
                got = next((f for f in done if f.name == want), done[0] if len(done) == 1 else None)
                break
            page.wait_for_timeout(200)
        if not got:
            raise FlowError(f"download of {f'tile #{index}' if index is not None else 'the result'} did not arrive within 180 s")
        for f in tmp.iterdir():  # something the user downloaded in that same moment: give it back to them
            if f != got:
                shutil.move(str(f), _unique(Path.home() / "Downloads" / f.name))
    finally:
        try:
            cdp.detach()
        except Exception:
            pass
    if out_path.is_dir() or not out_path.suffix:
        out_path.mkdir(parents=True, exist_ok=True)
        out_path = out_path / got.name
    elif got.suffix and got.suffix.lower() != out_path.suffix.lower():
        out_path = out_path.with_suffix(got.suffix)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path = _unique(out_path)
    shutil.move(str(got), out_path)
    shutil.rmtree(tmp, ignore_errors=True)
    size = out_path.stat().st_size
    if size == 0:
        raise FlowError(f"download of tile #{index} produced an empty file")
    return {"index": index, "path": str(out_path), "bytes": size, "suggested": got.name}


# ---------------------------------------------------------------- generation

def _clear_prompt_box(page) -> None:
    _esc(page, 2)
    # Attached images (ingredients / start-end frames) survive "Remove command": remove each chip.
    for _ in range(10):
        chips = page.locator(f"{PROMPT_BOX} flow-image-ingredient-chip")
        if not chips.count():
            break
        chip = chips.first
        chip.hover()
        x = chip.locator("mat-icon").filter(has_text="cancel")
        try:
            (x.first if x.count() else chip).click(timeout=4000)
        except Exception:
            chip.locator("button").first.dispatch_event("click")
        page.wait_for_timeout(400)
        _esc(page)
    rm = page.locator(f'{PROMPT_BOX} button[aria-label="Remove command"]')
    if rm.count():
        rm.first.click()
        page.wait_for_timeout(300)
    ed = page.locator(EDITOR).first
    ed.click()
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")


def clear_prompt_box(b, project_id: str | None = None) -> dict:
    if project_id:
        open_project(b, project_id)
    _clear_prompt_box(b.page())
    return {"cleared": True}


def _choose_command(page, kind: str) -> None:
    """Pick image / video (ingredients) / animate (frames).

    Flow (Dec 23 2026) dropped the "/" command menu: the mode now lives in the settings panel
    (Image | Video toggle, then Frames | Ingredients for video). Fall back to the old "/" menu
    only if the panel has no such toggle."""
    ov = _open_settings(page)
    mode = ov.locator('[role="radio"]').filter(has_text="Image")
    if mode.count():
        _set_radio(ov, "Image" if kind == "image" else "Video", "mode")
        page.wait_for_timeout(500)
        if kind != "image":
            _set_radio(_overlay(page), "Frames" if kind == "animate" else "Ingredients", "video input")
            page.wait_for_timeout(400)
        _esc(page)
        page.wait_for_timeout(300)
        return
    _esc(page)
    _choose_command_slash(page, kind)


def _choose_command_slash(page, kind: str) -> None:
    cmd = O.COMMANDS[kind]
    ed = page.locator(EDITOR).first
    ed.click()
    page.keyboard.type("/")
    opt = _overlay(page).get_by_text(cmd, exact=True)
    opt.first.wait_for(state="visible", timeout=8000)
    opt.first.click()
    chip = page.locator("flow-direct-command-chip")
    chip.wait_for(state="visible", timeout=8000)


def _open_settings(page):
    page.locator(f'{PROMPT_BOX} button[aria-label="Settings trigger"]').first.click()
    page.wait_for_timeout(600)
    return _overlay(page)


def _pick_menu_item(page, label: str, what: str) -> str:
    items = _overlay(page).locator('[role="menuitem"], [role="menuitemradio"], [role="option"]')
    items.first.wait_for(state="visible", timeout=6000)
    texts = [items.nth(i).inner_text().strip() for i in range(items.count())]
    low = label.lower()
    # Exact label first, then substring (so "Veo 3.1 - Lite" doesn't grab "[Lower Priority]").
    for i, t in enumerate(texts):
        clean = t.replace("🍌", "").strip().lower()
        if clean == low or clean.split("\n")[0].strip() == low:
            items.nth(i).click()
            return t
    for i, t in enumerate(texts):
        if low in t.lower():
            items.nth(i).click()
            return t
    raise FlowError(f"{what} {label!r} not offered. Flow offers: {texts}")


def _set_radio(ov, text: str, what: str) -> None:
    r = ov.locator('[role="radio"]').filter(has_text=text)
    if not r.count():
        raise FlowError(f"{what} {text!r} not offered in this mode")
    r.first.click()


def _set_seconds(page, ov, seconds: int) -> int:
    slider = ov.locator('input[type="range"]').first
    if not slider.count():
        chip = page.locator(f'{PROMPT_BOX} button[aria-label="Settings trigger"]').first.inner_text()
        fixed = O.parse_seconds_label(chip) if chip else None
        if fixed == seconds:
            return seconds
        raise FlowError(f"this model has a fixed length ({fixed}s); leave seconds out or pass {fixed}")
    box = slider.locator("xpath=ancestor::*[3]")
    lo = O.VIDEO_SECONDS[0]
    # Flow's slider runs 0..12 for 3..15 s. Set it like a person dragging: value + input/change events.
    for idx in (seconds - lo, seconds - lo - 1, seconds - lo + 1):
        slider.evaluate(
            """(el, v) => { const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                            set.call(el, String(v));
                            el.dispatchEvent(new Event('input', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true})); }""", idx)
        page.wait_for_timeout(250)
        if O.parse_seconds_label(box.inner_text()) == seconds:
            break
    cur = O.parse_seconds_label(box.inner_text())
    if cur != seconds:
        raise FlowError(f"could not set length to {seconds}s (slider shows {cur}s)")
    return cur


def apply_settings(page, kind: str, model=None, aspect=None, resolution=None, seconds=None, outputs=None) -> dict:
    ov = _open_settings(page)
    if model:
        ov.locator('button[aria-label="Select model family"]').first.click()
        page.wait_for_timeout(400)
        _pick_menu_item(page, model, "model")
        page.wait_for_timeout(400)
        if not ov.locator('button[aria-label="Select model family"]').count():
            ov = _open_settings(page)
    if aspect:
        if kind == "image":
            ov.locator('button[aria-label^="Aspect ratio"]').first.click()
            page.wait_for_timeout(400)
            _pick_menu_item(page, aspect, "aspect")
            page.wait_for_timeout(300)
            if not ov.locator('button[aria-label="Select model family"]').count():
                ov = _open_settings(page)
        else:
            _set_radio(ov, aspect, "aspect")
    if resolution:
        _set_radio(ov, resolution, "resolution")
    if seconds:
        _set_seconds(page, ov, seconds)
    if outputs:
        _set_radio(ov, f"x{outputs}", "outputs")
    page.wait_for_timeout(300)
    text = ov.inner_text()
    _esc(page)
    chip = page.locator(f'{PROMPT_BOX} button[aria-label="Settings trigger"]').first.inner_text()
    return {"credits": O.parse_credits(text), "summary": " ".join(chip.replace("arrow_drop_down", "").split())}


def _asset_button(page, name: str):
    ov = _overlay(page)
    search = ov.locator('input[aria-label="Search assets"]')
    if search.count() and search.first.is_visible():
        search.first.fill(name)
        page.wait_for_timeout(700)
    return ov.locator("button").filter(has_text=name)


def _pick_asset(page, opener, name: str, timeout_s: float = 0) -> bool:
    """Open the picker and click the asset called `name`. Retries up to timeout_s (upload still processing)."""
    deadline = time.time() + timeout_s
    while True:
        opener()
        hit = _asset_button(page, name)
        if hit.count():
            hit.first.click()
            page.wait_for_timeout(600)
            return True
        _esc(page)
        if time.time() >= deadline:
            return False
        page.wait_for_timeout(2000)


def _media_count(page) -> int:
    return page.locator(TILE).count()


def add_ingredient(page, kind: str, path: str | None = None, asset: str | None = None, slot: str | None = None) -> None:
    """Attach a still to the prompt: a project asset by name, or a local file (uploaded once, then picked).

    In Flow (Dec 2026) 'Upload media' only adds the file to the project; it must then be picked from
    the same menu. The uploaded name carries a
    fingerprint of the picture: the same picture is reused, an edited one with the same file name is not."""
    if slot:  # /animate: "Start" or "End" frame slot
        def opener():
            btn = page.locator(f"{PROMPT_BOX} flow-ingredient-bar .frame-trigger button").filter(has_text=slot).first
            if not btn.count():
                raise FlowError(f"the {slot} frame slot is already filled or missing")
            try:
                btn.click(timeout=5000)
            except Exception:  # a tooltip/chip can sit over the slot: click it the way a script would
                btn.dispatch_event("click")
            page.wait_for_timeout(600)
    else:
        def opener():
            page.locator(f'{PROMPT_BOX} button[aria-label="Add ingredients to the prompt box"]').first.click()
            page.wait_for_timeout(600)

    if asset:
        if not _pick_asset(page, opener, asset):
            raise FlowError(f"no asset named {asset!r} in this project's media")
        _esc(page)
        return

    p = Path(path).expanduser()
    if not p.exists():
        raise FlowError(f"file not found: {p}")
    name = O.upload_name(p)
    if _pick_asset(page, opener, name):  # this very picture was uploaded earlier
        _esc(page)
        return
    opener()
    up = _overlay(page).locator("button").filter(has_text="Upload media").first
    up.wait_for(state="visible", timeout=8000)
    with page.expect_file_chooser(timeout=10000) as fc:
        up.click()
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="flow-up-"))
    shutil.copyfile(p, tmp / name)
    fc.value.set_files(str(tmp / name))
    page.wait_for_timeout(1500)
    _esc(page)
    # Wait until Flow has finished processing the upload (its tile shows the image), or picking it is a no-op.
    deadline = time.time() + 120
    while time.time() < deadline:
        ready = page.evaluate(
            """(name) => [...document.querySelectorAll('flow-grid-tile-container')].some(t =>
                   (t.getAttribute('aria-label') || '') === name &&
                   [...t.querySelectorAll('img')].some(i => i.complete && i.naturalWidth > 0) &&
                   !/\\d+%|uploading|processing/i.test(t.innerText || ''))""", name)
        if ready:
            break
        page.wait_for_timeout(1000)
    page.wait_for_timeout(1500)
    picked = _pick_asset(page, opener, name, timeout_s=90)
    shutil.rmtree(tmp, ignore_errors=True)
    if not picked:
        raise FlowError(f"uploaded {p.name} but it never appeared in Flow's media picker")
    _esc(page)


def _wait_ingredients(page, expected: int, timeout_s: float = 30) -> None:
    """Wait until `expected` image chips with loaded thumbnails sit in the prompt box."""
    deadline = time.time() + timeout_s
    n = 0
    while time.time() < deadline:
        n = page.evaluate(
            """() => [...document.querySelectorAll('flow-prompt-box flow-image-ingredient-chip img')]
                       .filter(i => i.complete && i.naturalWidth > 0).length""")
        if n >= expected:
            return
        page.wait_for_timeout(500)
    raise FlowError(f"only {n} of {expected} images got attached to the prompt")


def _new_tiles(page, before_keys: list[str]) -> list[dict]:
    tiles = page.evaluate(_TILES_JS)
    for t in tiles:
        t.update(O.classify_tile(t["text"], t["has_media"]))
    return tiles


def generate(
    b,
    kind: str,
    prompt: str,
    project_id: str | None = None,
    model: str | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    seconds: int | None = None,
    outputs: int | None = None,
    ingredients: list[str] | None = None,
    assets: list[str] | None = None,
    start_frame: str | None = None,
    end_frame: str | None = None,
    max_credits: int | None = None,
    wait: bool = True,
    timeout_s: float = 1200,
    download_dir: str | None = None,
    dry_run: bool = False,
    progress=None,
) -> dict:
    """Fill Flow's prompt box with a direct command (/image, /video, /animate) and generate."""
    if kind not in O.COMMANDS:
        raise FlowError(f"kind must be one of {list(O.COMMANDS)}")
    if not prompt or not prompt.strip():
        raise FlowError("prompt is empty")
    model = O.resolve_model("image" if kind == "image" else "video", model)
    aspect = O.validate_aspect("image" if kind == "image" else "video", aspect)
    if kind == "image" and (resolution or seconds):
        raise FlowError("resolution/seconds apply to video only")
    resolution = O.validate_resolution(resolution)
    seconds = O.validate_seconds(seconds)
    outputs = O.validate_outputs(outputs)
    if kind != "animate" and (start_frame or end_frame):
        raise FlowError("start/end frames need kind 'animate' (or pass the still as an ingredient to 'video')")

    say = progress or (lambda m: None)
    if project_id:
        open_project(b, project_id)
    page = b.page()
    ensure_signed_in(page)
    if not page.locator(PROMPT_BOX).count():
        raise FlowError("no project is open: pass a project id (or run `project open`)")

    say(f"preparing {O.COMMANDS[kind]}")
    _clear_prompt_box(page)
    _choose_command(page, kind)

    n_frames = 0
    if kind == "animate":
        for slot, f in (("Start", start_frame), ("End", end_frame)):
            if f:
                say(f"uploading {slot.lower()} frame")
                if Path(f).expanduser().exists():
                    add_ingredient(page, kind, path=f, slot=slot)
                else:
                    add_ingredient(page, kind, asset=f, slot=slot)
                n_frames += 1
    for f in ingredients or []:
        say(f"uploading ingredient {Path(f).name}")
        before_chips = page.locator(f"{PROMPT_BOX} flow-image-ingredient-chip").count()
        add_ingredient(page, kind, path=f)
        page.wait_for_timeout(800)
        if page.locator(f"{PROMPT_BOX} flow-image-ingredient-chip").count() <= before_chips:
            add_ingredient(page, kind, path=f)  # now already in the project: picked, not re-uploaded
        n_frames += 1
    for a in assets or []:
        say(f"adding asset {a}")
        add_ingredient(page, kind, asset=a)
        n_frames += 1
    if n_frames:
        _wait_ingredients(page, n_frames, timeout_s=30)

    settings = apply_settings(page, kind, model, aspect, resolution, seconds, outputs)
    O.check_credit_cap(settings["credits"], max_credits)

    ed = page.locator(EDITOR).first
    ed.click()
    page.keyboard.press("End")
    page.keyboard.insert_text(prompt.strip())

    result = {"kind": kind, "prompt": prompt.strip(), "settings": settings, "project_id": O.parse_project_id(page.url)}
    if dry_run:
        result["status"] = "dry_run (prompt box filled, nothing generated)"
        return result

    page.evaluate(f"({_SCROLLER_JS})()?.scrollTo(0, 0)")
    before = [_tile_key(t) for t in page.evaluate(_TILES_JS)]
    check_human_check(page)
    gen = page.locator(f'{PROMPT_BOX} button[aria-label="Start generation"]').first
    if gen.is_disabled():
        raise FlowError("Flow's generate button is disabled (empty prompt, missing frame, or out of credits)")
    gen.click()
    say("submitted")
    page.wait_for_timeout(1500)
    check_human_check(page)
    # The agent mode may ask to confirm; direct commands normally don't. Accept only a plain confirm.
    confirm = _overlay(page).get_by_role("button", name="Generate")
    if confirm.count() and confirm.first.is_visible():
        confirm.first.click()

    result["status"] = "submitted"
    if not wait:
        return result

    expected = outputs or 1
    deadline = time.time() + timeout_s
    new: list[dict] = []
    last = ""
    while time.time() < deadline:
        check_human_check(page)
        tiles = _new_tiles(page, before)
        new = [t for t in tiles if _tile_key(t) not in before]
        states = [t["state"] for t in new]
        line = f"{len(new)}/{expected} tiles: " + ", ".join(
            f"{t['state']}{'' if t['progress'] is None else ' ' + str(t['progress']) + '%'}" for t in new)
        if line != last:
            say(line)
            last = line
        if len(new) >= expected and all(s in ("done", "failed") for s in states):
            break
        page.wait_for_timeout(3000)
    else:
        result["status"] = "timeout"
        result["outputs"] = new
        return result

    result["outputs"] = new
    ok = [t for t in new if t["state"] == "done"]
    result["status"] = "done" if len(ok) == len(new) else ("partial" if ok else "failed")
    if download_dir and ok:
        result["downloads"] = []
        for t in ok:  # keep Flow's own file names (they carry a unique id)
            result["downloads"].append(download(b, out_path=Path(download_dir), key=_tile_key(t)))
    return result
