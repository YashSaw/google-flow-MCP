# Google Flow MCP for Claude

![Claude making Google Flow videos and saving them to a folder](docs/demo.gif)

Lets Claude use **Google Flow** (https://flow.google.com) for you. Claude can:
- create projects
- generate images and videos (Nano Banana, Omni 1.2 Flash, Veo 3.1 Lite)
- animate between a start and end frame
- upload your stills
- download results into the folder you choose
- do it from up to **10 chats at the same time**, with one Allow click for all of them

It works without screenshots, so it's far faster than letting Claude click around Chrome. Works on
**macOS and Windows**, in Claude Code and the Claude desktop app.

## Install: the easy way
Paste this repository's link into Claude (Claude Code or the Claude desktop app's Code tab) and say
**"install this"**. Claude checks whether you're on a Mac or Windows and runs the right installer.

## Install: by hand
**Mac:** open Terminal and run:
```bash
curl -fsSL https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.sh | bash
```
**Windows:** open PowerShell and run:
```powershell
irm https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.ps1 | iex
```
You need **Google Chrome** and **Python 3.10+** (https://www.python.org/downloads/; on Windows, tick
"Add python.exe to PATH"). Restart Claude afterwards.

---

## For Claude: how to install this when a user asks
If a user gives you this repository and asks you to install it, do exactly this:
1. **Find the operating system.** Run `uname -s` in a shell. `Darwin` (or `Linux`) means Mac or Linux.
   If the command fails or you are in PowerShell/cmd, it's Windows.
2. **Run the matching installer, unchanged** (it downloads this repository by itself):
   - **macOS / Linux:** `curl -fsSL https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.sh | bash`
   - **Windows (PowerShell):** `powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/install.ps1 | iex"`

   If you already have a local copy of this repository, you can run `bash install.sh` or
   `powershell -ExecutionPolicy Bypass -File install.ps1` from it instead.
3. **If it stops** because Python 3.10+ or Chrome is missing, tell the user which one, with the link the
   installer printed. Don't install system software yourself without asking.
4. **When it finishes,** tell the user, in plain words:
   - In Chrome, open `chrome://inspect/#remote-debugging` and tick **"Allow remote debugging for this
     browser instance"**. Do it again after every Chrome restart.
   - Restart Claude (or open a new chat). The first time Claude uses Flow after Chrome starts, Chrome
     asks to allow the connection: click **Allow**. That's once per Chrome session, not once per chat.
   - It's safe: the tool is locked to Google Flow in code and never touches their other tabs.
   - Generating uses Flow credits.

   Then try `flow_status` (or `cli-anything-flow --json status`) to confirm it connects.

The installer:
- copies the tool into `~/.google-flow-mcp` and installs Claude's instructions as the skill `google-flow`
- registers the `google-flow` MCP server in Claude Code (`~/.claude.json`) and the Claude desktop app
  config, backing each file up first
- changes nothing else

---

## Before using it (once, and again after every Chrome restart)
1. In Chrome, paste `chrome://inspect/#remote-debugging` into the address bar and press Enter.
2. Tick **"Allow remote debugging for this browser instance"**. Chrome turns this off whenever it fully
   quits, so tick it again after each restart.
3. Be signed in to Google in Chrome.

Then ask Claude something like *"Use Google Flow to list my projects"*. The first time Claude connects
after Chrome starts, Chrome asks whether to allow the connection. Click **Allow**. That's once per Chrome
session, not once per chat: every Claude chat shares that one connection until Chrome or your computer
restarts.

## Is it safe?
- **Google Flow only, enforced in code.** The tool can only open `https://flow.google.com`. Any attempt to
  go to another website or open another tab is refused before it reaches Chrome. If its tab ever leaves
  Flow, it's sent back.
- **Your other tabs are untouched.** The tool works in background Flow tabs of its own. It can't see,
  read or click your other tabs (email, banking, work tools), and it doesn't change their theme. For the
  second or two in which one of its own downloads starts, Chrome's save folder for that profile points at
  the tool; anything you download in that moment is moved to your Downloads folder.
- **No passwords, no robot checks.** It never types passwords. If Flow shows an "are you a robot" check,
  it stops and asks you to solve it.
- **The Chrome switch is local and opt-in.** Only programs on your own computer can connect, never the
  internet, and Chrome asks you to Allow each new connection. Click Allow only right after you've asked
  Claude to use Flow. If a prompt appears when you didn't, click Don't allow.
- **Credits:** generating uses your Flow credits. Claude checks the price first, and you can give it a
  credit limit.

## Troubleshooting
- "Chrome is not accepting tool connections": Chrome was restarted. Tick the switch again, retry, and
  click Allow.
- "Not signed in": sign in to Google in Chrome, then retry.
- Update to a newer version: run the installer again.
- A step fails naming a button it couldn't find: Google changed Flow's page. Please open an issue.

## Uninstall
- **Mac:** `curl -fsSL https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/uninstall.sh | bash`
- **Windows:** `irm https://raw.githubusercontent.com/YashSaw/google-flow-MCP/main/uninstall.ps1 | iex`

## How it works
A small MCP server (Python) drives up to 10 Google Flow tabs in your Chrome through Chrome's own remote-debugging
switch, using Playwright. A relay between them shows each chat only its own tab and refuses
anything outside flow.google.com. One small process keeps the Chrome connection for all chats, so Chrome
asks to Allow only once per session, even if the rest of the tool restarts. The code is in `src/`, and the skill Claude reads is `skill/SKILL.md`.

Not affiliated with Google. "Google Flow" is a Google product; this is an independent tool that uses it
through your own signed-in browser.

## License
MIT. See `LICENSE`.
