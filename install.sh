#!/bin/bash
# Google Flow MCP installer for macOS (and Linux).
#   From GitHub:      curl -fsSL https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.sh | bash
#   From the folder:  bash install.sh
# Installs the tool into ~/.google-flow-mcp, Claude's instructions into ~/.claude/skills/google-flow,
# registers the "google-flow" MCP server for Claude Code and the Claude desktop app, and links the
# cli-anything-flow command. Everything is wrapped in main() so it is safe to pipe into bash.
set -euo pipefail

REPO="${FLOW_MCP_REPO:-YashSaw/google-flow-MCP}"
BRANCH="${FLOW_MCP_BRANCH:-main}"
DEST="$HOME/.google-flow-mcp"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\n\033[31mERROR:\033[0m %s\n' "$*"; exit 1; }

main() {
  # Where are the files? Next to this script, or download them from GitHub.
  local here=""
  if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi
  if [[ -z "$here" || ! -d "$here/src" ]]; then
    say "Downloading google-flow-MCP from github.com/$REPO"
    local tmp; tmp="$(mktemp -d)"
    curl -fsSL "https://codeload.github.com/$REPO/zip/refs/heads/$BRANCH" -o "$tmp/repo.zip" \
      || die "Could not download https://github.com/$REPO"
    (cd "$tmp" && unzip -q repo.zip)
    here="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -1)"
    [[ -d "$here/src" ]] || die "The download does not look like google-flow-MCP."
  fi

  if [[ "$(uname)" == "Darwin" ]]; then
    [[ -d "/Applications/Google Chrome.app" ]] || die "Google Chrome not found in /Applications. Install it from https://www.google.com/chrome/ first."
  fi

  # Python 3.10+ (the macOS built-in python3 is often 3.9, which is too old)
  local py=""
  for c in python3.13 python3.12 python3.11 python3.10 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      py="$(command -v "$c")"; break
    fi
  done
  [[ -n "$py" ]] || die "Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/ (or: brew install python), then run this again."

  say "1/4  Installing the tool into $DEST (using $py)"
  mkdir -p "$DEST"
  rsync -a --delete "$here/src/" "$DEST/src/"
  cp "$here/register.py" "$DEST/register.py"
  [[ -x "$DEST/venv/bin/python" ]] || "$py" -m venv "$DEST/venv"
  "$DEST/venv/bin/python" -m pip install -q --upgrade pip </dev/null
  "$DEST/venv/bin/python" -m pip install -q -e "$DEST/src" </dev/null
  "$DEST/venv/bin/python" -c "import cli_anything.flow.mcp_server" || die "The tool did not install correctly."

  say "2/4  Installing the instructions for Claude (skill: google-flow)"
  mkdir -p "$HOME/.claude/skills/google-flow"
  cp "$here/skill/SKILL.md" "$HOME/.claude/skills/google-flow/SKILL.md"

  say "3/4  Registering the google-flow MCP server with Claude"
  local cmd="$DEST/venv/bin/flow-mcp"
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove --scope user google-flow </dev/null >/dev/null 2>&1 || true
    claude mcp add --scope user google-flow -- "$cmd" </dev/null
    "$DEST/venv/bin/python" "$DEST/register.py" add "$cmd" --desktop-only
  else
    "$DEST/venv/bin/python" "$DEST/register.py" add "$cmd"
  fi

  say "4/4  Linking the cli-anything-flow command"
  mkdir -p "$HOME/.local/bin"
  ln -sf "$DEST/venv/bin/cli-anything-flow" "$HOME/.local/bin/cli-anything-flow"
  ln -sf "$DEST/venv/bin/flow-mcp" "$HOME/.local/bin/flow-mcp"
  # updating: let a worker from an older version go, unless a chat is using it right now
  "$DEST/venv/bin/cli-anything-flow" --json browser daemon stop </dev/null >/dev/null 2>&1 || true

  cat <<'EOF'

==========================================================================
 Done. Google Flow MCP is installed.

 BEFORE FIRST USE (and again after every Chrome restart):
   1. In Chrome, open:  chrome://inspect/#remote-debugging
   2. Tick "Allow remote debugging for this browser instance"
   3. Make sure you are signed in to Google in Chrome.

 Then restart Claude (or open a new chat) and ask, for example:
   "Use Google Flow to list my projects"
 The first time Claude connects after Chrome starts, Chrome asks to Allow
 the connection: click Allow (once per Chrome session, not per chat).

 Safety: the tool can ONLY open https://flow.google.com and only works in
 its own Flow tab. It never touches your other tabs. See README.md.
==========================================================================
EOF
}

main "$@"
