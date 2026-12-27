# Remote Tabs

**A remote Firefox tab with local scrolling and typing.** The site runs in unmodified Firefox on Linux. Your browser displays lossless images of the page and handles scrolling and text entry without loading the site’s HTML or JavaScript.

Try the [offline demo](#run-it) with **120 ms of added latency**. Type in the search box and you’ll see your words twice. The letters appear locally as you type. A moment later, the page echoes them back from Firefox.

With a browser integration like Nostreka’s, you can [sign in to the remote tab](#sign-in-from-your-own-device) using a passkey, a hardware security key or 1Password on your own computer.

## Run it

Start on one Linux machine or [connect over SSH](#run-over-ssh). For a local demo you need Python 3.11+, a current Firefox build from Mozilla, a desktop browser for the viewer, a C11 compiler, Make, libdeflate headers and the LZ4 runtime. On Debian or Ubuntu, install `build-essential libdeflate-dev liblz4-1`.

Run these commands from the repository root with `firefox` on your `PATH`.

```sh
make
python3 -m remote_tabs.viewer -- python3 -m remote_tabs.host
```

If Firefox is elsewhere, append `--firefox /path/to/firefox` to the second command.

Open [localhost:57119/#sample&lang=en](http://localhost:57119/#sample&lang=en) to explore Ridgeline, the bundled hiking guide to the Silesian Beskids. The demo uses a temporary profile. Keep the viewer on loopback and use a [trusted, isolated host](#boundaries). Stop it with Ctrl+C.

## Try it

Turn on **+120 ms** in the toolbar. This adds 60 ms each way, even with both browsers on one machine.

1. **Type** in **Search the guide**. Watch the green text below the search box catch up. The footer shows the size and elapsed time of the last image update, including transfer and decoding.
2. Click **Button A** as soon as you move onto it. The page puts **Button B** over A on hover. If you click while you still see A but Firefox finds B, it [rejects the click](tests/test_gecko.py#L315-L319). Move away and try again. Wait until you see B, then click it. The page should say **Clicked B**.
3. **Scroll** down a few cards and reverse direction. Your browser scrolls through parts of the page it already has. Jump beyond them and the viewer holds the nearest complete screen and pauses clicks until the destination arrives.

Try a live page on [Wikipedia](http://localhost:57119/), [MDN](http://localhost:57119/#mdn) or [Onet](http://localhost:57119/#onet). Choose **Sample** to return.

<details>
<summary>More things to try</summary>

- Choose **Toggle banner** to add or remove a banner and watch the layout shift. Paste several lines into the notes field.
- Use Home and End to jump through a document. Find text with Ctrl/⌘+F and move between matches with Enter or Shift+Enter. Double-click a word or drag to select text, then copy with Ctrl/⌘+C.
- Use Tab and Shift+Tab to move between controls. Enter follows a link. Enter or Space activates a button. On a drop-down list, Enter, Space or an arrow opens the list. Type to find an option, then press Enter to select it or Escape to close.
- In a rich text editor, try Ctrl/⌘ with A, B, I, K, U, Y or Z. Other shortcuts stay with your browser.

</details>

## How it works

Firefox sends the viewer a map of the text and controls alongside the pixels. That lets the viewer change the cursor, start editing a field and identify the target of a click before the next image arrives.

- A [small C library](remote_tabs/pixels.c) compares snapshots in shared memory and encodes changed regions as PNG or lossless JPEG XL. There’s no continuous video stream.
- The [viewer](remote_tabs/static/surface.js) fetches the next screen ahead of time. When you stop scrolling, the host compares what you see with the live page and sends corrections for changes such as a late-loading photo.
- The [local editor](remote_tabs/static/editor.js) buffers keystrokes in ordinary fields until Firefox confirms focus. Rich text editors show Firefox’s own result. For clicks, [Firefox rechecks the target](remote_tabs/controls.js) after the page’s hover handlers run.

[Read about capture, prefetching and image reuse](docs/rendering.md).

## Sign in from your own device

In the [Nostreka desktop browser](https://github.com/nostreka/nostreka/blob/main/overlay/src/zen/urlbar/NostrekaRemoteSignIn.sys.mjs), you can take over an agent’s tab, sign in and hand the same tab back. This requires an app that integrates with the [Browser service](docs/integration.md#browser-service). The standalone demo doesn’t support these flows.

**Passkeys and hardware security keys.** Remote Tabs [forwards the site’s WebAuthn request](remote_tabs/passkeys.js) to your device. Choose a passkey from a browser extension or touch a USB security key plugged into your computer. Remote Tabs returns the WebAuthn response only to the document that requested it. The private key stays with the authenticator.

**Password managers.** Under private control, Firefox describes the [sign-in fields](remote_tabs/login.js) without their values. Nostreka builds a local form at the site’s address so an extension like 1Password can recognize the site and autofill it. When you submit, the values go to remote Firefox to complete the sign-in.

**Without you.** An integration can also [fill in a login itself](docs/integration.md#browser-service) when an agent’s page asks for one. The login goes only to the exact site that was asked for, and neither the agent nor a viewer sees it.

Private control hides the tab from agents and other viewers. Check the site address before signing in and review what’s visible before handing the tab back. Only submit passwords or codes to a host you trust.

## Run over SSH

Build with `make` on the Linux host. Use the same revision on both machines. The viewer machine only needs Python 3.11+ and a current desktop browser. Run this from the viewer’s repository root, substituting your host and paths.

```sh
python3 -m remote_tabs.viewer -- ssh -T browser-host 'cd /srv/remote-tabs && exec python3 -m remote_tabs.host --firefox /opt/firefox/firefox'
```

SSH must work without prompting. Keep remote stdout reserved for the binary channel. Set `--port` or `--idle` before `--` to change the viewer port or idle timeout in seconds.

## Tests and benchmarks

The tests need Pillow with WebP support and the `openssl` command. For optional JPEG XL support, install `pkg-config` and `libjxl-dev` (libjxl 0.11+) before building. With `djxl` installed, the tests also decode a JPEG XL band independently.

```sh
make test
make test-latency
make bench
```

`make test` runs up to eight tests at once, one for every two cores. On a busy machine set `JOBS`, for example `make test JOBS=2`. A test that fails is run again alone, and only then counts as failed.

The WebGL tests need `libegl1`, `libgles2` and Linux 7.0, and are skipped without them. On an older, throwaway machine `WEBGL_WITHOUT_LOCK=1` runs `tests/test_webgl.py` with an unlocked Mesa, to try a new Firefox. The lock itself is in `tests/test_confine.py`.

Set `FIREFOX=/path/to/firefox` for any Make target if needed. `make test` checks that changes wake a waiting viewer before the fallback poll and that large forms can be searched and time out safely. Run `make test-latency` on an idle machine to check the elapsed time budgets for those same cases with the normal polling interval.

`make bench` runs the bundled fixture through the host without an external site. It reports elapsed time and encoded response bytes for the first screen, hover, click, prefetch, scroll correction and stationary polling. It excludes browser startup, network time and client display. Compare builds on the same machine and Firefox version.

## Boundaries

Remote Tabs is a single-user experiment. Its filtering proxy allows public HTTPS destinations on port 443. Marionette runs with privileged access inside Firefox. Isolate the host and enforce a network policy. Never point it at a personal profile or expose the viewer or control channel to the network.

You can click, scroll and type inside nested and cross-origin HTTPS frames. The demo disables password, one-time code and payment card fields. Video, audio and folder uploads are unsupported. Find covers up to 500 matches in the main document. Sticky elements and hover effects can briefly lag on dynamic pages.

The standalone host and viewer were tested on Mozilla’s stock Firefox 153.9.0 ESR, 162.0.1, 162.0.2 and 163.0b6 binaries. The dedicated host was tested with Firefox 162.0.1 and 162.0.2 on Linux. No engine patches or browser binaries are included. Use an up-to-date release and run the tests on upgrades because the privileged Gecko interfaces can change.

<a id="local-per-tab-socket"></a>
<a id="browser-service"></a>
<a id="open-a-standalone-viewer-in-a-thread"></a>

## Integration guide

- [Browser service](docs/integration.md#browser-service) for persistent profiles, sign-in and control handoffs
- [Local per-tab socket](docs/integration.md#local-per-tab-socket) for a trusted broker
- [Standalone viewer in a thread](docs/integration.md#open-a-standalone-viewer-in-a-thread) for a shared Seszat preview
