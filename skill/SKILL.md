---
name: google-flow
description: "Use Google Flow (flow.google.com) for the user without screenshots: list/open/create projects, generate images (/image, Nano Banana), videos (/video, Omni 1.2 Flash, Veo 3.1 Lite) and start/end-frame animations (/animate), upload stills, wait for results and download them into a chosen folder. Use it instead of browser clicking whenever a task needs Google Flow. Tools: the google-flow MCP server (flow_*), or the cli-anything-flow command."
---

# Google Flow tool

> **HARD RULE: this tool is for Google Flow (https://flow.google.com) only.** Its code refuses any other
> website or new tab before the request reaches Chrome, and sends its tab back to Flow if it ever leaves.
> It only sees its own Flow tab, never the user's other tabs. Never use it, or ask the user to loosen it,
> for anything else.

## First use in a chat: tell the user how it works
Call `flow_status`. If it is not connected, or the user is new to this tool, call `flow_setup_help` and
explain it briefly in your own words. Cover these points:

1. **What it does:** Claude uses Google Flow in the user's own Chrome (already signed in), in
   background Flow tabs of its own (up to 10, so 10 chats can work at once). It's much faster than screenshot clicking.
2. **Setup (once, and again after every Chrome restart):** in Chrome open
   `chrome://inspect/#remote-debugging` and tick **"Allow remote debugging for this browser instance"**.
   Chrome turns it off whenever it fully quits. The user must do this themselves.
3. **Allow, once per Chrome session:** the first time Claude uses Flow after Chrome starts, Chrome asks
   to allow the connection; the user clicks **Allow**. All chats then share that one connection, with no
   prompt per chat, until Chrome or the computer restarts. If Claude reports that Chrome is waiting for
   Allow, one click serves every waiting chat: retry afterwards, never restart anything.
4. **Why it's safe:**
   - It's locked to Google Flow in code.
   - It never reads or touches the user's other tabs (email, banking, work tools), their theme. While one of
     its own downloads starts (a second or two), Chrome's save folder for that profile points at the tool.
   - It never types passwords or solves "are you a robot" checks.
   - The Chrome switch only accepts programs on this computer, and each new connection needs Allow.
   - Tell the user to click Allow only right after asking Claude to use Flow, and Don't allow otherwise.
5. **Credits:** generating spends Flow credits. Quote the cost first (`dry_run`) and respect any limit
   (`max_credits`).

**Several Chrome profiles?** When the user wants Flow in a specific profile, call
`flow_use_browser(profile="<name as Chrome shows it>")`. That profile needs an open Chrome window. If it
isn't open, the error lists the profiles that are.

Don't repeat the full explanation in later turns. Just say "click Allow in Chrome" when a reconnect is needed.

## MCP tools (server `google-flow`)
| Tool | Does |
|---|---|
| `flow_setup_help` | the plain-language setup + safety guide to explain to the user |
| `flow_status` | connected? signed in? current project (adds `setup_hint` when not connected) |
| `flow_list_projects` / `flow_open_project` / `flow_new_project` | projects (open/new make it current) |
| `flow_list_media` | every item in the project, newest first: `index`, `key`, `kind`, `state`, `name`, `prompt` |
| `flow_download(indexes, out_dir)` | save items into `out_dir`, keeping Flow's file names |
| `flow_generate_image` | `/image`: model, aspect, outputs 1-4, reference_images, assets |
| `flow_generate_video` | `/video`: model, aspect 16:9/9:16, resolution, seconds, outputs, reference_images |
| `flow_animate` | `/animate`: start_frame (+ end_frame), local path or project asset name |
| `flow_options` | model aliases and limits |
| `flow_use_browser(profile="Name")` | pin the tool to one Chrome profile by its name (remembered; no new Allow). `profile=""` = Chrome's default |
| `flow_use_browser(mode="dedicated")` / `flow_browser_start` | switch to a separate Flow-only Chrome window (rarely needed) |

Every generate tool takes `dry_run` (fill the prompt box and report `settings.credits` without generating),
`max_credits` (refuse if Flow's own price is higher), `wait` (default true) and `download_dir`.

## Several chats at once
- Up to 10 projects are worked on at the same time. Give each chat its own project and **always pass
  `project`** (id or link) on every call.
- Calls on the same project wait their turn, in order. More than 10 projects at once also wait. Waiting is
  normal: never report "another chat is using it" as a failure, and never stop or restart the tool for it.
- `flow_status` shows the queue (`running`, `waiting`).

## Downloads go only where the chat says
Each download goes into a private temp folder, is matched to the tab that started it, and is then moved to the folder you
pass (`out_dir` / `download_dir`) under Flow's own unique name, and nothing is ever overwritten. Always pass
the folder where the files belong. Without `download_dir`, results stay in Flow only.

## Model facts (live-tested Dec 2026)
- Omni 1.2 Flash: 360p/720p, 3-15 s. 360p 3 s = 3 credits; 720p 5 s = 15; 720p 7 s = 21.
- Veo 3.1 - Lite: 720p only, fixed 4 s (don't pass seconds/resolution) = 5 credits; [Lower Priority] = 0.
- Images: nano-banana-3, nano-banana-2.1, nano-banana-2-lite. 0 credits on an Ultra plan. Flow no longer offers
  Nano Banana Pro (Dec 22 2026): use nano-banana-3.
- A local still (`reference_images`, `start_frame`) is uploaded once. Its name in Flow
  gets a short fingerprint of the picture, so an edited picture with the same file name is uploaded fresh.

## Errors
Errors come back as `{"error": ..., "type": ...}`, sometimes with a `setup_hint`.
- Connection errors (Chrome restarted): ask the user to tick the switch again and click Allow.
- `NotSignedIn`: the user signs in to Google in Chrome themselves.
- `HumanCheck`: the user solves it in Chrome, then retry.
- A "blocked: this tool may only open Google Flow" error means the request wasn't about Flow: don't retry.
- When Google changes Flow's page, a step can fail naming the control it couldn't find. Report that to the
  user rather than guessing.

## Fixing the connection
`cli-anything-flow browser daemon restart` reloads the worker and needs no new Allow click. It refuses while
chats are working. `browser disconnect` gives up the Chrome connection: only when the user asks.

## CLI (same features)
```bash
cli-anything-flow --json status
cli-anything-flow --json project list
cli-anything-flow --json video "prompt" -i still.jpg --aspect 9:16 --resolution 720p --seconds 7 -o out/
cli-anything-flow --json image "prompt" --model nano-banana-3 -n 2 -o out/
cli-anything-flow --json animate "prompt" --start a.jpg --end b.jpg -o out/
cli-anything-flow --json media list && cli-anything-flow --json media download 0 -o out/
```
