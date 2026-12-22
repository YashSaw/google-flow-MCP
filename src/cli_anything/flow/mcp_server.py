"""flow-mcp: MCP server exposing Google Flow to Claude (stdio).

Every call goes to the shared flow daemon (daemon.py), so many chats can work at once over one Chrome
connection. Tools return JSON-able dicts; errors come back as {"error": ...}.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import traceback

try:
    from mcp.server.mcpserver import MCPServer as FastMCP  # mcp 2.x
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

from cli_anything.flow import daemon as D
from cli_anything.flow.onboarding import SETUP_HELP, SHORT_HINT
from cli_anything.flow.core import options as O
from cli_anything.flow.core import session as S
from cli_anything.flow.utils import flow_backend as BK

mcp = FastMCP(
    "google-flow",
    instructions=(
        "FIRST USE IN A CHAT: call flow_status. If it is not connected, or the user seems new to this tool, "
        "call flow_setup_help and explain it briefly in your own words (how to tick Chrome's remote-debugging "
        "switch, that Chrome asks to Allow once per Chrome session, and that the tool is locked to Google Flow "
        "and never touches their other tabs). "
        "HARD RULE: this server is for Google Flow (https://flow.google.com) ONLY. It cannot open or act on "
        "any other website or any of the user's other tabs, and must never be used for anything else. "
        "Drives Google Flow in its own Chrome tab (the user's Chrome, or a dedicated Flow profile). "
        "Start with flow_status. If not signed in, call flow_browser_start and ask the user to sign in "
        "to Google in that window themselves (never type credentials). Generation spends the user's Flow "
        "credits: each generate tool reports the credit cost; use max_credits to cap it, dry_run to check "
        "settings first. If a tool reports a human check, ask the user to solve it in the window. "
        "Downloads: the tool's own Flow tab saves only into the folder you pass (out_dir / download_dir); "
        "the user's other Chrome tabs are not affected. Always pass the folder where the files belong."
    ),
)

# Several calls of one chat may run side by side; the daemon keeps calls on the same project in order.
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=10, thread_name_prefix="flow-mcp")
_current: dict = {"id": None, "title": None}  # THIS chat's project (never another chat's)


async def _run(fn, *a, **kw):
    loop = asyncio.get_running_loop()

    def job():
        try:
            return fn(*a, **kw)
        except (BK.FlowError, ValueError) as e:
            out = {"error": str(e), "type": type(e).__name__}
            if any(w in str(e) for w in ("not accepting", "attach to Chrome", "Allow", "signed in")):
                out["setup_hint"] = SHORT_HINT
            return out
        except Exception as e:  # unexpected: give the agent enough to report
            return {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc(limit=3)}

    return await loop.run_in_executor(_pool, job)


def _project_default(pid):
    pid = pid or _current["id"]
    if not pid:
        raise BK.FlowError("no project given and this chat hasn't opened one yet. Pass project=<id or link>, or call "
                           "flow_open_project / flow_new_project first.")
    return pid


def _remember(pid, title=None, **hist):
    if pid:
        if pid != _current["id"] or title:
            _current.update(id=pid, title=title)

    def change(s):
        if pid:
            S.set_project(s, pid, title or _current["title"])
        if hist:
            S.record(s, **hist)
    S.update(change)


@mcp.tool()
async def flow_setup_help() -> dict:
    """Plain-language setup and safety guide for the user: what this tool does, how to turn on Chrome's
    remote-debugging switch, the once-per-Chrome-session Allow click, and the Google-Flow-only lock.
    Show it (in your own words) the first time the user uses Flow, or whenever a connection fails."""
    return {"guide": SETUP_HELP}


@mcp.tool()
async def flow_status() -> dict:
    """Is the Flow Chrome running, is it signed in, which project is open/current."""
    def go():
        mode = BK.browser_mode()
        info = {"mode": mode, "current_project": dict(_current) if _current["id"] else None}
        if mode == "dedicated" and not BK.cdp_alive():
            info["browser_running"] = False
            return info
        info["browser_running"] = True
        info.update(D.ops.status())
        info["queue"] = D.call("queue")
        return info
    r = await _run(go)
    if isinstance(r, dict) and ("error" in r or r.get("signed_in") is False):
        r["setup_hint"] = SHORT_HINT
    return r


@mcp.tool()
async def flow_use_browser(mode: str = "existing", profile: str | None = None) -> dict:
    """'existing' = the user's everyday Chrome (signed in; they must tick 'Allow remote debugging' at
    chrome://inspect/#remote-debugging themselves); 'dedicated' = separate Flow Chrome profile.
    profile (existing mode): the Chrome profile NAME to work in, exactly as Chrome shows it (e.g. 'Work');
    "" = Chrome's default. Only set it when the user asks; it is remembered. Switching profile needs no new
    Allow click; that profile must have a Chrome window open."""
    if mode not in ("existing", "dedicated"):
        return {"error": "mode must be 'existing' or 'dedicated'"}
    cfg = BK.load_config()
    restart = cfg.get("mode", "existing") != mode
    cfg["mode"] = mode
    if profile is not None:
        cfg["profile"] = profile.strip() or None
    BK.save_config(cfg)
    if restart:
        D.stop()  # the next call restarts it in the new mode
    return {"mode": mode, "profile": cfg.get("profile")}


@mcp.tool()
async def flow_browser_start() -> dict:
    """Open the dedicated Flow Chrome window. First time, the user must sign in to Google there."""
    return await _run(BK.start_browser)


@mcp.tool()
async def flow_list_projects(limit: int = 30) -> list | dict:
    """List Flow projects (id, title, url), newest first."""
    return await _run(lambda: D.ops.list_projects(limit=limit))


@mcp.tool()
async def flow_open_project(project: str) -> dict:
    """Open a project by id or flow.google.com/project/... link and make it current."""
    def go():
        r = D.ops.open_project(project_id=project)
        _remember(r["id"], r["title"])
        return r
    return await _run(go)


@mcp.tool()
async def flow_new_project(title: str | None = None) -> dict:
    """Create a new Flow project (optionally renamed) and make it current."""
    def go():
        r = D.ops.new_project()
        if title:
            r.update(D.ops.rename_project(project_id=r["id"], title=title))
        _remember(r["id"], r["title"], kind="project_new", project_id=r["id"])
        return r
    return await _run(go)


@mcp.tool()
async def flow_list_media(project: str | None = None) -> list | dict:
    """Media tiles in the project, newest first: index, kind (image/video), state (done/pending/failed), name, prompt."""
    return await _run(lambda: D.ops.list_media(project_id=_project_default(project)))


@mcp.tool()
async def flow_download(indexes: list[int], out_dir: str, quality: str | None = None, project: str | None = None) -> list | dict:
    """Download tiles by index (0 = newest) into out_dir via Flow's Download button. Returns paths and sizes."""
    def go():
        pid = _project_default(project)
        return [D.ops.download(index=i, out_path=out_dir, quality=quality, project_id=pid) for i in indexes]
    return await _run(go)


async def _gen(kind, prompt, project, **kw):
    def go():
        O.validate_generate(kind, prompt, **kw)
        r = D.ops.generate(kind=kind, prompt=prompt, project_id=_project_default(project), **kw)
        _remember(r.get("project_id"), kind=f"generate_{kind}", project_id=r.get("project_id"),
                  prompt=r["prompt"][:200], status=r.get("status"), credits=r["settings"].get("credits"),
                  downloads=[d["path"] for d in r.get("downloads", [])])
        return r
    return await _run(go)


@mcp.tool()
async def flow_generate_image(
    prompt: str,
    project: str | None = None,
    model: str | None = None,
    aspect: str | None = None,
    outputs: int | None = None,
    reference_images: list[str] | None = None,
    assets: list[str] | None = None,
    download_dir: str | None = None,
    max_credits: int | None = None,
    wait: bool = True,
    dry_run: bool = False,
) -> dict:
    """Generate image(s) with Flow's /image command.
    model: nano-banana-3 | nano-banana-2.1 | nano-banana-2-lite (or a Flow label).
    aspect: 16:9, 9:16, 1:1, 4:5, 3:4, 2:3, 3:2, 4:3, 5:4, 21:9, 4:1, 8:1, 1:4, 1:8. outputs: 1-4.
    reference_images: local image paths uploaded as ingredients. assets: existing project media names.
    download_dir: save finished images there. dry_run: fill the prompt box and report credits, don't generate."""
    return await _gen("image", prompt, project, model=model, aspect=aspect, outputs=outputs,
                      ingredients=reference_images, assets=assets, download_dir=download_dir,
                      max_credits=max_credits, wait=wait, dry_run=dry_run)


@mcp.tool()
async def flow_generate_video(
    prompt: str,
    project: str | None = None,
    model: str | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    seconds: int | None = None,
    outputs: int | None = None,
    reference_images: list[str] | None = None,
    assets: list[str] | None = None,
    download_dir: str | None = None,
    max_credits: int | None = None,
    wait: bool = True,
    timeout_s: int = 1200,
    dry_run: bool = False,
) -> dict:
    """Generate video(s) with Flow's /video command.
    model: omni-flash (Omni 1.2 Flash) | veo-3.1-lite | veo-3.1-lite-low. aspect: 16:9 or 9:16.
    resolution: 360p | 720p. seconds: 3-15. outputs: 1-4.
    reference_images: local stills uploaded as ingredients (e.g. the start still). assets: project media names.
    download_dir: save finished videos there. dry_run: fill the prompt box and report credits only."""
    return await _gen("video", prompt, project, model=model, aspect=aspect, resolution=resolution,
                      seconds=seconds, outputs=outputs, ingredients=reference_images, assets=assets,
                      download_dir=download_dir, max_credits=max_credits, wait=wait,
                      timeout_s=timeout_s, dry_run=dry_run)


@mcp.tool()
async def flow_animate(
    prompt: str,
    start_frame: str,
    end_frame: str | None = None,
    project: str | None = None,
    model: str | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    seconds: int | None = None,
    outputs: int | None = None,
    download_dir: str | None = None,
    max_credits: int | None = None,
    wait: bool = True,
    timeout_s: int = 1200,
    dry_run: bool = False,
) -> dict:
    """Animate from a start frame (and optional end frame) with Flow's /animate command.
    start_frame/end_frame: local image path, or the name of an image already in the project."""
    return await _gen("animate", prompt, project, start_frame=start_frame, end_frame=end_frame, model=model,
                      aspect=aspect, resolution=resolution, seconds=seconds, outputs=outputs,
                      download_dir=download_dir, max_credits=max_credits, wait=wait,
                      timeout_s=timeout_s, dry_run=dry_run)


@mcp.tool()
async def flow_options() -> dict:
    """Model aliases, aspect ratios, resolutions and limits."""
    return {"image_models": O.IMAGE_MODELS, "video_models": O.VIDEO_MODELS, "image_aspects": O.IMAGE_ASPECTS,
            "video_aspects": O.VIDEO_ASPECTS, "resolutions": O.RESOLUTIONS,
            "video_seconds": list(O.VIDEO_SECONDS), "outputs": list(O.OUTPUTS)}


def main():
    mcp.run()


if __name__ == "__main__":
    main()
