# How Remote Tabs renders a page

[Run the demo](../README.md#run-it) to see the local viewer and the remote Firefox tab respond to the same input. The [host](../remote_tabs/tab.py) captures the page and the [viewer](../remote_tabs/static/surface.js) assembles the visible screen from those captures.

## Capture

Headless Firefox renders each tab at its own size and density, 1280 × 800 at 2× until a viewer or an agent sets another one. The size belongs to the tab element and the density to its page zoom, so other tabs and the window stay as they are and nothing reloads. Fixed Marionette scripts call Gecko’s snapshot and hit-testing APIs. Firefox leaves the raw BGRA pixels in memory shared with the host process. A small C library finds changed pixels and encodes PNG patches with libdeflate. If a viewer decodes a known colour exactly, the host can use lossless JPEG XL for large photographic regions. Text, transparent updates and clients without that decoder use PNG. Large full images use two horizontal bands encoded and decoded in parallel at the same density.

## Transfer

One request can run in Firefox while the previous reply crosses the network. The viewer holds further work locally and prioritizes user input and missing regions over repairs to an existing image. The two sides preserve command and reply order. An interrupted channel is discarded without retrying input.

## Changes

Firefox reports every paint through a pipe, so a quiet page costs almost nothing and a change is captured at once. The service keeps two requests from each viewer waiting, and four while a person drags something in the page. While one reply travels, the next frame of an animation is already on its way. Firefox reports nothing when a page only draws on a canvas. A counter in each page process shows it, read every 50 ms on a lively page and every 250 ms on a quiet one. A canvas that a worker draws stays unnoticed until something else changes. A repaint without a visible difference sends nothing. An endless animation that the viewer cannot play is limited to two thirds of a core and 4 MB/s after a short burst, until the next input.

## Animations

A CSS animation that only changes `transform` or `opacity` [plays in the viewer](../remote_tabs/static/play.js) at its full refresh rate. The host sends the element once as a lossless PNG with transparency, along with its keyframes and timing. These are numbers, and the viewer checks each one before it builds the animation. No style or script of the site gets there.

The host [masks the element](../remote_tabs/play.js) in its own pictures, so whatever differs between two of them is a change of the page. Firefox moves the element in its compositor and paints nothing meanwhile. A paint therefore means that something else changed, wherever that was, and the host looks at once. Looking repaints such a page as well. Its style counters tell this echo from a change, and a look every second catches a change that coincides with one.

An element stays in the pictures of the host if the viewer could show it differently. Before each picture the host paints the element’s plane over everything in black and in white, along the whole way of the animation. If anything lies above, pinned or not, some pixel is neither. The same goes for a rounded clip, a parent with its own effect, a child that also moves, an element with its own transitions, pseudo-elements and elements in frames or shadow roots. When the animation ends, the mask goes and the next picture shows where the element stopped. An agent’s picture and a viewer that cannot play always get the whole page. A page that never stops changing gets ordinary pictures too, once measuring its elements takes a quarter of the time.

## WebGL

Pages can draw with WebGL 1 and 2 if the host has `libegl1` and `libgles2` with Mesa, and Linux 7.0 or newer. Mesa draws in software in Firefox’s GPU process, never on a graphics card, with two threads. It loads when the first page asks for it. A page that hangs that process loses its drawing once a capture has waited ten seconds, and so does every other WebGL page. The tabs stay. If the process keeps failing, Firefox goes on without it and without WebGL. A host that lacks something runs Firefox as if WebGL did not exist.

Mesa compiles the shaders of web pages, and Firefox has no sandbox on Linux for the process it runs in. Firefox therefore finds [`confine.c`](../remote_tabs/confine.c) instead of Mesa. This small EGL driver locks every thread of the process, tries the lock and only then loads Mesa. Landlock (ABI 8) leaves it system libraries, fonts and little else to read, and nothing to write. Seccomp allows a list of system calls and refuses the rest, so the process cannot open connections, start programs or reach other processes. No other process gets Mesa. Somebody who takes the process over still sees, and can falsify, the pictures of all tabs, and keeps its channel to Firefox’s parent process.

## Scrolling

The native scroller tracks the full gesture. If it outruns the decoded image, the viewer keeps the nearest complete screen visible and asks Firefox for the destination. Clicks resume when the image matches the scroll position. For small floating controls the host also captures the area behind them using a temporary user stylesheet and a synchronous Gecko draw. The original document nodes stay intact.

## Prefetch

The first reply holds only the visible screen, so it arrives as early as possible. The viewer asks for the next screen as soon as the first one is drawn. The standalone host prepares it while the first reply travels. Only the very next command can use it, and only if it requests that strip. Watch-only clients never prefetch and receive a refresh hint after an agent action. For Find, Home and End, the viewer fetches the destination and its neighbors together before moving.

## Photos

Firefox starts native lazy loading up to four screens ahead. The viewer estimates delivery speed from large replies, excluding host rendering and simulated delay. On fast links the host follows a gesture as it happens, so photos can arrive with the text. On slower links it normally waits until the gesture settles, except near the end of a feed. The fifth canvas can cover more space ahead or stay behind for a quick reversal. Neither path reduces resolution.

## Corrections

Once motion stops, the host checks the visible image against the actual viewport. After a layout shift, it can reuse displaced rows and compare every pixel before sending the remainder. A dragged map is the previous picture, moved as far as the pointer. The host finds that part, both sides move it, and only the rest is sent. It watches image loads in the document and in shadow roots, including replacements that leave the layout unchanged. When a photo is already visible, the host can reference those pixels to repair a strip. The viewer rejects obsolete references and retains at most one screen of correction patches to replay on a return scroll.

## Interaction

A local target map provides immediate feedback. After capture, Firefox checks the measured rectangles and retries once if a link moved. For a click it moves the pointer, lets hover handlers run and checks the document, scroll offset and target again before dispatch. A changed target requires another click. A local editor buffers early input until Firefox confirms focus. For rich text it holds only what the system composes, sends every change in order and shows Firefox’s own result. Text and held keys that wait for the previous reply travel together. A paste uses text supplied by that gesture and Firefox’s native editor. If Copy and Paste arrive before the selection is confirmed, the viewer waits for that selection and discards the previous clipboard contents from the paste event. The host system clipboard is never used.

## Resources

The viewer keeps up to five decoded document strips, in addition to the live viewport and pinned regions. Each side caps its compressed strip history at 20 entries and 24 MiB. On detailed images the host stores green and reversible color differences in separate planes before LZ4 compression. There is no continuous video stream. Unchanged pages skip capture. A hidden tab releases distant decoded strips after three seconds, keeping enough pixels for immediate movement. After a one-second pause the host releases the capture memory and encoder buffers while retaining the current frame and compressed strips. On glibc it also returns unused heap pages to the OS. After eight seconds without a request the host marks Firefox inactive and asks it to release unused memory.
