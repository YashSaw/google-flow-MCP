"""Add or remove the google-flow MCP server in Claude's config files (Claude Code and the Claude desktop app).
Used by the installers on macOS and Windows. Backs up every file before changing it.

    python register.py add <path to flow-mcp>      python register.py remove
"""
import glob
import json
import os
import shutil
import sys
import time
from pathlib import Path

NAME = "google-flow"


def desktop_configs() -> list[Path]:
    home = Path.home()
    if os.name == "nt":
        dirs = [Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / "Claude"]
        # Microsoft Store build of the Claude app keeps its files in a package folder
        local = os.environ.get("LOCALAPPDATA", str(home / "AppData/Local"))
        dirs += [Path(p) for p in glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude"))]
    elif sys.platform == "darwin":
        dirs = [home / "Library/Application Support/Claude"]
    else:
        dirs = [home / ".config/Claude"]
    return [d / "claude_desktop_config.json" for d in dirs if d.is_dir()]


def _edit(path: Path, change) -> bool:
    data = {}
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        data = json.loads(text) if text else {}
    before = json.dumps(data, sort_keys=True)
    change(data)
    if json.dumps(data, sort_keys=True) == before:
        return False
    if path.exists():
        shutil.copy(path, path.with_name(f"{path.stem}.backup-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}"))
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return True


def add(cmd: str, skip_code: bool) -> None:
    targets = [] if skip_code else [(Path.home() / ".claude.json", {"type": "stdio", "command": cmd, "args": [], "env": {}})]
    targets += [(p, {"command": cmd, "args": []}) for p in desktop_configs()]
    for path, entry in targets:
        if _edit(path, lambda d: d.setdefault("mcpServers", {}).__setitem__(NAME, entry)):
            print("  registered in", path)


def remove() -> None:
    for path in [Path.home() / ".claude.json"] + desktop_configs():
        if path.exists() and _edit(path, lambda d: d.get("mcpServers", {}).pop(NAME, None)):
            print("  removed from", path)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "add":
        add(sys.argv[2], skip_code="--desktop-only" in sys.argv)
    elif len(sys.argv) >= 2 and sys.argv[1] == "remove":
        remove()
    else:
        sys.exit(__doc__)
