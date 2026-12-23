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
  const roots = new Map()
  const handlers = new WeakSet()
  const timer = Cc['@mozilla.org/timer;1'].createInstance(Ci.nsITimer)
  let pace = 0
  let lively = 0
  const tell = win =>
    Services.cpmm.sendAsyncMessage('RemoteTabs:Painted', { context: win.browsingContext.id })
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
  function look() {
    let active = false
    for (const [win, seen] of roots) {
      if (Cu.isDeadWrapper(win) || !win.docShell) {
        roots.delete(win)
        continue
      }
      if (!win.browsingContext.isActive) continue
      active = true
      const { lastTransactionId, paintCount } = win.windowUtils
      if (lastTransactionId - paintCount === seen) continue
      roots.set(win, lastTransactionId - paintCount)
      lively = Date.now() + LIVELY
      tell(win)
    }
    // Nobody looks at a hidden tab until it is shown again.
    if (active) wait(Date.now() < lively ? SOON : QUIET)
    else pace = 0
  }
  Services.obs.addObserver(win => {
    if (!win.docShell || win.browsingContext.parentWindowContext?.isInProcess) return
    roots.set(win, null)
    stir()
    const handler = win.docShell.chromeEventHandler
    if (!handler || handlers.has(handler)) return
    handlers.add(handler)
    handler.addEventListener('MozAfterPaint', () => {
      if (win.docShell) tell(win)
      stir()
    }, true)
    for (const name of ['visibilitychange', 'mousemove', 'mouseup', 'keydown', 'wheel'])
      handler.addEventListener(name, stir, { capture: true, passive: true })
  }, 'content-document-global-created')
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
