#!/bin/bash
# Removes the Google Flow MCP: the tool, the skill, the MCP registration and the command links.
#   curl -fsSL https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/uninstall.sh | bash
set -uo pipefail

main() {
  local dest="$HOME/.google-flow-mcp"
  [[ -x "$dest/venv/bin/cli-anything-flow" ]] && "$dest/venv/bin/cli-anything-flow" --json browser daemon stop --force </dev/null >/dev/null 2>&1
  [[ -x "$dest/venv/bin/cli-anything-flow" ]] && "$dest/venv/bin/cli-anything-flow" --json browser disconnect </dev/null >/dev/null 2>&1
  command -v claude >/dev/null 2>&1 && claude mcp remove --scope user google-flow </dev/null >/dev/null 2>&1
  if [[ -f "$dest/register.py" ]]; then
    "$dest/venv/bin/python" "$dest/register.py" remove 2>/dev/null || python3 "$dest/register.py" remove
  fi
  rm -rf "$HOME/.claude/skills/google-flow" "$dest" "$HOME/.flow-cli"
  rm -f "$HOME/.local/bin/cli-anything-flow" "$HOME/.local/bin/flow-mcp"
  echo "Google Flow MCP removed. You can also untick the switch at chrome://inspect/#remote-debugging."
}

main "$@"
