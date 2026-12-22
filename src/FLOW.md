# Google Flow — harness analysis and SOP

## Backend
- Front end: `boq-labs-ai-sandbox` Angular app at flow.google.com (Dec 2026 build `boq_labs-ai-sandbox-frontend_20261216`).
- Data: `POST /_/AiSandboxAngularFrontend/data/batchexecute?rpcids=<obfuscated>`; media at `flow.google.com/asb/<token>`.
- `www.google.com/recaptcha/enterprise.js` is loaded: generation is bot-checked. Replaying RPCs would mean
  forging those tokens, so the harness drives the real page instead (the page runs its own checks as for a person).

## GUI → harness mapping
| Flow UI | Selector | Harness |
|---|---|---|
| Home project cards | `a[href^="/project/"]` | `project list/open` |
| Tours, what's-new boxes | dialog buttons "Skip", "Got it", ... | closed automatically |
| New project | text "New project" | `project new` |
| Project title | `input[aria-label="Editable text"]` | `--title` |
| Prompt editor | `flow-prompt-box .ProseMirror` | prompt text (insert_text) |
| Mode | settings panel radios Image/Video, then Frames/Ingredients (before Dec 23 2026: the `/` menu) | image / video / animate |
| Settings | `button[aria-label="Settings trigger"]` | model, aspect, resolution, length, outputs, credit readout |
| Model | `button[aria-label="Select model family"]` → `[role=menuitem]` | `--model` |
| Image aspect | `button[aria-label^="Aspect ratio"]` → menu | `--aspect` (14 ratios) |
| Video aspect / res / outputs | `[role=radio]` "9:16", "720p", "x2" | `--aspect --resolution -n` |
| Length | `input[type=range]` 0–12 ↔ "3–15 Sec" | `--seconds` (keyboard steps, verified by label) |
| Ingredients | `button[aria-label="Add ingredients to the prompt box"]` → "Upload media" | `-i`, `--asset` |
| Animate frames | `flow-ingredient-bar` buttons "Start"/"End" | `--start --end` |
| Generate | `button[aria-label="Start generation"]` | submit |
| Media tiles | `flow-grid-tile-container` (`flow-video-tile` / `flow-image-tile`) | `media list` |
| Download | tile hotbar `button[aria-label="Download"]` | `media download` (Playwright download) |

## State
`~/.flow-cli/session.json` (locked writes): current project + generation log. The Chrome profile holds the sign-in.
