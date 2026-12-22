"""cli-anything-flow: drive Google Flow (flow.google.com) from the command line, an agent, or a REPL."""
from __future__ import annotations

import json
import shlex
import sys

import click

from cli_anything.flow import __version__
from cli_anything.flow import daemon as D
from cli_anything.flow import keeper as K
from cli_anything.flow.core import options as O
from cli_anything.flow.core import session as S
from cli_anything.flow.utils import flow_backend as BK


class Ctx:
    def __init__(self, as_json: bool, dry_run: bool):
        self.json = as_json
        self.dry_run = dry_run
        self.session = S.load_session()


def emit(ctx: Ctx, data, human: str | None = None):
    if ctx.json:
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        click.echo(human if human is not None else json.dumps(data, indent=2, default=str))


def fail(ctx: Ctx, err: Exception):
    kind = type(err).__name__
    if ctx.json:
        click.echo(json.dumps({"error": str(err), "type": kind}), err=False)
    else:
        click.echo(f"Error ({kind}): {err}", err=True)
    sys.exit(1)


def run(ctx: Ctx, fn):
    try:
        return fn()
    except (BK.FlowError, ValueError) as e:
        fail(ctx, e)


def _progress(ctx: Ctx):
    return (lambda m: click.echo(f"  … {m}", err=True)) if not ctx.json else None


def _project(ctx: Ctx, explicit: str | None) -> str | None:
    return explicit or S.current_project_id(ctx.session)


@click.group(invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output.")
@click.option("--dry-run", is_flag=True, help="Don't save session state; for generate, fill the prompt box but don't submit.")
@click.version_option(__version__)
@click.pass_context
def cli(click_ctx, as_json, dry_run):
    """Google Flow from the command line: projects, image/video generation, downloads."""
    click_ctx.obj = Ctx(as_json, dry_run)
    if click_ctx.invoked_subcommand is None:
        click_ctx.invoke(repl)


# ---------------------------------------------------------------- browser
@cli.group()
def browser():
    """The dedicated Flow Chrome window (sign in once there)."""


@browser.command("start")
@click.pass_obj
def browser_start(ctx):
    """Open the Flow Chrome window (reuses it if already open)."""
    r = run(ctx, BK.start_browser)
    emit(ctx, r, f"Flow Chrome {r['status']} on port {r['port']} (profile {r['profile']}). "
                 "First time: sign in to Google in that window.")


@browser.command("stop")
@click.pass_obj
def browser_stop(ctx):
    """Close the Flow Chrome window (the sign-in is kept in its profile)."""
    r = run(ctx, BK.stop_browser)
    emit(ctx, r, f"Flow Chrome: {r['status']}")


@browser.command("daemon")
@click.argument("action", type=click.Choice(["start", "stop", "restart", "status"]))
@click.option("--force", is_flag=True, help="stop even while chats are using Flow")
@click.pass_obj
def browser_daemon(ctx, action, force):
    """The background worker all chats share. Restarting it needs no new Allow click."""
    def status():
        r = {"running": D.running(), "socket": str(D.SOCK)}
        if r["running"]:
            r.update(D.call("queue"))
        r["chrome_connection"] = K.call("status") if K.running() else {"connected": False}
        return r

    def restart():
        D.stop(force)
        return D.start()

    def go():
        return {"start": D.start, "stop": lambda: D.stop(force), "restart": restart, "status": status}[action]()
    r = run(ctx, go)
    emit(ctx, r, json.dumps(r))


@browser.command("disconnect")
@click.pass_obj
def browser_disconnect(ctx):
    """Give up the Chrome connection completely (the next use asks for Allow again)."""
    def go():
        D.stop()
        return K.stop()
    r = run(ctx, go)
    emit(ctx, r, json.dumps(r))


@browser.command("use")
@click.argument("mode", type=click.Choice(["existing", "dedicated"]))
@click.option("--profile", default=None, help="existing mode: Chrome profile name to work in (e.g. 'Work'); "
              "'' = Chrome's default")
@click.pass_obj
def browser_use(ctx, mode, profile):
    """existing = your everyday Chrome (already signed in); dedicated = separate Flow Chrome profile."""
    cfg = BK.load_config()
    cfg["mode"] = mode
    if profile is not None:
        cfg["profile"] = profile.strip() or None
    if not ctx.dry_run:
        BK.save_config(cfg)
    hint = ("In Chrome open chrome://inspect/#remote-debugging and tick 'Allow remote debugging for this "
            "browser instance' (once per Chrome launch).") if mode == "existing" else "Run: browser start"
    emit(ctx, {"mode": mode, "hint": hint}, f"Browser mode: {mode}. {hint}")


@cli.command()
@click.pass_obj
def status(ctx):
    """Which Chrome, are we signed in, which project is current."""
    def go():
        mode = BK.browser_mode()
        info = {"mode": mode, "current_project": ctx.session.get("project")}
        if mode == "dedicated":
            info["browser_running"] = bool(BK.cdp_alive())
            if not info["browser_running"]:
                return info
        info["browser_running"] = True
        info.update(D.ops.status())
        return info
    r = run(ctx, go)
    emit(ctx, r, "\n".join(f"{k}: {v}" for k, v in r.items()))


# ---------------------------------------------------------------- project
@cli.group()
def project():
    """List, open, create and rename Flow projects."""


@project.command("list")
@click.option("--limit", default=50, show_default=True)
@click.pass_obj
def project_list(ctx, limit):
    def go():
        return D.ops.list_projects(limit=limit)
    rows = run(ctx, go)
    cur = S.current_project_id(ctx.session)
    emit(ctx, rows, "\n".join(f"{'*' if r['id'] == cur else ' '} {r['id']}  {r['title']}" for r in rows) or "(no projects)")


@project.command("open")
@click.argument("project_id")
@click.pass_obj
def project_open(ctx, project_id):
    """Open a project (id or flow.google.com/project/... link) and make it current."""
    def go():
        return D.ops.open_project(project_id=project_id)
    r = run(ctx, go)
    S.set_project(ctx.session, r["id"], r["title"])
    S.save_session(ctx.session, dry_run=ctx.dry_run)
    emit(ctx, r, f"Opened {r['title']} ({r['id']})")


@project.command("new")
@click.option("--title", help="Rename the new project.")
@click.pass_obj
def project_new(ctx, title):
    def go():
        r = D.ops.new_project()
        if title:
            r = {**r, **D.ops.rename_project(project_id=r["id"], title=title)}
        return r
    r = run(ctx, go)
    S.set_project(ctx.session, r["id"], r["title"])
    S.record(ctx.session, "project_new", project_id=r["id"], title=r["title"])
    S.save_session(ctx.session, dry_run=ctx.dry_run)
    emit(ctx, r, f"Created {r['title']} ({r['id']}) and made it current")


@project.command("current")
@click.pass_obj
def project_current(ctx):
    emit(ctx, ctx.session.get("project"), str(ctx.session.get("project") or "(none)"))


# ---------------------------------------------------------------- media
@cli.group()
def media():
    """List and download the current project's images and videos."""


@media.command("list")
@click.option("--project", "project_id")
@click.pass_obj
def media_list(ctx, project_id):
    """Tiles, newest first: index, kind, state, name."""
    def go():
        return D.ops.list_media(project_id=_project(ctx, project_id))
    rows = run(ctx, go)
    emit(ctx, rows, "\n".join(f"#{t['index']:<3} {t['kind']:<6} {t['state']:<8} {t['name'][:60]}" for t in rows) or "(no media)")


@media.command("download")
@click.argument("indexes", nargs=-1, type=int, required=True)
@click.option("-o", "--out", default=".", show_default=True, help="Folder, or a file path for one index.")
@click.option("--quality", help="If Flow asks for a size (e.g. 720p, 1080p), pick this one.")
@click.option("--project", "project_id")
@click.pass_obj
def media_download(ctx, indexes, out, quality, project_id):
    """Download tiles by index (0 = newest) through Flow's Download button."""
    def go():
        res = []
        pid = _project(ctx, project_id)
        for k, idx in enumerate(indexes):
            res.append(D.ops.download(index=idx, out_path=out, quality=quality, project_id=pid))
        return res
    rows = run(ctx, go)
    emit(ctx, rows, "\n".join(f"#{r['index']} -> {r['path']} ({r['bytes']:,} bytes)" for r in rows))


# ---------------------------------------------------------------- generate
def _gen_options(f):
    opts = [
        click.option("--project", "project_id", help="Project id/link (default: current)."),
        click.option("--model", help="Alias or Flow label, e.g. nano-banana-3, omni-flash, veo-3.1-lite."),
        click.option("--aspect", help="e.g. 9:16, 16:9, 1:1 (image has more)."),
        click.option("-n", "--outputs", type=int, help="x1-x4."),
        click.option("--max-credits", type=int, help="Refuse if Flow says it would cost more."),
        click.option("--no-wait", is_flag=True, help="Submit and return at once."),
        click.option("--timeout", default=1200, show_default=True, help="Seconds to wait for results."),
        click.option("-o", "--download-dir", help="Download finished results here."),
    ]
    for o in reversed(opts):
        f = o(f)
    return f


def _do_generate(ctx, kind, prompt, **kw):
    def go():
        O.validate_generate(kind, prompt, **kw)  # fail fast, before touching Chrome
        prog = _progress(ctx)
        return D.ops.generate(kind=kind, prompt=prompt, project_id=_project(ctx, kw.pop("project_id")),
                              wait=not kw.pop("no_wait"), timeout_s=kw.pop("timeout"),
                              dry_run=ctx.dry_run, progress=prog, **kw)
    r = run(ctx, go)
    if r.get("project_id"):
        S.set_project(ctx.session, r["project_id"], (ctx.session.get("project") or {}).get("title"))
    S.record(ctx.session, f"generate_{kind}", project_id=r.get("project_id"), prompt=r["prompt"][:200],
             status=r.get("status"), credits=r["settings"].get("credits"),
             outputs=[o.get("name") for o in r.get("outputs", [])],
             downloads=[d["path"] for d in r.get("downloads", [])])
    S.save_session(ctx.session, dry_run=ctx.dry_run)
    lines = [f"{kind}: {r['status']}  ({r['settings'].get('summary')}, {r['settings'].get('credits')} credits)"]
    for o in r.get("outputs", []):
        lines.append(f"  #{o['index']} {o['state']} {o['name']}")
    for d in r.get("downloads", []):
        lines.append(f"  saved {d['path']} ({d['bytes']:,} bytes)")
    emit(ctx, r, "\n".join(lines))


@cli.command()
@click.argument("prompt")
@click.option("-i", "--ingredient", "ingredients", multiple=True, help="Local image to add as a reference (repeatable).")
@click.option("--asset", "assets", multiple=True, help="Existing project media by name (repeatable).")
@_gen_options
@click.pass_obj
def image(ctx, prompt, ingredients, assets, **kw):
    """Generate image(s) with /image (Nano Banana)."""
    _do_generate(ctx, "image", prompt, ingredients=list(ingredients), assets=list(assets), **kw)


@cli.command()
@click.argument("prompt")
@click.option("-i", "--ingredient", "ingredients", multiple=True, help="Local image (start still / reference).")
@click.option("--asset", "assets", multiple=True, help="Existing project media by name.")
@click.option("--resolution", help="360p or 720p.")
@click.option("--seconds", type=int, help="3-15.")
@_gen_options
@click.pass_obj
def video(ctx, prompt, ingredients, assets, **kw):
    """Generate video(s) with /video (Omni 1.2 Flash, Veo 3.1 Lite)."""
    _do_generate(ctx, "video", prompt, ingredients=list(ingredients), assets=list(assets), **kw)


@cli.command()
@click.argument("prompt")
@click.option("--start", "start_frame", required=True, help="Start frame: local image path or project asset name.")
@click.option("--end", "end_frame", help="End frame: local image path or project asset name.")
@click.option("--resolution", help="360p or 720p.")
@click.option("--seconds", type=int, help="3-15.")
@_gen_options
@click.pass_obj
def animate(ctx, prompt, start_frame, end_frame, **kw):
    """Animate from start (and optional end) frame with /animate."""
    _do_generate(ctx, "animate", prompt, start_frame=start_frame, end_frame=end_frame, **kw)


@cli.command("inspect")
@click.pass_obj
def inspect_cmd(ctx):
    """What the tool's Flow tab shows now (url, dialogs, menus, Flow elements)."""
    r = run(ctx, lambda: D.ops.inspect())
    emit(ctx, r)


@cli.command()
@click.option("--limit", default=20, show_default=True)
@click.pass_obj
def history(ctx, limit):
    """This CLI's own log of generations."""
    rows = ctx.session.get("history", [])[-limit:]
    emit(ctx, rows, "\n".join(f"{h['t']} {h['kind']:<18} {h.get('status', '')} {h.get('prompt', h.get('title', ''))[:70]}" for h in rows) or "(empty)")


@cli.command()
@click.pass_obj
def models(ctx):
    """Model aliases, aspects and limits this CLI knows."""
    data = {"image_models": O.IMAGE_MODELS, "video_models": O.VIDEO_MODELS, "image_aspects": O.IMAGE_ASPECTS,
            "video_aspects": O.VIDEO_ASPECTS, "resolutions": O.RESOLUTIONS, "video_seconds": O.VIDEO_SECONDS,
            "outputs": O.OUTPUTS}
    emit(ctx, data)


# ---------------------------------------------------------------- repl
@cli.command(hidden=True)
@click.pass_context
def repl(click_ctx):
    """Interactive mode."""
    from cli_anything.flow.utils.repl_skin import ReplSkin
    skin = ReplSkin("flow", version=__version__)
    skin.print_banner()
    pt = skin.create_prompt_session()
    cmds = {"status": "browser/sign-in/project", "browser start|stop": "Flow Chrome window",
            "project list|open|new|current": "projects", "media list|download": "tiles",
            "image|video|animate \"prompt\" [opts]": "generate", "history": "log", "models": "options",
            "help": "this list", "quit": "exit"}
    while True:
        try:
            proj = (S.load_session().get("project") or {}).get("title") or ""
            line = skin.get_input(pt, project_name=proj)
        except (EOFError, KeyboardInterrupt):
            break
        line = (line or "").strip()
        if not line:
            continue
        if line in ("quit", "exit", "q"):
            break
        if line == "help":
            skin.help(cmds)
            continue
        try:
            args = shlex.split(line)
            flags = ["--json"] if click_ctx.obj.json else []
            cli.main(args=flags + args, prog_name="flow", standalone_mode=False)
        except SystemExit:
            pass
        except click.ClickException as e:
            skin.error(e.format_message())
        except Exception as e:  # keep the REPL alive
            skin.error(str(e))
    skin.print_goodbye()


def main():
    cli()


if __name__ == "__main__":
    main()
