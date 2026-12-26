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
  // The compositor moves transform and opacity without a paint. Follow what
  // the viewer does not play by itself about once per frame.
  const MOVING = 16
  // The current window of each tab, or frame from another site, that lives
  // here, and the last difference between its counters.
  const roots = new Map()
  const known = new WeakSet()
  const timer = Cc['@mozilla.org/timer;1'].createInstance(Ci.nsITimer)
  let pace = 0
  let lively = 0
  const embedded = win => win.browsingContext.parentWindowContext?.isInProcess
  // Animations the viewers play, and the counters after the host's last look.
  const plays = new WeakMap()
  const followed = new WeakSet()
  function running(win) {
    const found = []
    for (const context of win.browsingContext.getAllBrowsingContextsInSubtree()) {
      // Only a frame in this process has one.
      const document = context.docShell?.domWindow?.document
      if (!document) continue
      for (const tree of [document, ...document.getConnectedShadowRoots()])
        for (const a of tree.getAnimations()) if (a.playState === 'running') found.push(a)
    }
    return found
  }
  const same = ({ anim, startTime, rate }) =>
    anim.playState === 'running' && anim.startTime === startTime && anim.playbackRate === rate
  const count = ({ windowUtils: u }) =>
    [u.animationTriggeredRestyles, u.restyleGeneration, u.framesReflowed, u.framesConstructed]
  // Reading a page where the compositor moves something repaints it once. No
  // more than that has happened if only animations got a new style.
  function echo(win) {
    const play = plays.get(win)
    if (!play) return false
    const now = count(win)
    const [moved, styled, ...laidOut] = now.map((n, i) => n - play.seen[i])
    play.seen = now
    return moved > 0 && moved === styled && !laidOut.some(Boolean) &&
      play.list.every(same) && running(win).length === play.list.length
  }
  // Shared with the scripts of the host in this process.
  Cu.getGlobalForObject(Services).remoteTabs = {
    running,
    play(win, list) {
      if (!list.length) return plays.delete(win)
      list = list.map(anim => ({ anim, startTime: anim.startTime, rate: anim.playbackRate }))
      plays.set(win, { list, seen: count(win) })
      // The end of an animation does not always cause a paint.
      for (const { anim } of list) {
        if (followed.has(anim)) continue
        followed.add(anim)
        for (const name of ['finish', 'cancel']) anim.addEventListener(name, () => win.docShell && tell(win))
      }
    },
    moving(win) {
      const played = new Set(plays.get(win)?.list.map(({ anim }) => anim))
      return running(win).some(a => a.isRunningOnCompositor && !played.has(a))
    },
  }
  const { moving } = Cu.getGlobalForObject(Services).remoteTabs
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
    if (!pace || pace > SOON) wait(SOON)
  }

  // Firefox reports no paint when only a canvas changes. It still sends the
  // new picture on, in a transaction without a paint.
  function check(root, { win, seen }) {
    if (Cu.isDeadWrapper(win) || !win.docShell) return roots.delete(root), Infinity
    if (!win.browsingContext.isActive) return Infinity
    const { lastTransactionId, paintCount } = win.windowUtils
    if (lastTransactionId - paintCount !== seen) {
      roots.set(root, { win, seen: lastTransactionId - paintCount })
      lively = Date.now() + LIVELY
      tell(win)
    }
    if (!moving(win)) return SOON
    tell(win)
    return MOVING
  }
  function look() {
    let next = Infinity
    for (const [root, state] of roots) {
      try {
        next = Math.min(next, check(root, state))
      } catch {
        // A document that is just going away must not end this for the others.
      }
    }
    // Nobody looks at a hidden tab until it is shown again.
    if (next < Infinity) wait(next === SOON && Date.now() >= lively ? QUIET : next)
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
      if (echo(target)) return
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
