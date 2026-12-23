// SPDX-License-Identifier: MPL-2.0
// Count what each tab paints and wake Python through a pipe. Nobody has to ask
// a quiet page, and a busy one is shown as soon as it changes.
const [path] = arguments
const { ctypes: C } = ChromeUtils.importESModule('resource://gre/modules/ctypes.sys.mjs')
const libc = C.open('libc.so.6')
// O_WRONLY | O_NONBLOCK. A full pipe already says everything there is to say.
const fd = libc.declare('open', C.default_abi, C.int, C.char.ptr, C.int)(path, 1 | 2048)
const write = libc.declare('write', C.default_abi, C.ssize_t, C.int, C.uint8_t.ptr, C.size_t)
const byte = new w.Uint8Array(1)
const counts = new WeakMap()
const frames = new WeakMap()
const add = (map, browser) => map.set(browser, (map.get(browser) ?? 0) + 1)
w.remoteTabChanged = browser => {
  add(counts, browser)
  write(fd, byte, 1)
}

// Runs in every page process. A frame from another site has its own.
function hook() {
  // Milliseconds between two looks at a page that just did something, how long
  // that lasts, and between two looks at a quiet one.
  const SOON = 50, LIVELY = 2000, QUIET = 250
  // The current window of each tab, or frame from another site, that lives
  // here, and the last difference between its counters.
  const roots = new Map()
  const known = new WeakSet()
  const timer = Cc['@mozilla.org/timer;1'].createInstance(Ci.nsITimer)
  let pace = 0
  let lively = 0
  const embedded = win => win.browsingContext.parentWindowContext?.isInProcess
  function tell(win) {
    while (embedded(win)) win = win.parent
    Services.cpmm.sendAsyncMessage('RemoteTabs:Painted', { context: win.browsingContext.id })
  }
  function wait(ms) {
    pace = ms
    timer.initWithCallback(look, ms, Ci.nsITimer.TYPE_ONE_SHOT)
  }
  function stir() {
    lively = Date.now() + LIVELY
    if (pace !== SOON) wait(SOON)
  }

  // Firefox reports no paint when only a canvas changes. It still sends the
  // new picture on, in a transaction without a paint.
  function check(root, { win, seen }) {
    if (Cu.isDeadWrapper(win) || !win.docShell) return roots.delete(root), false
    if (!win.browsingContext.isActive) return false
    const { lastTransactionId, paintCount } = win.windowUtils
    if (lastTransactionId - paintCount !== seen) {
      roots.set(root, { win, seen: lastTransactionId - paintCount })
      lively = Date.now() + LIVELY
      tell(win)
    }
    return true
  }
  function look() {
    let active = false
    for (const [root, state] of roots) {
      try {
        active = check(root, state) || active
      } catch {
        // A document that is just going away must not end this for the others.
      }
    }
    // Nobody looks at a hidden tab until it is shown again.
    if (active) wait(Date.now() < lively ? SOON : QUIET)
    else pace = 0
  }
  function appear(win) {
    const root = win?.docShell?.chromeEventHandler
    if (!root || embedded(win)) return
    roots.set(root, { win, seen: null })
    stir()
    if (known.has(root)) return
    known.add(root)
    // The root outlives its documents. Ask each event for the current one.
    root.addEventListener('MozAfterPaint', ({ target }) => {
      tell(target)
      stir()
    }, true)
    // Back and Forward can bring a document from memory.
    root.addEventListener('pageshow', ({ target }) => appear(target.defaultView), true)
    for (const name of ['visibilitychange', 'mousemove', 'mouseup', 'keydown', 'wheel'])
      root.addEventListener(name, stir, { capture: true, passive: true })
  }
  Services.obs.addObserver(appear, 'content-document-global-created')
}
Services.ppmm.addMessageListener('RemoteTabs:Painted', ({ data, target }) => {
  const context = BrowsingContext.get(data.context)
  const browser = context?.top.embedderElement
  // A page process speaks only for its own documents.
  if (!browser || context.currentWindowGlobal?.osPid !== target.osPid) return
  if (context.parent) add(frames, browser)
  w.remoteTabChanged(browser)
})
Services.ppmm.loadProcessScript('data:application/javascript,' + encodeURIComponent(`(${hook})()`), true)
w.remoteTabPaints = () =>
  Object.fromEntries(w.gBrowser.browsers.map(b => [b.browserId, counts.get(b) ?? 0]))
// The document of a tab does not know what its frames from other sites paint.
w.remoteTabFrames = browser => frames.get(browser) ?? 0
return fd >= 0
