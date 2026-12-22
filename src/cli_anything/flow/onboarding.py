"""What the person using this tool needs to know. Shown by the flow_setup_help tool, by flow_status when not
connected, and in every connection error, so Claude can explain it in plain words."""

SETUP_HELP = """\
GOOGLE FLOW TOOL: WHAT IT IS, HOW TO SET IT UP, AND WHY IT IS SAFE

What it does
- Lets Claude use Google Flow (https://flow.google.com) for you: create projects, generate images and
  videos, upload start frames, wait for results and download them into the folder you choose. No
  screenshots, so it is far faster than letting Claude click around Chrome.
- It uses YOUR normal Chrome, where you are already signed in to Google. It opens Flow tabs of its own
  (in the background, one per chat, up to 10 at the same time) and works only there.

One-time setup, and again after every Chrome restart
1. In Chrome, paste this into the address bar and press Enter:  chrome://inspect/#remote-debugging
2. Tick "Allow remote debugging for this browser instance". (Chrome turns this off whenever it fully quits,
   so tick it again after each Chrome restart.)
3. The first time Claude uses Flow in that Chrome session, Chrome asks whether to allow the connection.
   Click Allow. That is the only click: all Claude chats share that one connection until Chrome restarts
   (or the computer restarts), so you do NOT click Allow for every chat.

Is it safe?
- Locked to Google Flow: the tool can only open https://flow.google.com. Any attempt to go to another
  website or open another tab is refused in the tool's code before it reaches Chrome, and if its tab ever
  leaves Flow it is sent straight back. This is enforced in code, not just a promise.
- It never sees or touches your other tabs (email, banking, work tools, ...): no reading, no clicking, no
  theme changes. For the second or two in which one of its own downloads starts, Chrome's save folder for that
  profile points at the tool; anything you download in that moment is moved to your Downloads folder.
- It never types passwords and never solves "are you a robot" checks; if Flow shows one, it stops and asks
  you to solve it.
- The Chrome switch only allows programs on THIS computer to connect (not the internet), and Chrome asks
  you to Allow each new connection. Only click Allow right after you asked Claude to use Flow; if a prompt
  appears when you did not, click Don't allow.
- Generating costs Flow credits. Claude checks the price first and you can set a credit limit.

If something goes wrong
- "not accepting tool connections": do steps 1-2 above (Chrome was probably restarted), then try again
  and click Allow.
- "Not signed in": sign in to Google in Chrome yourself, then try again.
"""

SHORT_HINT = ("Setup: in Chrome open chrome://inspect/#remote-debugging and tick 'Allow remote debugging for this "
              "browser instance' (again after every Chrome restart), then click Allow once when Chrome asks. "
              "Call flow_setup_help for the full explanation to give the user.")
