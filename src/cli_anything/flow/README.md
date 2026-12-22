# cli-anything-flow

CLI + MCP server for **Google Flow** (https://flow.google.com): generate images and videos, upload
stills, wait, and download — without screenshot-driven browser control.

## How it works
Flow is a closed web app (Google "Boq" Angular front end; obfuscated `batchexecute` RPCs protected by
reCAPTCHA Enterprise). This harness does **not** replay those RPCs. It drives the real page in a dedicated
Chrome via Playwright's CDP connection, using Flow's own direct commands (`/image`, `/video`, `/animate`),
its settings popover, its Upload media picker and its Download button. Reads use one JS call over the
page's `flow-*` elements, so there are no screenshots.

## Requirements
- macOS/Linux with Google Chrome installed (the real software dependency)
- Python 3.10+
- A Google account with Flow access (sign in once in the Flow Chrome window)

## Install
```bash
cd ~/flow-cli && python3 -m venv .venv
.venv/bin/pip install -e agent-harness
ln -sf ~/flow-cli/.venv/bin/cli-anything-flow ~/.local/bin/
ln -sf ~/flow-cli/.venv/bin/flow-mcp ~/.local/bin/
```
MCP (Claude Code, user scope) — in `~/.claude.json`:
```json
"mcpServers": { "google-flow": { "type": "stdio", "command": "~/.google-flow-mcp/venv/bin/flow-mcp", "args": [] } }
```

## First run
```bash
cli-anything-flow browser start     # sign in to Google in the window that opens
cli-anything-flow --json status     # signed_in: true
```

## Usage
See `skills/SKILL.md` for every command and MCP tool. Quick examples:
```bash
cli-anything-flow project list
cli-anything-flow project open <id-or-link>
cli-anything-flow video "prompt" -i still.jpg --aspect 9:16 --resolution 720p --seconds 7 -o out/
cli-anything-flow image "prompt" --model nano-banana-3 -n 2 -o out/
cli-anything-flow media list && cli-anything-flow media download 0 -o out/
```

## Config
`FLOW_CLI_HOME` (default `~/.flow-cli`), `FLOW_CDP_PORT` (9333), `FLOW_CHROME` (Chrome path).

## Tests
```bash
cd ~/flow-cli/agent-harness
../.venv/bin/python -m pytest cli_anything/flow/tests/test_core.py -v          # no browser
../.venv/bin/python -m pytest cli_anything/flow/tests/test_full_e2e.py -v -s   # needs signed-in Flow Chrome
FLOW_E2E_SPEND=1 ...                                                         # also one paid image generation
```

## Limits
- Flow UI changes can break selectors; failures name what was missing. Update `core/flow_ops.py`.
- Human checks are never solved by the tool: it stops and asks.
- 10 projects at once, one job at a time per project; more wait in line (`FLOW_MAX_TABS`).
- `keeper.py` holds the one Chrome connection; `daemon.py` does the work and can restart without a new Allow.
