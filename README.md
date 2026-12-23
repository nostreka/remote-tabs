# Remote Tabs

A browser tab runs in stock Firefox on Linux. A local web page handles scrolling, cursor feedback and text editing. Firefox owns the document, executes site code and checks the target before each click. The viewer receives lossless images and interaction geometry. It never loads the remote site’s HTML or scripts.

This single-user experiment supports public HTTPS pages. The standalone demo uses a temporary Firefox profile. The optional thread host keeps its own Firefox profile between runs.

## Run it

Use the same revision on both machines. The viewer needs Python 3.11 or later and a current desktop browser. The host also needs Linux, an up-to-date Mozilla Firefox build, a C11 compiler, Make, libdeflate headers and library, and the LZ4 runtime (`liblz4.so.1`). The only extra dependency for tests is Pillow.

On a Debian-family host the native packages are `build-essential libdeflate-dev liblz4-1`. For faster, smaller photographic images, add `pkg-config` and `libjxl-dev` (libjxl 0.11 or newer). The build detects them automatically. With `djxl` installed the image tests also decode a JPEG XL band independently. From the repository root on the host, build the image encoder and check the installed browser.

```sh
make
FIREFOX=/opt/firefox/firefox make test
FIREFOX=/opt/firefox/firefox make bench
```

On the viewer machine, run the following from the repository root. Replace the SSH host and paths with your own. SSH should already work without an interactive prompt. Keep remote stdout reserved for the binary channel.

```sh
python3 -m remote_tabs.viewer -- ssh -T browser-host 'cd /srv/remote-tabs && exec python3 -m remote_tabs.host --firefox /opt/firefox/firefox'
```

For a single Linux machine the equivalent command is shorter.

```sh
python3 -m remote_tabs.viewer -- python3 -m remote_tabs.host --firefox /opt/firefox/firefox
```

Open [localhost:57119](http://localhost:57119/) in a regular tab. It starts with a Polish Wikipedia article. You can also start on [Onet](http://localhost:57119/#onet), [MDN](http://localhost:57119/#mdn) or the [offline fixture](http://localhost:57119/#sample). The footer shows the remote browser version and platform. Use `--port` and `--idle` before `--` to change the viewer port and session idle timeout in seconds. Stop the viewer with Ctrl+C.

## Local per-tab socket

After `make`, start one Linux host for one user. Choose a new state directory on a trusted machine. The command creates it with mode `0700` and takes an exclusive lock.

```sh
python3 -m remote_tabs.home --state "$HOME/.local/state/remote-tabs" --firefox /opt/firefox/firefox
```

This interface is for a trusted local broker that opens one connection per tab. Older Seszat builds can use it via `SESZAT_GECKO_SOCKET`. For personal hosts connected through Fleet, use the [Browser service](#browser-service) below. Nostreka packages the embedded viewer from a pinned Remote Tabs revision. It runs in a sandboxed iframe and exchanges commands and lossless patches over a `MessagePort`.

The socket (`0600`) trusts the broker to authenticate callers, enforce control and bind the environment, thread and tab. Keep it private to the broker. Never mount it in a workspace or expose it to agents, other users or the network. The agent can inspect text and controls without rendering an image. An explicit screenshot still captures the full viewport.

For native single-choice lists, `inspect` and `snapshot` include option IDs, labels, values and selection and disabled states. The broker resolves the requested value or label and sends `select {rev, id, x, v, y, option}` with the option ID or `null` to clear the selection. Firefox checks the live control and option before changing either. A truncated list only offers the options in the reply.

For people, a `point` or a Space `key` that would open a native list returns `choices` instead of a new image: `{id, name, x, v, y, box, groups: [{label, options: [{id, label, selected, disabled}]}]}`. A `label` of `null` holds the options outside any group. Firefox never opens its own popup, and a page that cancels the click gets no list. The viewer shows the choices and answers with the same `select`, using the returned `id`, `x`, `v` and `y`. If the control or that option changed in the meantime, the reply is `moved` or `option` and nothing is selected. `select` also accepts the `frame` and `strips` of a `point`, so its reply can be a delta. `tabstop.list` marks a focused control that opens this way.

A rich text editor (`contenteditable`) is not a mirrored field. Its control has `rich: true`, `editors` lists the IDs in view, and `rich {id, box, color, selection}` in a reply describes the one with focus: the caret, its color and any selected text. After a `point`, send `insert {rev, id, text}` without a `length` to type at the caret. Firefox gives the page one key event per character. With `paste: true` the text arrives as one plain paste and can contain line breaks. `changed: true` means the page moved the focus and the rest was not typed.

`key {rev, id, key, shift, ctrl, count}` works in fields, rich text and on any focused control. It takes the arrows, Home, End, Page Up, Page Down, Backspace, Delete, Enter, Tab, Escape and Space, and with `ctrl` also a digit or a letter except C, V and X. `count` repeats a held key up to 100 times and stops if the focus moves. `tabstop` names the focused control, and `tabstop.keys` is false for a plain link or button, where arrows scroll the page.

By default each environment and thread pair gets a Firefox container. The owner can choose shared site storage for new tabs across threads. Changing this preference leaves open tabs in their original containers. The profile, persistent site data and preference survive a clean restart. A disk cache of up to 256 MB, separate for each container, makes a return to a site faster. The standalone demo keeps no cache. Live documents, drafts and history survive a viewer disconnect while Firefox keeps running. After a short interruption the embedded viewer reconnects to the existing tab. It never replays input or navigation. Restarting Firefox does not reopen those tabs. With `--service`, a tab closes after four hours without a command or a viewer, unless the owner controls it or it holds edits. Stop the host with Ctrl+C.

## Browser service

Nostreka AI can install this worker, its codecs and a verified Mozilla build with `nostreka-ai setup --role browser`. Use a separate installation and OS account per person. The desktop and each personal Seszat host reach the Browser service independently through Connect. The following command is for testing the worker with a local broker.

Add `--service` to serve one trusted Browser broker instead of per-tab connections. The broker authenticates peers, binds runs and fans out to viewers. The worker owns the live tab catalog, controllers, run fencing and a ledger of operation outcomes. All of them live in the worker process beside the Firefox handles, so a broker restart loses none of them. A restarted worker reports a new `worker` ID, and every earlier tab is gone. The state directory holds `.lock`, `gecko.sock`, the Firefox `profile` and `new-tabs`, which stores the default scope, preferred languages, IANA time zone and revision as JSON.

```sh
python3 -m remote_tabs.home --state "$HOME/.local/state/remote-tabs" --firefox /opt/firefox/firefox --service
```

Each request is one JSON line. Each gets exactly one reply frame: a big-endian `u32` with the length of the rest, a `u32` JSON length, the JSON with the request `id`, then any image data. Replies can arrive out of order. Firefox runs one operation at a time. Work for one tab stays in order. Across tabs, input from a person goes first, then agents, then images prepared ahead of a scroll. A page that is still loading holds back only the later commands for its own tab, for up to 20 seconds. Other tabs and every control change go ahead. The first line selects the connection.

- `{"op":"maintenance","action":"status|drain|release|shutdown","tabSet":"…"}` gets one reply `{liveTabs, pendingOpens, tabSet, draining}` and then the connection closes. `tabSet` is a digest of the live tab IDs. `drain` stops new opens only if no open is pending and either the worker is idle or `tabSet` still matches. Existing tabs keep working. `shutdown` replies, then quits Firefox cleanly.
- `{"id":0,"op":"hello","protocol":1,"role":"broker"}` replaces the previous broker. That connection closes, its queued work is refused and every run binding ends. The reply follows any operation still running in Gecko. A page that is still loading does not delay it. The reply includes `worker`, `lastId`, `settings`, `admission` and the `catalog`.

After `hello`, every broker request `id` must be an integer greater than `lastId`, or it is refused as `sequence`. An optional `ref` names the originating request, and a repeated `ref` is refused as `duplicate` with the recorded outcome. The ledger holds the last 16,384 changes and never stores input or page content. Tab operations name a caller in `as`: `{"role":"executor","peer","environment","thread","generation"}` or `{"role":"owner","peer"}`.

- `run {peer, environment, thread, run}` returns a fresh execution `generation`. `run: null` ends it, and `disconnect {peer}` ends all of that peer's runs. Their queued work is refused. The reply follows the operation already in Gecko.
- `open {as, url}` reserves a UUID tab and freezes its storage partition before navigation. A tab opened without `url` stays blank until a `go`. Executors only.
- `command {tab, as, generation, command}` runs one Gecko command. Plain `inspect`, `snapshot`, `attach`, `sync` without `scroll` and `strip` without `follow` are reads. Any owner device and the executor of the tab's thread may read, but only the owner device holding a private tab can see it. Every other command needs the current controller `generation`, from the current controller.
- A viewer can add `wait` (up to 10,000 ms) to a `sync` that neither scrolls nor forces a capture. If nothing changed, the service sets the request aside and answers when the page does, or `unchanged` when the time is up. It keeps no place in the queue and works for tabs in the background. A viewer that applies replies in order adds `chain`, so patches can build on a frame still on its way. Their reply names that frame in `on`. The reset reply of a host that supports this has `push: true`. Older viewers and hosts keep polling.
- Thread snapshots include visible controls inside HTTPS frames. Use their returned IDs and viewport coordinates as usual. To scroll the container at a control, send `wheel` with its ID, point, current page position, revision, frame and a signed `deltaY`, then inspect again.
- Only the controlling executor can ask for `inspect` with `includeDownloads: true`. The reply lists completed files from this tab and control period, with an opaque ID, suggested name, size, source origin and completion time. Read each file with `download {download: id, offset}` in chunks of up to 2 MiB. The service keeps the last 20 transfers per tab, limits each to 1 GiB and removes temporary files on tab close.
- `control {tab, as, controller, private, generation}` lets any owner device take over, optionally in private. Private control persists across disconnects and takeovers by other owner devices. Only the current holder can end it by handing the tab back. The change applies at once. The reply follows the operation already in Gecko, but does not wait for a page to load. A late reply reports the operation's outcome without returning its pixels or field data.
- A page's `alert`, `confirm`, `prompt` or leave question stays open until the controller answers it, and never blocks other tabs. Every reply for that tab then carries `dialog {id, type, origin, message, value}`, where `type` can also be `beforeunload` and `value` is the suggested text of a prompt. Answer with `dialog {rev, id, accept, text, frame}`. Other input gets the refusal `dialog`. A navigation dismisses the question first. A takeover hands the open question to the new controller. Closing the tab never waits for it. Browser questions such as HTTP sign-in are still dismissed.
- A page that asks for files adds `picker {id, multiple, accept}` to every reply for its tab until somebody answers. Firefox opens no window of its own. A folder input and a save dialog are cancelled at once. `upload` answers in steps, all of which need control:
  - `{step: "start", files: [{name, size, modified}], picker: id}` returns `{upload, file, offset, received}`, the place where the contents go on. The same files again return the place already reached. For files dropped by a person, send `drop {rev, x, v, y}` instead of `picker`. The page is asked first, and `drop` is refused if it takes no files there.
  - `{step: "data", upload, file, offset, data}` adds up to 64 KiB of base64, strictly in order. It never waits for Firefox and is not recorded in the ledger.
  - `{step: "attach", upload}` gives the page all files at once, with the usual events. It is refused as `offset` while any byte is missing.
  - `{step: "cancel", upload, picker}` discards the transfer, closes the picker, or both.
- One answer holds up to 500 files and 2 GiB, and the worker keeps 1 GiB of the disk free. The refusals are `files`, `size`, `space` and `multiple`. `accept` is a hint for the person's file dialog and is not enforced. An unfinished transfer ends with its run, connection or control. Its files are deleted and the page gets nothing. Attached files stay in `uploads/<tab>` under the state directory until the tab closes, because the page can read them at any time. The `hello` reply says `uploads: true`.
- A page that calls `navigator.credentials` for a passkey or a security key waits for the owner who holds its tab. A worker advertising `signIn: true` in `hello` then adds `passkey {id, type, url, conditional, clicked, options}` to that owner's replies, with `options` as in WebAuthn's JSON form. `clicked` tells whether a person's input on the page caused the request. Others only see `{type, url}`. Answer with `passkey {id, credential}`, the credential's JSON form, or `passkey {id, error}`. The answer reaches only the document that asked. Without one, the page is refused after the time it set, between one and ten minutes, or five by default. A conditional request is reported to the holder alone and may stay unanswered. The worker never holds a key.
- Under private control, replies with an image describe the sign-in fields in view as `login {url, sure, fields: [{id, kind, type, name, htmlId, autocomplete, label}]}`, never their values. If a page shows several forms, only one is described, first of all one with a password. `sure` is false if the page only seems to ask for an address. `login {rev, values: [{id, text}], submit}` fills them with real input and presses Enter in the last one. It needs `loginEditor: "codepoints"`.
- A viewer with a masking editor sets `loginEditor: "codepoints"` on each Gecko command. Only the private holder can use `insert {rev, id, length, start, end, text, paste}`. A masked field uses one bullet per Unicode code point. Firefox checks the focused field and its current length, then converts the offsets to UTF-16 for the native editor. The viewer sends a change with selection offsets, or the text from one paste. Focus replies expose length and selection without the field value. A segmented code can advance to an adjacent empty code box if the site moves focus there. Input is never retried after a disconnect.
- Card fields marked with `autocomplete="cc-…"` also require private control and `loginEditor: "codepoints"`. A shared hover reports `hit {blocked: true, card: true}`. A click refused at such a field reports `privateCard`. In private, use ordinary editing and list commands. A field masked by the site uses `insert` instead, with `login: "otp"` for a masked security code. On shared reads Firefox paints bullets in card fields. For `cc-number` values with at least 12 digits, the worker also masks copies in the same document’s text, title and control names, ignoring spaces and hyphens.
- `reopen {tab, as}` loads the address of a lost tab in a new tab with a new ID, in the same thread and storage partition. Owners only. A tab the owner held starts under the control of the device that asks, and a private one starts private. Repeating the request returns the same new tab. It is refused as `expired` if the address is no longer saved.
- A worker advertising `describe: true` in `hello` accepts `range {describe: true, rev, frame, y, x, v, endX, endY}` from the owner holding a non-private tab. Equal endpoints describe the element. Dragging describes text without changing the selection. The reply includes viewport `rects` and `description {id, selector, frames, tag, text, box, redacted}`. The frame selectors run from the outermost to the innermost. The ID is for comparing picks only. Agents use a fresh snapshot to find the control again. A changed viewport is refused. A pick can identify a protected field by its label and selector, never its value. A crop containing a protected field or masked card text sets `redacted` so the viewer omits the thumbnail. Picking creates a local draft and grants no access.
- `close {tab, as, generation}` is open to any owner device. An executor can close only while it controls the tab.
- `settings {revision, scope?, languages?, timeZone?}` is owner-only and conditional on the revision. `languages` is an ordered list of up to 16 BCP 47 language tags and `timeZone` is an IANA name or `null`. Both take effect with the next tab. Open tabs keep their time zone, and Firefox ignores an unknown one. The owner's desktop browser controls both through its own language setting and time zone. `catalog` and `outcome {of | ref}` complete the set.

A tab has edits once text, a choice or a file went into a field or a rich text editor of its current page. Emptying the field, submitting its form or loading another page ends that. At the four-hour limit the worker asks Firefox once more, and without an answer a tab with edits stays. Edits inside a frame count until the main page changes.

The `tabs` file (`0600`) in the state directory holds the address, thread, storage partition and last controller of every live tab, and of up to 100 tabs that expired or were lost in a restart, for 30 days. Closing a tab deletes its entry. Addresses never appear in the catalog.

A tab record holds its `tab`, host `peer`, `environment`, `thread`, storage `partition`, `controller`, `owner`, `private`, `generation`, `state`, `origin`, `title`, `edited` and catalog `version`. In the `catalog` each one also has `idle`, the seconds since its last use. It never holds a path or query. Refusals name the reason: `revoked`, `controller`, `private`, `stale`, `expired`, `empty`, `busy`, `updating`, `sequence`, `duplicate`, `request`, or a Gecko check. Changes also report `outcome`: `done`, `refused` or `unknown`. An unknown outcome means Firefox may have acted, and the worker never retries it.

## Open a standalone viewer in a thread

Use the working environment's own loopback port. Start a separate viewer per thread from the repository root, with the same revision on the Linux host. An ephemeral port keeps the demo undisturbed.

```sh
python3 -m remote_tabs.viewer --thread --port 0 -- python3 -m remote_tabs.host --firefox /opt/firefox/firefox
```

For a separate Linux host, keep the viewer in the working environment and replace the command after `--` with the SSH command above. To open a public HTTPS page immediately, add `--url-stdin` before `--` and supply one URL line on standard input. This keeps the destination out of process arguments and the preview URL. The viewer serves it to the local page, where it is visible in the address bar and shared snapshots. Never supply credentials or private URLs.

Use `preview_open` in the same thread with the printed port substituted for `57120` below. The `agent` profile selects the approved native desktop browser even when the host also provides a server browser. Keep the same preview tab for both participants. A second viewer session would replace the first.

```json
{"profileId":"agent","target":{"kind":"environment-port","protocol":"http","port":57120,"path":"/"},"reuseExistingTab":false}
```

Without an initial URL the host starts only after someone submits **Adres strony HTTPS**. The thread viewer ignores shortcuts and fragments. The owner can scroll, select, copy, paste, use Find and navigate as in the demo. The canvas fits the available width with the same 1280 × 800 remote viewport and local scaling.

With the owner's existing permission, use `preview_snapshot` for text and controls, then `preview_act` with the returned `aria-ref`. Use **Przewiń w dół** or **Przewiń w górę** to move the inner scroller. To type, click **Edytuj: …**, wait for **Tekst w zdalnym polu**, then take a fresh snapshot and type into that editor. Enter works in ordinary single-line fields. Check the next snapshot for the result. If the target changed or focus was lost, inspect again before acting. A successful local click alone does not confirm a remote action.

Thread mode sends a bounded text sample and up to 130 named controls from the current viewport. Overlapping, partially clipped, unlabeled, embedded or custom controls and complex text may be missing. The projection uses the same checked clicks and editor as the canvas. It adds no script execution interface, profile sharing or new listener. Stop the viewer with Ctrl+C after closing the preview.

## Try it

- Scroll the article quickly, reverse direction and follow a link. Use the viewer’s back button to return. Home and End jump to the beginning and end of the document.
- Turn on **+120 ms** to add a nominal 60 ms before each request and 60 ms after the response. The footer reports the last image update, including transfer and decode. Local scroll frames and keystrokes have their own timing.
- Press Tab or Shift+Tab to move through the page’s controls. Enter follows a focused link or activates a button. Space activates a focused button. On a native list, Enter, Space and the up and down arrows open it. Type to find an option, press Enter to choose or Escape to close. Escape clears the keyboard highlight, then Shift+Tab returns to the viewer toolbar.
- In a rich text editor, type, select, paste and use Ctrl/⌘ with A, B, I, K, U, Y or Z. Other shortcuts stay with your browser.
- Use the magnifier or Ctrl/⌘+F to find text. Enter and Shift+Enter move through matches. Drag across text or double-click a word in a paragraph. Use Ctrl/⌘+C to copy plain text.
- Choose **Próba**. Paste multiple lines into the notes field or type in the search box. **Przesuń treść** inserts and removes a banner. The two buttons that trade places on hover exercise the stale-click check.

## How it works

- **Capture.** Headless Firefox renders a 1280 × 800 CSS viewport at 2× density. Fixed Marionette scripts call Gecko’s snapshot and hit-testing APIs. Firefox leaves the raw BGRA pixels in memory shared with the host process. A small C library finds changed pixels and encodes PNG patches with libdeflate. If a viewer decodes a known colour exactly, the host can use lossless JPEG XL for large photographic regions. Text, transparent updates and clients without that decoder use PNG. Large full images use two horizontal bands encoded and decoded in parallel at the same density.
- **Transfer.** One request can run in Firefox while the previous reply crosses the network. The viewer holds further work locally and prioritizes user input and missing regions over repairs to an existing image. The two sides preserve command and reply order. An interrupted channel is discarded without retrying input.
- **Changes.** Firefox reports every paint through a pipe, so a quiet page costs almost nothing and a change is captured at once. The service keeps two requests from each viewer waiting. While one reply travels, the next frame of an animation is already on its way. A repaint without a visible difference sends nothing. An endless animation is limited to two thirds of a core and 4 MB/s after a short burst, until the next input.
- **Scrolling.** The native scroller tracks the full gesture. If it outruns the decoded image, the viewer keeps the nearest complete screen visible and asks Firefox for the destination. Clicks resume when the image matches the scroll position. For small floating controls the host also captures the area behind them using a temporary user stylesheet and a synchronous Gecko draw. The original document nodes stay intact.
- **Prefetch.** The first reply holds only the visible screen, so it arrives as early as possible. The viewer asks for the next screen as soon as the first one is drawn. The standalone host prepares it while the first reply travels. Only the very next command can use it, and only if it requests that strip. Watch-only clients never prefetch and receive a refresh hint after an agent action. For Find, Home and End, the viewer fetches the destination and its neighbors together before moving.
- **Photos.** Firefox starts native lazy loading up to four screens ahead. The viewer estimates delivery speed from large replies, excluding host rendering and simulated delay. On fast links the host follows a gesture as it happens, so photos can arrive with the text. On slower links it normally waits until the gesture settles, except near the end of a feed. The fifth canvas can cover more space ahead or stay behind for a quick reversal. Neither path reduces resolution.
- **Corrections.** Once motion stops, the host checks the visible image against the actual viewport. After a layout shift, it can reuse displaced rows and compare every pixel before sending the remainder. It watches image loads in the document and in shadow roots, including replacements that leave the layout unchanged. When a photo is already visible, the host can reference those pixels to repair a strip. The viewer rejects obsolete references and retains at most one screen of correction patches to replay on a return scroll.
- **Interaction.** A local target map provides immediate feedback. After capture, Firefox checks the measured rectangles and retries once if a link moved. For a click it moves the pointer, lets hover handlers run and checks the document, scroll offset and target again before dispatch. A changed target requires another click. A local editor buffers early input until Firefox confirms focus. For rich text it holds only what the system composes, sends every change in order and shows Firefox’s own result. Text and held keys that wait for the previous reply travel together. A paste uses text supplied by that gesture and Firefox’s native editor. If Copy and Paste arrive before the selection is confirmed, the viewer waits for that selection and discards the previous clipboard contents from the paste event. The host system clipboard is never used.
- **Resources.** The viewer keeps up to five decoded document strips, in addition to the live viewport and pinned regions. Each side caps its compressed strip history at 20 entries and 24 MiB. On detailed images the host stores green and reversible color differences in separate planes before LZ4 compression. There is no continuous video stream. Unchanged pages skip capture. A hidden tab releases distant decoded strips after three seconds, keeping enough pixels for immediate movement. After a one-second pause the host releases the capture memory and encoder buffers while retaining the current frame and compressed strips. On glibc it also returns unused heap pages to the OS. After eight seconds without a request the host marks Firefox inactive and asks it to release unused memory.

`make bench` runs the bundled fixture through the host without an external site. It reports elapsed time and encoded response bytes for the first screen, hover, click, prefetch, scroll correction and stationary polling. It excludes browser startup, network time and client display. Compare builds on the same machine and Firefox version.

## Boundaries

The standalone viewer binds to IPv4 loopback and checks Host and Origin. Its disposable host speaks a framed protocol over trusted standard input and output. The demo shuts down the browser on page close. In `--thread` mode the viewer checks in every two minutes and can reattach after a reload without losing the document. By default the disposable host expires after ten minutes without requests or check-ins. Its profile, downloads and capture files are temporary. The dedicated host has a separate lifetime and closes individual tabs on a broker request.

Use an isolated, trusted host. The browser has its own profile and a filtering proxy for public HTTPS destinations on port 443. These controls do not replace OS isolation or a network policy. Marionette runs with privileged system access inside Firefox. Never point it at a personal profile or expose the viewer or control channel to a network.

The standalone host and viewer were tested on Mozilla’s stock Firefox 153.9.0 ESR, 162.0.1 and 163.0b6 binaries. The dedicated host was tested with Firefox 162.0.1 and 162.0.2 on Linux. No engine patches or browser binaries are included. Use an up-to-date release and run the tests on upgrades because the privileged Gecko interfaces can change.

Only the Browser service with private control enables password, one-time-code and payment card fields. The standalone demo and per-tab socket leave them disabled. Private control hides the page from agents and other viewers. Trust the remote Firefox host and the site with anything you enter. Tabs that share storage can still share a sign-in. Check what is visible before handing the page back, especially if a site displays a code or reveals a password. A site can show card details outside the marked fields, for example in an order summary or an image.

The viewer supports ordinary text, search, URL, telephone, email and multiline fields. You can point, click, scroll and type inside visible HTTPS frames, including nested frames and frames from another site. Firefox rechecks each frame and the target before clicking. Private login works there with the same restrictions as on the main page. Folder uploads, video and audio are outside this version. The standalone viewer cannot use your device’s passkeys. Search covers up to 500 matches in the main document flow. Sticky surfaces and hover predictions can briefly lag on highly dynamic layouts. A fast jump beyond prefetched content still needs a network round trip.
