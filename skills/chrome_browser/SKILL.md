---
name: chrome_browser
title: Chrome (shared tab)
description: Work in the owner's own Chrome through Microsoft's official Playwright Extension - the tab they share plus background tabs for the same work, trusted input in background tabs, and handback by plain conversation.
version: 0.6.0
type: script
runtime: node
mcp_servers: [{"id":"chrome_browser","title":"Chrome (shared tab)","runtime":"node","entry":"scripts/server.mjs","task_session":true,"browser_policy":true}]
os: [darwin, linux, win32]
license: MIT AND Apache-2.0
permissions: [net, fs, subprocess]
when_to_use: The owner wants work done in their own signed-in Chrome - in a tab they share and in background tabs for the same work - while they keep using the browser, and takes the page over by saying so when a login, a code or a decision is theirs.
model_experience:
  what_model_sees: Once the owner chooses Connect tools on this skill (or asks Ouroboros to connect it; older hosts import the server by hand), 25 tools named mcp_chrome_browser__*. Two are this skill's (browser_connect, browser_disconnect) and 23 are the official Playwright MCP 0.0.84 tools (browser_snapshot, browser_click, browser_type, browser_fill_form, browser_tabs, browser_take_screenshot and others). Action results are short Playwright markdown with the Playwright code that ran, the page address and title when they changed, and any dialog. browser_click also takes captureDownload; where the host accepts binary resources, copies of the HTTP responses its tab gets while that click runs can come back as embedded resources, listed apart from Chrome's own downloads, and the result says why when one does not; on other hosts it refuses before clicking. browser_snapshot returns the page's accessibility snapshot inline, and screenshots arrive as image content. Installing the skill alone adds no tool.
  token_effect: About 25 tool schemas wherever the host loads this server's tools. Each snapshot costs what the page's accessibility tree contains; screenshots cost an image.
timeout_sec: 60
scripts:
  - name: setup.mjs
    description: "status - checks the pinned dependency, patch and click-highlight setting, describes Connect tools, and prints the older-host manual MCP import fallback (writes nothing, starts nothing). highlight [status|on|off] - reads or persists the click-highlight toggle in OUROBOROS_SKILL_STATE_DIR/config.json."
  - name: server.mjs
    description: The MCP stdio server. The host's task MCP holder starts it from the connected Settings entry; it is not run with skill_exec.
install_specs:
  - kind: npm
    package: "@playwright/mcp@0.0.84"
---

# Chrome (shared tab)

One Ouroboros task can work in the tab the owner shares and in background tabs it
opens for the same work. Connecting requires approval and activates the selected
tab; later handback happens by conversation, without a technical handoff lock.
The skill uses Microsoft's unchanged **Playwright Extension** and the official
**Playwright MCP server** (`@playwright/mcp` 0.0.84 with `playwright-core`
1.65.0-alpha-2026-10-30). An exact, pinned patch adapts the server:

1. **Background work.** Tabs the agent opens are created without being activated,
   selecting a tab does not bring it to front, and clicks and checkboxes work in a
   tab that is not visible (see "Input in a background tab").
2. **Explicit connection.** The server never starts, finds or reads a browser or a
   profile. `browser_connect` returns a one-time link; the owner opens it in their
   own Chrome and picks the tab to share.
3. **Handback by conversation.** There is no handoff lock and no turn-taking. When the
   owner wants to act in the page, the agent stops sending actions until they say
   they are done, then reads the page afresh.

## Setup (the owner, once)

1. In the Chrome profile to share, install **Playwright Extension** by Microsoft from
   the Chrome Web Store:
   <https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm>.
   Release 0.5.0 of this skill was tested with the Web Store build of version 0.5.0 (relay
   protocol 2); earlier releases with 0.4.0 built from Microsoft's source. Release 0.5.1
   changed only how a click's dispatch is counted and what its result reports ([Input in a
   background tab](#input-in-a-background-tab); for a capturing click, [Downloads](#downloads))
   and was checked without a browser. A prototype of release 0.6.0's click highlight was checked
   in test VMs with the Web Store build 0.7.0, whose connect page accepts relay protocols 2 and 3
   (not the final 0.6.0 code, not on a Retina display); the connection diagnostics below were
   not established again on it, so 0.5.0 stays the tested version. The server does not check
   the installed version; the extension's connect page refuses a protocol it does not support.
2. Enable the skill and approve its requested permissions. Ouroboros installs the
   pinned dependency; hosts with automatic npm preparation also supply Node/npm if
   absent. This downloads no browser. A dependency failure is not a connected skill.
3. Choose **Connect tools** on the skill card, or ask Ouroboros **“Connect Chrome's
   tools”**. Confirm the displayed changes. Ouroboros configures the server and lists
   its tools; you do not copy JSON, run commands or edit MCP switches. If MCP was off,
   the confirmation names other saved servers that would also start. An existing row
   with the same Server ID, such as one imported by hand for an earlier version, is
   reported, never silently replaced: remove that row under **Settings → Advanced → MCP
   Servers**, save, then choose Connect tools again.
4. When a task needs Chrome, open its one-time link in the intended profile, select
   the tab and choose **Allow & select**. This approval is separate from installing
   the tools and remains necessary for each new server session.

The saved connection follows the installed skill and runtime paths. Disabling or
removing the skill leaves its MCP settings row but makes the bound tools unavailable;
turn that row off under Settings → Advanced → MCP Servers if you want it off too.
An accepted skill update can reuse the connection; an unaccepted update cannot run.
Connect tools needs a host that supports the `mcp_servers` manifest declaration.
Older hosts may install this skill without offering that action; they need npm on
PATH and use the manual fallback below. Do not claim the browser is connected from a dependency or catalog
check alone.

### Older hosts: manual fallback

Ask Ouroboros to run `setup.mjs status` (with `skill_exec`). It checks the pinned
files and patch, and prints `mcp_import_document`, derived from this manifest:

```json
{"mcpServers": {"chrome_browser": {"type": "stdio",
 "command": "<the node it ran with>", "args": ["<skill>/scripts/server.mjs"],
 "task_session": true, "browser_policy": true}}}
```

Both flags are host features: `task_session` keeps one server process for a task's
tool loop, so a connection survives between calls; `browser_policy` gives that
process the host's request guard. On a host without them, or with the guard missing,
`browser_connect` refuses (`BROWSER_GUARD_REQUIRED`) and nothing is contacted.
`"ready": true` from `setup.mjs status` covers only the pinned dependency and the
patch; whether the host runs the server with both features shows when
`browser_connect` is called. This fallback reads this skill's single-line JSON
`mcp_servers` declaration, not general YAML. An unsupported format or invalid field
produces `CHROME_BROWSER_DECLARATION_INVALID` with a reason and nothing to import;
this does not imply that the host rejects every other YAML spelling.

1. **Import.** In **Settings → Advanced → MCP Servers** choose **Import mcp.json**, paste
   the whole document and choose **Preview**. It reads `Add (disabled)` and `Server ID
   chrome_browser`, and says what both flags mean. Choose **Apply 1 to draft**: nothing is
   saved or started yet. If it says `Not imported: browser_policy, task_session`, this
   Ouroboros cannot run the server yet: stop and report that sentence. `mcp_server_entry`
   in the same report is one saved settings row, for a tool that writes settings itself;
   Import refuses that shape.
2. **Enable.** The new server is off. Turn on its **Enabled** box and **Enable MCP client**.
3. **Save.** Choose **Save Settings**. Ouroboros lists the tools through a short-lived
   server process that connects to no browser. The card may still say **Not listed yet**
   after that background listing finishes: choose **Refresh saved catalog** or reload
   Settings to see the 25 tools. Keep the Server ID: it names every tool. The display
   name can be changed.

## Using it (for the agent)

1. **Connect.** Call `browser_connect`. It answers at once with a one-time link
   (`chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html?...`). Give it
   to the owner only, in this conversation: it is a local capability for their
   browser, not a diagnostic to paste elsewhere.
2. **Approval.** Ask the owner to open their own Chrome, paste the link into a **new
   tab**, pick the tab to share and choose **Allow & select**. Chrome switches to that
   tab once - that is the agreed activation. `browser_tabs` never activates a tab; a popup
   a page opens can (see "Limits you must not hide"). Until the owner says they approved,
   other tools answer `BROWSER_NEEDS_APPROVAL`; nothing is queued and nothing happens later
   by itself.
   Calling `browser_connect` again while waiting returns the same link; it stops working
   when the server session ends or after 15 minutes without approval. If Chrome refuses the
   chosen tab, tools answer `BROWSER_TAB_NOT_ATTACHED` with Chrome's reason; the next
   `browser_connect` says why the last attempt ended and gives a new link.
   Keep the **same task and browser tool session alive** while the owner approves. Use a
   warm wait supported by the current role. A child that cannot wait for the owner should
   relay the pending step to its parent without finalizing; the root owner-facing task
   waits where supported. If no warm wait is available, explain that ending the task
   ends this link. A later task needs a new connection and approval.
3. **Work.** `browser_snapshot` returns the page's accessibility tree with element refs;
   act with `browser_click`, `browser_type`, `browser_fill_form` (also for checkboxes and
   radio buttons), `browser_select_option`, `browser_press_key`, `browser_navigate`.
   Action results are short: the Playwright code that ran (for example
   `await page.getByRole('button', { name: 'Save' }).click();`), the page address and title
   when they changed, and any dialog. A failed action returns its error. Call
   `browser_snapshot` to see the page afterwards. Results point at no file: a screenshot, or a
   response body from `browser_network_request` that is an image, is attached as an image;
   another binary body of at most 20 MiB is attached as an embedded resource (an MCP blob with
   its media type, named in the text with its sha256) where the host accepts binary resources
   (see "Downloads"), and otherwise, or when larger, is described and not returned; and console
   output is read with `browser_console_messages`. To give a page files,
   use `browser_file_upload` once its file chooser is open, or `browser_drop`, with `paths` or
   `files` (`{path, root, bucket, skill_name}` as `read_file` takes them): the host admits and
   copies each file, and the page gets only that copy's bytes and the original file name. The host
   checks the file, not its recipient: take a fresh `browser_snapshot` and check the page against
   the task's intended recipient before sending. To get the file a link or form downloads, call
   `browser_click` with `captureDownload: true` (see "Downloads"). For other
   pages of the same work, open background tabs with `browser_tabs` action `new` (optionally
   with a `url`); `select` changes which tab the agent acts in, not which tab the owner sees.
   To look at one of those tabs without selecting it, give `browser_take_screenshot` its
   `tabHandle` from a `browser_tabs` result (see "Request guard").
4. **Handback.** When the owner says they will do something themselves - a login, a
   code, a payment, a decision - stop sending actions. When they say they are done,
   call `browser_snapshot` before anything else: their typing, login and unsaved text
   are in the page. Never ask for a password or a code in chat.
5. **Dialogs.** An `alert`/`confirm` the page shows blocks the agent's page tools
   until someone answers it. The owner may answer it in Chrome; answer it with
   `browser_handle_dialog` only when that is clearly the agent's to decide.
6. **End.** `browser_disconnect` ends the connection when the work is done or the owner
   asks. Every tab stays open with what was typed into it. A connection that was lost
   is never re-established by itself: ask for a new approval with `browser_connect`.
   After reapproval, take a fresh `browser_snapshot` and reassess the page. A command
   sent before a lost reply may already have acted; never replay it automatically.

Only tabs opened with `browser_tabs` action `new` can be closed by the agent. The
owner's shared tab and tabs a page opened stay open.

## What the owner should know

- The connect page warns that the connection reaches the whole browser profile:
  signed-in sessions and cookies of every site, in any tab the agent opens. That is
  accurate. Other existing tabs are not attached, listed or changed.
- The connect page also shows a "bypass" token (`PLAYWRIGHT_MCP_EXTENSION_TOKEN=...`)
  that lets a Playwright client connect without this dialog. This skill never uses it:
  every connection needs the owner's approval. The owner should not share that token.
- The shared tab and the agent's tabs sit in a tab group named "Playwright ·
  Ouroboros". Dragging a tab into the group hands it to the agent; dragging it out, or
  closing the group's last tab, takes it back (the connection ends with the last tab).
- Chrome may show its own debugging notification while the extension is attached.
  Page captures do not show browser chrome. The headed check observed no viewport-height
  change on attachment; the notification's appearance and wording were not qualified.
- If the extension's background worker is stopped while a tab is shared, the connection is
  lost and Chrome keeps the extension attached to that tab, so sharing that same tab again
  fails. Another tab can be shared. No way to share that same tab again was tested. This
  was seen in headless tests after a forced stop; the worker was not stopped by 150
  seconds of idle.
- By default, agent clicks in visible tabs draw a short-lived crimson ring around the target
  for up to 1.75 s by mounting an ephemeral `<x-ob-highlight>` element on `<html>` (closed
  Shadow DOM; hidden from `browser_snapshot`, hidden before agent screenshots (a screenshot
  taken when that hiding was not confirmed comes with a note), and observable by page scripts
  while mounted). Ask Ouroboros to turn off Chrome click highlight (`setup.mjs
  highlight off`) to disable it; see [Click highlight](#click-highlight).

## Errors and what they mean

| Code | Meaning | What to do |
|---|---|---|
| `BROWSER_NOT_CONNECTED` | No connection yet. | `browser_connect`. |
| `BROWSER_NEEDS_APPROVAL` | Link given, owner has not approved. Nothing was done or queued. | Wait for the owner. |
| `BROWSER_ATTACHING` | Approved; setting up. | Call again shortly. |
| `BROWSER_TAB_NOT_ATTACHED` | The owner approved, but Chrome refused to attach the chosen tab (its answer is quoted), for example because the extension still holds an attachment from before its worker restarted. Nothing was opened instead. | Tell the owner. With a new `browser_connect` link they can share another tab. Approving the same tab again fails the same way; no way to share it again was tested. |
| `BROWSER_CONNECTION_LOST` | The generation, first observed closing layer, its time and a finite WebSocket code when available are reported. The extension's exact peer reasons `User disconnected` and `All controlled tabs detached` (the same strings in 0.4.0 and in the 0.5.0 Web Store build) have safe names; they do not establish the underlying trigger. A preceding debugger detach is shown separately; a detach or tab removal alone is not transport loss. Other peer supplied reasons outside a short exact allowlist are shown as unknown. | New `browser_connect`, then fresh `browser_snapshot` and reassess. Do not replay an action whose reply was lost. |
| `BROWSER_CONNECTION_CHANGED` | A different connection generation replaced the one used by this call. The result distinguishes refusal before dispatch from a dispatched call whose effects require checking. | After approval take a fresh snapshot; never replay an earlier action automatically. |
| `BROWSER_APPROVAL_EXPIRED` | Not approved within 15 minutes. | New `browser_connect`. |
| `BROWSER_DISCONNECTED` | Ended with `browser_disconnect`. | New `browser_connect` if needed. |
| `BROWSER_GUARD_REQUIRED` / `_INVALID` / `_NOT_ARMED` | The host's request guard is not configured (`_REQUIRED`); the host set it up without a usable address or token (`_INVALID`, reported by `browser_connect` before any link is made); or it did not confirm the route after approval (`_NOT_ARMED`). | Report it; it is a setup or host problem. |
| `BROWSER_INPUT_NOT_READY` | Chrome produced no frame for the tab; no input was sent. | Retry once later or report. |
| `BROWSER_INPUT_UNCONFIRMED` | Chrome accepted a click but the page saw no trusted event at the target. It was not sent again. | `browser_snapshot`, then decide. |
| `BROWSER_INPUT_NOT_VERIFIED` | A click's effect is unknown, and it was not repeated. The click went out once and its delivery could not be checked (the page refused the check, or the document changed, for example because the click navigated); or its attempt ended at or after the point where the click is dispatched, and the click may have reached the page in full, in part or not at all (a `browser_click` is then an error); or a `browser_click` returned without an error and with no verdict recorded for its click, as when upstream returns the call because a dialog or a file chooser opened: that result does not say whether the click was dispatched. | Do not repeat the click before looking: handle a dialog or a file chooser if one is open, then `browser_snapshot`, and decide from what the page shows. |
| `BROWSER_INPUT_ACTION_FAILED` | A click's delivery check was answered, and the click then failed, as when the navigation it started did not finish in time; upstream had already returned the call because a dialog or a file chooser opened, so that failure is in no error of the call. Said when the failure is known as the result is written: the answer stands (only a click the page confirmed is said to have reached its target), the failure's first line is quoted, and a `browser_click` is an error that keeps the rest of its result. The click was not repeated. | Handle a dialog or a file chooser if one is open, then `browser_snapshot`, and decide from what the page shows. |
| `BROWSER_TAB_CHANGED` | The tab this call was checked for closed, or stopped being current, while the host was being asked. Nothing was done, in it or in the tab current now. For a screenshot with `tabHandle`: a navigation committed in the named tab while the host was being asked, and no capture was attempted. | `browser_snapshot` to see which tab is current, then decide. A screenshot with `tabHandle` can be called again. |
| `BROWSER_TAB_HANDLE_UNKNOWN` | `browser_take_screenshot` got a `tabHandle` that names no open tab of this connection: its tab closed or was detached (also while the host was being asked), or the value is from before the last `browser_connect` or is not a handle. No capture was attempted, and no other tab was captured in its place. | `browser_tabs` `list` for the tabs and handles there are now. |
| `BROWSER_TAB_CAPTURE_WITHHELD` | A screenshot with `tabHandle` was attempted, and nothing it returned is passed on: before the result could be returned, a navigation committed in that tab (even back to the same address), the tab closed or was detached, the connection ended or changed, or the server could not remove upstream's copy of the capture. No image, and no other tab was captured in its place. | `browser_tabs` `list`, then capture again if the tab is still there. |
| `BROWSER_RECORD_ORIGIN_UNKNOWN` | A page made more redirects than are kept for checking (512 addresses per document), so its console entries cannot be judged and are withheld. | Read the page itself; a new document starts fresh. |
| `BROWSER_FILE_INTAKE_INVALID` / `_MISMATCH` / `_NAME_UNSUPPORTED` | An empty string in `paths`, or a NUL in a path or root (`_INVALID`, not sent to the host; more than 16 files or an empty `files[].path` are refused earlier by the tool's schema, and naming no file is upstream's own cancel or data-only drop); or the host's retained copy is not the size or sha256 it stated, or cannot be read (`_MISMATCH`); or a file's own name has a backslash or a control character, which this server does not give a page (`_NAME_UNSUPPORTED`; the file and its name are not changed). The host's own refusal of a file is shown verbatim. The page got nothing, and an open file chooser stays open. | Name readable files, at most 16 and 20 MiB together; report a mismatch; for an unsupported name, ask the owner how to rename or replace the file. |
| `BROWSER_GUARD_PROTOCOL` | The host's file-intake response is malformed. No file bytes reached the page. | Report the protocol mismatch; do not bypass admission. |
| `BROWSER_FILE_CHOOSER_GONE` | The file chooser closed while the host was reading the files. The page got nothing. | `browser_snapshot`, then open the chooser again if needed. |
| `BROWSER_DOWNLOAD_CAPTURE_UNSUPPORTED` | `captureDownload` on a host that did not answer `capabilities.embedded_resources: true` when the guard was armed (an older Ouroboros, or a session no task owns). Nothing was clicked or changed. | Click without `captureDownload`; say that whether Chrome saved a file is unknown until the owner checks their Chrome downloads. |
| `BROWSER_DOWNLOAD_CAPTURE_BUSY` / `_UNAVAILABLE` | `captureDownload` while another capturing click runs on this connection (`_BUSY`); or the tab could not be matched to the extension's tab, or Chrome refused the response-stage interception, whose answer is quoted (`_UNAVAILABLE`). Nothing was clicked. | Wait for the other call, or click without `captureDownload` as above. |
| `BROWSER_ARGUMENT_REFUSED` | `filename` (results come inline), `isolatedContext` (owner's profile only) or `_meta` (upstream's output options `cwd`, `raw` and `json`; results always come in the advertised form); `tabHandle` on a tool other than `browser_take_screenshot` (the tool is not run in the current tab in its place), or together with an element `target` or `element` (refs come from the current tab's snapshot). | Drop the argument. To act in another tab, select it with `browser_tabs`. |
| `CHROME_BROWSER_NOT_INSTALLED` / `_PIN_MISMATCH` / `_PATCH_FAILED` | The dependency is missing or not exactly the pinned files. | Re-enable the skill; check `setup.mjs status`. |

A refusal from the host's guard is shown verbatim (for example
`BROWSER_LOCAL_READONLY_BLOCKED: ...` for `browser_evaluate`). A request the guard
refuses fails in the page with `net::ERR_BLOCKED_BY_CLIENT`, and the tool result lists
`method origin+path: reason` for refusals during that call. The guard also decides
every address `browser_navigate` or `browser_tabs` `new` would open, before it is
opened (a new tab without a `url` opens `about:blank`): the same decision the built-in
browser makes, including for `javascript:`, `data:` and `about:` addresses, which send
no request a route could judge. Upstream Playwright itself refuses `file:` addresses.

## Input in a background tab

Upstream Playwright waits for the target to stay put across two animation frames,
and a hidden tab runs none, so its clicks time out there. This server keeps every other
upstream check - visible, enabled, not inert, scrolled into view, a clickable point,
and the hit-target test that the element itself would receive the input - and replaces
only that wait: the element's box is read twice, 60 ms apart on the server's clock. The
other states are read after that wait, as upstream reads them after its own, so a control
that stays put but turns disabled during it is not clicked.
A covered, moving, disabled or hidden target is not clicked; Playwright retries until
its 5 s action timeout and then reports why. There is no force option.

Before the first input into each document the server captures one frame of the tab and
discards it: a newly loaded hidden renderer in headed Chrome can otherwise accept input
without delivering it. After a click it asks the page whether a trusted pointer event
reached the target; if none did, the click is reported as `BROWSER_INPUT_UNCONFIRMED`
and never repeated. If that check could not be installed or read back (for example the
click navigated), the result says `BROWSER_INPUT_NOT_VERIFIED`: the click went out once
and its delivery is unknown. Checking and unchecking also verify the new state
(upstream).

A click goes out at most once per call, and it counts as sent from just before it is
dispatched. Playwright would send it again in the same call in three cases: for a checkbox
replaced right after the click that still shows the old state; after an error at or
after that point, such as Chrome failing to answer its mouse release or the modifier keys
not being restored; and when upstream's hit-target check, read back after the input, answers
anything but that the target was hit. In each the click is not repeated, and the call ends
with Playwright's timeout error instead. An attempt that ended at or after that point, before
the page's answer to the delivery check was read, is also reported as `BROWSER_INPUT_NOT_VERIFIED`,
with the first line of its failure if it failed with one (omitted when the call's output is
withheld), whichever error ends the call; a call whose time ran out while that answer was being
read is one.
That report does not say the click was sent: the click may have reached the page
in full, in part or not at all. Once the answer was read, it stands: if the click fails
later (the navigation it started does not finish in time, say), the call ends with that
error, and a click the page confirmed gets no report beside it. Upstream may have returned
the call before that, because a dialog or a file chooser opened; the failure is then in no
error of the call, and a result written once it is known says `BROWSER_INPUT_ACTION_FAILED`
(below). So after a call that ended in a timeout, take `browser_snapshot` before clicking
again. A double click is one input in this sense: neither of its two presses is sent again.

A click with `modifiers` can leave those keys held. Upstream presses them before the click and
releases them only once the click's input has returned without an error, so an attempt that
fails in between (Chrome did not answer a mouse event, say, or the call's time ran out while
the delivery check was being installed) ends with them still pressed in that tab, and mouse
and key input sent there afterwards carries them. The server sends no key by itself to release
them, and no way to release them was tested.

What comes before that point is retried as upstream retries it: the checks above, among them
the hit-target test made when upstream sets its check up (a point covered then gets no input),
and pressing modifier keys. The point itself is a one-way boundary: nothing the page says
afterwards gives the click back to a retry. That holds for the hit-target check's answer after
the input too, which does not show that the click stayed out of the page. A document holds one
such check at a time, any other pointer action in it (another call's hover, say) puts its own in
its place, and a replaced check stops nothing more yet still answers with what it saw first; a
capture listener the page put on the window earlier may see the click's events before the check
does. So when something covers the target only once the click is under way, the click is not
tried again after the cover has gone: the call ends with its timeout and
`BROWSER_INPUT_NOT_VERIFIED`, and the agent looks at the page before clicking again.

A call whose time ran out while the delivery check was being installed ends without sending
the click. Calls can overlap, and a delivery report appears only in the result of the call
that made the click. It is read once, after every wait of that call (a download capture's
included), and says what is known as the result is written. A `browser_click` is
an error when by then the page is known to have recorded no trusted event at the target
(`BROWSER_INPUT_UNCONFIRMED`), or the attempt is known to have ended at or after the dispatch
before the check was read; the error keeps what the result otherwise holds, such as an open
dialog or a capture's report and copies. Upstream returns a `browser_click` call as soon as a
dialog or a file chooser opens in its tab, whether or not its click has ended; the click may
not have been dispatched yet. A result that is not an error and holds no verdict for its click
when it is written says `BROWSER_INPUT_NOT_VERIFIED`, whether or not anything is still open by
then (the owner may have answered a dialog in Chrome meanwhile). It does not say whether the
click was dispatched or reached its target, and a verdict recorded later is given in no result,
`browser_handle_dialog`'s included. Do not repeat the click before looking: handle a dialog or
a file chooser if one is open, then take `browser_snapshot`.

A click can also fail after its check was answered, while the call it belongs to has already
been returned for a dialog or a file chooser: upstream goes on waiting for what the click
started, and that wait can end in the click's own timeout. A result written when that is known
(a download capture's wait can outlast it) says `BROWSER_INPUT_ACTION_FAILED` with the first
line of that failure, and a `browser_click` is then an error that keeps the dialog, a capture's
report and its copies. The answer to the check is not changed: a click the page confirmed is
said to have reached its target, and any other answer keeps its own report. The note is added
only to a result that is not an error already: a call that itself ended with the failure has
upstream's own error for it, unchanged and once, and a result whose output is withheld carries
none. A failure that comes after the result was written is given in no result.

## Click highlight

Enabled by default for all installs. Whenever the agent dispatches a committed pointer action
in a visible tab, the server draws a short-lived crimson ring (`#D32D43`) around the clicked
control so the owner can see where the agent acted without stealing window focus or interrupting
typing in another window.

- **What is highlighted:** `browser_click` (single and double clicks), checkbox and radio clicks
  performed by `browser_fill_form`, and the release target (`move and up`) of `browser_drag`,
  drawn only once the release has been sent (a drag whose move fails draws nothing).
  Not highlighted: `browser_hover`, `browser_select_option`, `browser_type`, text fields in
  `browser_fill_form`, synthetic `browser_drop`, non-HTML documents (SVG, XML), hidden tabs
  (`document.visibilityState !== 'visible'`), root `<html>`/`<body>` targets, tiny (`< 2 px`) or offscreen targets, and
  controls removed synchronously inside their own `click` handler before the highlight call
  reaches the page.
- **Timing and motion:** holds for 1.45 s and fades over 0.30 s (1.75 s total). With
  `prefers-reduced-motion: reduce` it skips the initial scale pulse and keeps the fade. Tracks
  scroll and resize events immediately, with a 250 ms animation-frame burst followed by a 100 ms
  position poll for layout shifts. While the target is scrolled entirely out of its frame's
  viewport the ring is hidden rather than left as a strip over other content, and it returns if
  the target scrolls back during its lifetime. Only the frame's viewport is checked: a target
  scrolled out of view inside a nested scrolling or `overflow` container keeps its ring, which
  may then cover other content of the page for the rest of its lifetime. If a control detaches asynchronously after the ring mounts,
  the ring stays at its last valid box for the remainder of its lifetime.
- **An attempt, not a confirmed effect:** for a click the highlight is requested as soon as
  Playwright starts performing the pointer input (`action.perform` has been called and its result
  is not yet known), without awaiting or delaying the click, while Playwright still holds the
  clicked element. Seeing the ring means a click was attempted there, **not** that the input
  reached the page, or even that all of it was sent, nor that the page acted on it; see
  [Input in a background tab](#input-in-a-background-tab) for delivery verdicts. For
  `browser_drag` the ring appears only after the release was sent.
- **Ephemeral DOM footprint:** the ring mounts one `<x-ob-highlight role="none" aria-hidden="true"
  inert>` host element as a child of `document.documentElement`, with a closed Shadow DOM whose
  only element, the ring, is the top-layer `popover="manual"`; the page's `::backdrop`,
  `:popover-open`, `[popover]` and `:has()` rules and its `toggle` listeners do not reach it.
  Styles are set through CSSOM (`style.setProperty`), with no `<style>` element, so strict
  `style-src 'none'` CSP does not block them; the host's `style` attribute reflects its
  declarations and can be read by the page while the host is mounted. It stays up to 1.75 s. It is removed earlier on tab
  hide, `pagehide` (including back/forward cache transitions), navigation or screenshot capture.
  On `browser_disconnect` or server shutdown the server asks each page to remove it just before
  the connection closes, without delaying that closing; if Chrome does not get the request in
  time, the ring's own 1.75 s timer in the page removes it. It does not appear in `browser_snapshot` and its
  closed shadow root cannot be read by page scripts, **but the `<x-ob-highlight>` host node
  itself is present in `<html>` while visible** and can be observed by `MutationObserver`,
  `document.documentElement.children`, `browser_evaluate`, or anti-bot scripts.
- **Agent screenshots and iframes:** before every `browser_take_screenshot` (active tab or
  `tabHandle`), the server fences new highlights and hides any active ring without redrawing it
  afterwards. It waits up to 1 s in total for that tab, including, inside the same budget, one
  animation frame (or 34 ms if none comes) in each embedded frame. A ring whose drawing
  or removal Chrome did not confirm (it mounted late, or its show timed out) is hidden again
  before each later screenshot until a removal is confirmed, the document changes or the tab
  closes. If Chrome does not confirm removal in time, a screenshot that returned an image
  carries a `### Agent click highlight` section; if Chrome returned the ring's box, the section
  gives it as it was when the ring appeared (`CSS pixels of the viewport` for main-frame targets,
  or `CSS pixels of an embedded frame` for iframe targets); that note is suppressed if the host's
  request guard withholds the result. Inside a tight `<iframe>`, the ring is clamped to
  `[1, vw - 1] × [1, vh - 1]` of the iframe viewport rather than crossing outside the frame.

### Turning click highlight off or back on

1. **Standard Ouroboros (`Connect tools`, local and Docker):** ask Ouroboros **“Turn off Chrome
   click highlight”** (or **“Turn on Chrome click highlight”**). Ouroboros runs
   `setup.mjs highlight off` / `setup.mjs highlight on` via `skill_exec` (`setup.mjs highlight
   status` reports the active setting without writing anything). This persists
   `{"clickHighlight": false}` (or `true`) in `<OUROBOROS_SKILL_STATE_DIR>/config.json` (on a
   local install, `<data_dir>/state/skills/chrome_browser/config.json`), survives skill updates,
   and takes effect on the next browser tool call without reconnecting. You can also edit that
   `config.json` file directly.
2. **Older hosts (`Import mcp.json`, unbound MCP row) or direct MCP launchers:** set
   `OUROBOROS_CHROME_CLICK_HIGHLIGHT` to `"0"` in the server's **Environment (JSON)** under
   **Settings → Advanced → MCP Servers** (`0`, `false`, `off`, or `no` disables; `1`, `true`,
   `on`, or `yes` forces enabled and takes precedence over `config.json`). Such a server does
   not read `config.json` when it has no `OUROBOROS_SKILL_STATE_DIR`, so `setup.mjs highlight off`
   does not reach it; `setup.mjs` says so in its `applies_to` line and owner steps.
3. **Shell environment variables do not reach Connect tools:** exporting
   `OUROBOROS_CHROME_CLICK_HIGHLIGHT=0` in your shell or `~/.zshrc` does **not** disable the
   highlight when Ouroboros starts this server through **Connect tools**, because Ouroboros
   scrubs unforwarded shell environment variables before spawning skill MCP servers. Use
   `setup.mjs highlight off` (or `config.json`) instead.

## Downloads

Chrome saves a download where the owner's Chrome saves downloads (or asks, if they set it to);
this server cannot change that, and Playwright never sees the download. When the agent expects a
click to start one - a link or a form that returns a file - it calls `browser_click` with
`captureDownload: true`. A copy can be returned only to a host whose guard, when armed, answered
`capabilities.embedded_resources: true` (a task owns the session and the host takes embedded
resources as binary output; that is support for the format, not a promise each copy is stored).
Without it - an older Ouroboros, or a session no task owns - the call refuses with
`BROWSER_DOWNLOAD_CAPTURE_UNSUPPORTED` before anything is changed or clicked, and a binary
`browser_network_request` body is described, as before, instead of attached. For that click only,
in the tab it acts in:

- Chrome pauses that tab's document responses once more, after their headers arrive (Fetch,
  response stage, on the tab's one debugger session, which Playwright shares). The patterns Chrome
  holds there are Playwright's own, unchanged, plus that one; afterwards Chrome gets Playwright's last
  command back exactly. Requests that Playwright routes still reach the host's guard at the
  request stage, including while Playwright changes its own interception; the unrouted cases
  below remain exceptions. If Chrome is still handing over a body when the call ends, the tab keeps
  that pattern with Playwright's latest ones until the body has come (CDP leaves undefined what
  disabling Fetch does before then); other document responses there are passed on unread meanwhile,
  and no call or disconnect waits for it.
- A successful response that declares its length, at most 20 MiB, is not sent in chunks
  (`Transfer-Encoding` overrides any `Content-Length`) and is not content-encoded is read once
  (`Fetch.getResponseBody`), then the same response is continued. It is never fetched again, failed or
  fulfilled, so Chrome gets the server's one response. Any other response is continued
  unread, since reading it cannot be bounded beforehand (Chrome hands over a whole body at once). That
  bounds what is asked for, not what a server sending more than it declared makes Chrome hold: what
  Chrome hands over is measured again, and more than 20 MiB is dropped and never returned.
  Bodies are buffered whole, not streamed. Pages loaded meanwhile are read too,
  since a file without `Content-Disposition` looks the same at that point: at most 64 responses of
  20 MiB each (1.25 GiB) in the worst case. A body is dropped, its size and sha256 kept, as soon as
  it cannot be a copy, the rest once the call has answered; a read that ends after the call stopped
  waiting keeps nothing.
- What comes back is a **copy of the HTTP response**, not Chrome's file. A response is copied when
  its request began while the call ran (its first address was seen, so every address on the way is
  known) and Chrome then received it and ended that request without showing it as a page
  (`Network.responseReceived`, then `Network.loadingFailed` with `net::ERR_ABORTED`, by that request's
  id). Chrome reports that when it hands a response to its downloads, also one it then refuses to
  save, so **a copy can come back although Chrome saved no file**. A response Chrome
  shows as a page, drops while it is held or fails otherwise is not copied, nor one whose end Chrome
  has not reported within the wait. Two such responses of one click are two copies,
  whatever their addresses, names or sizes. The address and every hop are judged by the guard, as a
  page's are, before anything of a response is returned.
- The server waits at most 15 s, less only once Chrome has ended each document request begun while
  the call ran, a response was passed on unshown or a download began, and as many downloads as such
  responses have begun and ended: a click that only loads a page waits all 15 s. A dialog or a
  file chooser that opens does not end the wait, since a copy can come while it stands open: a
  click that only opens one waits all 15 s too.

The result lists each response (method, status, address, media type) with its **copy**
(`N bytes, sha256 ...`, attached as an embedded resource `chrome-browser://download/<n>/<sha256>`
with its media type; an `image/*` type is labelled `application/octet-stream`) or why it was not
copied, and apart from them **Chrome's downloads** in that tab while the call waited, by Chrome's
name and address: `completed` or `canceled` as Chrome reported it, `still in progress` when the call
returned, or `unknown` when Chrome reported nothing. Chrome does not report which response a
download comes from, so no download is tied to a copy, even with one of each, and where Chrome
saved a file is not known here. A response still being read when the wait ends is said
apart (Chrome gets it once read; whether the click made it is not known). After a click that did not
fail, a result without a copy says that a page or a download may still come and that the click must
not be repeated. This report is about responses, downloads and the wait only: it does not say whether
the click was delivered. That is said once for the whole result, as without a capture and after the
report was written. A click the page confirmed adds nothing, unless it is known to have failed
afterwards in a call upstream had already returned for a dialog or a file chooser
(`BROWSER_INPUT_ACTION_FAILED`). That click, a click the page recorded no trusted event for, and one
whose attempt is known to have ended at or after the dispatch before its delivery check was read
each make the call an error, and the report and any copy stay in that error. A result that is
otherwise not an error, with no verdict for its click when it is written, gets the
`BROWSER_INPUT_NOT_VERIFIED` note. After a failed click the result is the error, then what had already
come if anything had, and it does not say whether the click went out.

The copies travel base64-encoded in one JSON-RPC line, about 4/3 of their size, and a line holds at
most the runtime's longest string (536,870,888 characters with 64-bit Node 24, a little over 19 copies
of 20 MiB): copies past that are listed as not attached, with size and sha256, and not returned. The
stdio client of the MCP TypeScript SDK in the pinned playwright-core refuses lines over its default
`maxBufferSize` of 10 MiB (a 12 MiB copy closed this skill's test connection); Ouroboros reads with
the Python MCP SDK's stdio client, which has no such byte bound; that does not promise how fast, or
whether, a large result arrives: the host's own transport timeout can still end the call first. Other
clients were not checked.

Not copied: downloads the page makes itself (`blob:`, `data:`; listed as Chrome reports them, no page
instrumentation), downloads in another tab or a popup the click opened (named when Chrome says
so), responses seen only in a cross-origin frame's or a service worker's session, a response whose
request began before the click, responses over the bounds above, and a link with the `download`
attribute: Chrome for Testing 156 reports its response with no network request, so neither its
addresses nor what became of it can be known. That request also carries no network
id, which Playwright continues without its route (pinned `coreBundle.js`,
`CRNetworkManager._onRequestPaused`), so the host's guard is not asked about it before it is sent;
that is not new with this capture, and only its address is judged before anything is returned. A
response the page or the owner causes in the same tab during that click (a timer, a refresh, their
own click) cannot be told apart from the agent's, and a navigation the page replaced after its
response came is copied too; each copy names its own request, address and type.
Real browser: a headed macOS run on 15 Nov 2026 (Chrome for Testing 157.0.8103.50,
Web Store extension 0.5.0 loaded unpacked) exercised this implementation with the host's actual
file intake and artifact projection, a synthetic task context and local fixtures. Upload, chooser
refusal then retry, drop, editor save/reopen, GET, POST, cookie session, redirect, 12 and 20 MiB
copies and a sandboxed link Chrome refused to save passed byte checks. A second same-address
request in another frame began during the first response's body read; the later HTML was not
returned as its file. Chunked, gzip, 21 MiB, `download`-attribute and `blob:` got no copy. The run
passed all 12 scenarios; its source responses, retained artifacts and request timings were checked
separately. Earlier failed checks and their offline re-judgment remain in the private test record.
This is not a full Main-loop or live Safety-model check. Stable Chrome, a Web Store install,
Windows, Linux, owner credentials and real third-party sites were not tested.

## Request guard

Every request that Playwright routes for the attached tabs - the agent's and the
owner's own browsing in them alike - is decided by the host's guard before it is sent.
This is a floor, not network containment.

What the agent reads follows the built-in browser's rule. Before a page tool acts in a
tab, and before any result is returned, the page's address and every redirect hop
recorded for the documents it now shows, subframes included - whoever navigated it, the
agent or the owner - go to the guard as addresses this task may read. If one is refused,
nothing is done in that page, or the result is replaced by the guard's reason; a tab title
in a tab list is judged with its tab. A hop counts until a new document really replaces the
one it led to: a 204, a download or a redirect that fails leaves the old document in the tab,
and the hop with it, and a new document clears it. This withholds what reaches the agent: a
hop's request has already been sent by then. Tab-list output is checked by the titles and addresses it contains, including empty-title tabs and tabs retained for that call after teardown or reconnection. Moving to another page or tab
(`browser_navigate`, going back, `browser_tabs`) is never refused because of the page being
left.

Closing a tab hands "current" to a neighbour, and the owner or a page can do that at any moment.
An operation on the current tab, including navigation or going back, keeps the tab it was
checked for: if that tab closes during the checks, the call ends with `BROWSER_TAB_CHANGED`
and nothing is done. Navigation can still leave a refused page; it cannot silently switch to
its neighbour. Explicit tab selection, creation and closure remain available. A result is
also judged by the tab the operation worked in and by a listed tab, even if they closed before
it returned. A close before a call makes that call's check and action apply to the neighbour.
The check cannot hold a page still: a document that commits between the check and the action
gets the action, and the result is then judged by that document.

A screenshot can name its tab instead of taking the current one. Every `browser_tabs` result
gives, under its list, a handle for each listed tab by that tab's index (`- 1: tabHandle
tab-9f1c2ab47d3e418ba9806234ab0dc58f`): the identity Playwright gives that tab's page, so it stays
with the tab while indexes shift and names nothing in a later connection.
`browser_take_screenshot` with `tabHandle` runs upstream's own screenshot on that tab's page
(the viewport, or the whole page with `fullPage`); nothing is selected or brought to front, and
no copy is kept in the server's folder. The capture is bound to what the tab showed when the
host was asked about it. Its page is judged before the capture as the current tab's is (which
is judged too, since the result can name it) and asked about afresh after it, so a host answer
that changed meanwhile counts. The image is returned only if, at a last look after the host's
last answer, the connection is the same, the tab is still open and attached,
and no navigation has committed in it since that first check: a new document in any of its
frames or a change of address, also one that came back to the same address. Otherwise there is
no image and no other tab is captured: `BROWSER_TAB_HANDLE_UNKNOWN` or `BROWSER_TAB_CHANGED`
when no capture was attempted, `BROWSER_TAB_CAPTURE_WITHHELD` when one was, and the host's own
refusal says which ("Nothing was done" or "The call ran, but its output is withheld"). A
reload, or a frame that loads meanwhile, also withholds an image the task could have read: call
again. This rests on Chrome reporting a commit before the capture that shows it, which the
tests' stand-in states and no real browser has shown here. Every other tool refuses `tabHandle`
instead of running in the current tab; it is not taken with an element `target` or `element`,
or with `filename`. Without `tabHandle` a screenshot is the current tab's, as before, including
the neighbour after a close.

Playwright keeps a tab's console entries, page errors and network requests across its
documents and returns them on request. They are judged by where they came from, not by the
page shown now: a console entry or page error by the document that made it (its address and
hops, and any subframe hop seen under it; a message's script location says nothing about
that), and a request by its own redirect chain and the document and frame that made it. A
tab's own document request belongs to the document it opens. `browser_console_messages` and
`browser_network_requests` leave out what this task may not read and say how many records they
withheld, and `browser_network_request` refuses that one record; the rest of the history stays
readable. Each address is asked once per call and asked again by the next call, so a changed
answer counts at once. A record made before this connection was watching (the moment of
approval), or a request a new tab made before Playwright reported that tab, is taken as the first
document's, however long ago that document was replaced. A record belongs to the document that was current
when Playwright delivered it, in the order of the commits. A page being left can still log or
send something while it unloads (a `pagehide` or `unload` handler, a beacon); if Chrome reports
that after the next document's commit, it is judged as the next document's. Whether Chrome does
so is not shown by this skill's tests, whose stand-in Chrome reports only what a test states: it
is a stated limit, not a known leak.

Not judged as requests:

- redirect hops (Playwright continues them without a route; their addresses are judged
  before output instead, as above, after the request went out);
- WebSockets;
- requests Playwright cannot associate with a frame or worker, and requests Chrome
  sends before the extension attached a tab (a popup's or new tab's first load; for
  such a document, for a document Chrome restores from its back/forward cache, and for the
  owner's tab as it was when shared, only the page's own address is known to the check above,
  not the hops before it);
- service-worker requests: Playwright routes them only for workers it attaches; whether
  the extension relay attaches any was not verified;
- CORS preflights go to the real server unrouted (the actual request is routed). Stock
  Playwright answers them itself with a permissive 204 while any route exists; this
  server's patch keeps the server's own CORS answer;
- what a page sends as it is being left. In one headless check (Chrome for Testing 153, the
  agent navigating from a page the host refuses to an allowed page on another site), three
  beacon POSTs from its `pagehide` and `unload` handlers reached their servers with the old
  page's `Origin`, after the new page's first requests. The guard was not asked, Chrome's
  debugger reported none of them and the record tools returned none. That is one observed
  case, not a proven leak or a rule for other navigations.

Bodies: an upload's file parts are not exposed by Chrome, so such a body is reported as
present but unreadable. Requests in the moment between attaching a tab and installing
the route are not judged; the agent cannot act in that moment.

## Limits you must not hide

- **Bounded browser checks.** Headless checks and one headed session on macOS 26.4 used
  Chrome for Testing 153, disposable profiles, local fixtures and extension 0.4.0 built
  from Microsoft's source. Hidden trusted input, inactive agent-created tabs, image delivery
  and same-page handback were observed. Headless checks also exercised redirect commitment
  and historical-record refusals. Tab-closure races were checked through Playwright's pinned
  consumers with a stand-in for Chrome, as was a screenshot of a tab named by its handle
  (whether Chrome hands over a frame of a tab that is not visible on that path was not shown: a
  capture it does not answer ends in Playwright's 5 s timeout, with no image). Those checks did not use stable Chrome, the pinned 157
  browser or the Web Store extension build; the download checks above used the Web Store build
  0.5.0. That a click is not sent again once its dispatch was reached (whatever upstream's
  hit-target check answers afterwards), that a call whose time ran out while the delivery
  check was being installed sends none and one whose time ran out while it was read back ends with
  its timeout, that a delivery report goes only to its own call, and what the result of a click
  with no verdict says, its dialog still open or already gone (release 0.5.1), was checked only on
  Playwright's pinned pointer path, mouse, page-side hit-target check, MCP tools and in-process
  channel with a stand-in page and session: no browser was made to lose an answer, to cover a target
  while it was clicked, to open a dialog or to run two pointer actions at once, and how often any of
  these happens is not known. That a capture keeps its wait under a dialog and returns a copy that
  comes meanwhile, that its report leaves the click's delivery to the result, and that a click which
  failed after its delivery check was answered is reported in a result written later, with the
  dialog and the copy kept, was checked with stand-ins for Chrome and for the click; that a click's
  own call can fail there, in upstream's wait for the navigation it started, is read from the pinned
  code. That modifier keys can stay held after a failed attempt
  is read from the pinned code and was not observed in a browser. Windows/Linux desktops,
  hardware input and real signed-in sites were not tested. The
  headed evidence includes corrected interpretation of saved focus records, not a clean pass
  of every original test assertion or proof of all possible focus changes. Release 0.6.0's click
  highlight was additionally checked in isolated macOS 26.4 Anka VM clones with Chrome for
  Testing `158.0.8127.107`, Playwright Extension `0.7.0` (unpacked Web Store CRX3), local
  loopback fixtures, DPR 1 and emulated DPR 2 (`--force-device-scale-factor=2` on Anka's 1×
  virtual display): concurrent two-window HID typing, light/dark contrast, CSP `style-src
  'none'`, browser/CSS zoom, scroll, transforms, same-origin and cross-origin OOPIFs, `50%`
  circle and `999px` pill geometry, clean `browser_take_screenshot` (active tab and `tabHandle`)
  and `browser_snapshot`, `browser_navigate_back` with real bfcache restoration (`persisted:
  true`, 0 leftover hosts), and live `setup.mjs highlight off`/`on` toggling. Those VM runs used
  the code before the last review round; its changes (the popover moved onto the ring inside the
  shadow root, the reduced-motion fade, hiding a ring scrolled out of view, drawing a drag after
  its release, hiding unconfirmed rings before later captures) were checked with stand-in pages
  and sessions and in one isolated headless browser, not in those VMs. Physical macOS
  Retina (`backingScaleFactor === 2`), real signed-in and anti-bot websites, and Windows/Linux
  desktops were not tested.
- **Popups can bring Chrome forward.** In both headless and headed CfT 153, trusted clicks
  in a hidden tab on `target=_blank` and `window.open` opened active tabs and switched the
  simulated owner's tab. In the headed session they also brought the Chrome application
  forward. `browser_tabs new` stayed inactive. This skill does not block page-opened popups,
  change the extension or switch anything back; it cannot promise uninterrupted foreground work.
- **One connection per server process.** A host timeout, restart or cold resume starts
  a new process, which needs a new approval.
- **Navigation is bounded for the host's default timeout.** A navigation gives up at 45 s, plus
  at most 5 s waiting for "load", instead of upstream's 60 s and 5 s, so under the host's default
  60 s `MCP_TOOL_TIMEOUT_SEC` the agent gets Playwright's error on a live connection. If that
  setting is lowered below about 50 s, the host's timeout comes first and the approval is lost.
  Other calls are not covered by this bound.
- **Not offered:** `browser_run_code_unsafe` (it runs arbitrary code inside this server,
  outside the guard) and `browser_close` (replaced by `browser_disconnect`).
- **Files for a page come only through the host.** `browser_file_upload` and `browser_drop`
  ask the host's file intake (at most 16 files and 20 MiB per call) and give the page the
  retained copies, never a path; this server opens no path the agent names. If the host does
  not answer the intake in the agreed form, nothing is given and the chooser stays open. Real
  headless extension checks covered Unicode/multiple files, refused-then-valid chooser reuse,
  page drop, and a PNG saved and reopened in TinyMCE 8.10.1. Its HTTP ZIP exports, captured under the
  earlier rule that tied a copy to one download, became Core task artifacts and remained readable after disconnect. These file operations require a Core
  with task-bound `file_intake` and embedded-resource artifact registration; older Core versions
  do not gain those capabilities from installing this skill: their guard refuses the intake with its
  own reason (shown verbatim; nothing reaches the page), and captures refuse before the click.
- **Child process:** the only one is Playwright's own `sw_vers -productVersion` on macOS
  when it connects (for its user-agent string). The skill starts no browser or helper.
- **Files:** a private session folder in the system temp directory, removed when the
  server exits normally (its input ends, or SIGTERM, SIGINT or SIGHUP). A killed or crashed
  server leaves the folder behind, and nothing removes it later. Upstream keeps a copy of each
  screenshot there (not of one taken with `tabHandle`), a log of the pages' console messages, and each binary response body
  read with `browser_network_request`. Results do not point at these files: they say the
  screenshot or image is attached, that a binary body is attached as a resource or is not
  returned, or that new console
  entries are read with `browser_console_messages`. Also Playwright's temporary artifacts
  folder (removed on disconnect) and, on disconnect, Playwright's attempt to delete a browser
  descriptor it never created under `~/Library/Caches/ms-playwright/b`.
- **Downloads** are not redirected: the connection sets no download folder
  (`connectOverCDP` with `noDefaults` keeps the browser's own download handling), so
  Chrome saves a page's download where it saves the owner's, never in the session folder;
  in the headless QA such files stayed after the session ended. A click's result mentions
  downloads only with `captureDownload` (see "Downloads").

## Provenance

See [`ATTRIBUTION.md`](ATTRIBUTION.md) and [`pins.json`](pins.json). The patch and its
licence notices are in [`patches/`](patches/).
