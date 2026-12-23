// SPDX-License-Identifier: MPL-2.0
// A person's drag. The page gets it with the button really held down, unless
// it starts on something that the page leaves alone. Then it selects text.
// The document that got the press keeps the state and lets go by itself,
// whatever happens to the viewer, the connection or the worker.
const HOLD_MS = 3000
// A page can take long over each move. Skip to the newest one after this time.
const TRAIL_MS = 25

function grab(q) {
  if (q.step === 'start') {
    store.held?.release()
    return press(q)
  }
  const { held } = store
  if (held?.id !== q.hold) return { refused: 'hold' }
  if (q.step === 'cancel') return held.release()
  const reply = held.move([...(q.path || []), [q.x, q.v]])
  return q.step === 'end' ? held.end() : reply
}

function press(q) {
  const { x, v } = q
  const el = at(x, v)
  // An editor keeps its own selection. Never press on what a click may not touch.
  if (hit(x, v).blocked || editable(control(action(el))) || el.isContentEditable) return selectWith(q)

  const path = []
  for (let node = el; node; node = parent(node)) path.push(node)
  const style = getComputedStyle(el)
  const picture = /^(img|picture|video)$/.test(el.localName)
  let taken =
    style.userSelect === 'none' ||
    /^(grab|grabbing|move|all-scroll|.*-resize)$/.test(style.cursor) ||
    // A canvas, a slider or a handle has nothing to select.
    (!picture && !el.textContent.trim())

  const targets = [window, document, ...path]
  const before = moveListeners(targets)
  const held = hold(q)
  const probe = new window.AbortController()
  const watch = (type, handle, capture = false) =>
    window.addEventListener(type, handle, { capture, mozSystemGroup: true, signal: probe.signal })
  for (const type of ['mousedown', 'selectstart', 'pointermove', 'mousemove'])
    watch(type, event => (taken ||= event.defaultPreventedByContent))
  // A page that prevents pointerdown gets no mousedown at all.
  let arrived = false
  watch('mousedown', () => (arrived = true), true)
  // An element that handles touch itself counts only if the press reaches it.
  // A popup on a map keeps its text to itself.
  path.find(node => fingers(getComputedStyle(node)))
    ?.addEventListener('mousedown', () => (taken = true), { signal: probe.signal })
  let keep = false
  try {
    held.press()
    held.move([[q.endX, q.endY]])
    if (held.asked) return interrupted('dialog')
    if (store.held !== held) return interrupted('changed')
    taken ||= !arrived || held.refusedNative || moveListeners(targets) > before ||
      path.some(node => node.isConnected && node.hasPointerCapture(utils.DEFAULT_MOUSE_POINTER_ID))
    // Links and images start a drag session of Firefox. That is not for the page.
    keep = taken && !held.native
    if (keep) return { taken, cursor: getComputedStyle(el).cursor }
    // The page may follow without a sign. Take its pointer back before letting go.
    held.move([[x, v]])
  } finally {
    probe.abort()
    if (!keep) held.release()
  }
  return selectWith(q)
}

const moveListeners = targets =>
  targets.reduce((n, target) => n + Services.els.getListenerInfoFor(target)
    .filter(l => !l.inSystemEventGroup && /^(mouse|pointer)move$/.test(l.type)).length, 0)

// Select from the start of the drag to the pointer, without pressing anything.
function selectWith(q) {
  const { x, v } = q
  let to
  const select = op => (Math.abs(scrollY - q.y) > 0.25 ? { refused: 'moved' } : selection({ op, x, v, ...to }))
  const release = () => {
    store.held = null
    return {}
  }
  const move = points => {
    const [endX, endY] = points.at(-1)
    to = {
      endX: Math.min(Math.max(endX, 0), innerWidth - 1),
      endY: Math.min(Math.max(endY, 0), innerHeight - 1),
    }
    return select('range')
  }
  const end = () => {
    release()
    const selected = select('drag')
    // A rich editor reads a new selection only after Firefox reports it.
    return selected.rich ? settled().then(() => selected) : selected
  }
  store.held = { id: q.hold, move, end, release }
  return { taken: false, ...move([[q.endX, q.endY]]) }
}

// Hold the button down at one point and let go in every case.
function hold(q) {
  const over = new window.AbortController()
  const timer = Cc['@mozilla.org/timer;1'].createInstance(Ci.nsITimer)
  const wait = () => timer.initWithCallback(held.release, HOLD_MS, timer.TYPE_ONE_SHOT)
  const held = {
    id: q.hold,
    x: q.x,
    v: q.v,
    // Whether the page asked something, and whether it still waits for the answer.
    asked: false,
    waits: false,
    // The document goes away. There is no later.
    gone: false,
    press() {
      wait()
      if (store.pointer?.x !== held.x || store.pointer.v !== held.v) mouse('mousemove', held.x, held.v)
      store.pointer = null
      // Firefox generates a click on release unless both have count zero.
      mouse('mousedown', held.x, held.v, 1, 0)
    },
    move(points) {
      wait()
      const late = performance.now() + TRAIL_MS
      for (const [i, [x, v]] of points.entries()) {
        if (held.asked) return interrupted('dialog')
        if (store.held !== held) return interrupted('changed')
        if ((x === held.x && v === held.v) || (i < points.length - 1 && performance.now() > late)) continue
        Object.assign(held, { x, v })
        mouse('mousemove', x, v, 1)
      }
      return {}
    },
    end() {
      if (held.asked) return interrupted('dialog')
      held.release()
      // The page may have selected text by itself.
      const text = window.getSelection()?.toString().slice(0, 32000).toWellFormed()
      return { focus: field(true), tabstop: tabstop(), rich: richState(), ...(text && { selection: text }) }
    },
    release() {
      // A page that waits for an answer takes no input. The answer brings us back.
      if (store.held !== held || (held.waits && !held.gone)) return {}
      // The page may answer the mouseup by removing this very frame.
      store.held = null
      try {
        mouse('mouseup', held.x, held.v, 0, 0)
      } catch {
        // A frame that the page has hidden takes no input either. Try again later.
        if (!held.gone) {
          store.held = held
          wait()
          return {}
        }
      }
      timer.cancel()
      over.abort()
      return {}
    },
  }
  const { signal } = over
  window.addEventListener('pagehide', () => {
    held.gone = true
    held.release()
  }, { capture: true, signal })
  window.addEventListener('dragstart', event => {
    // Firefox would take over the pointer in its own drag session.
    if (event.defaultPreventedByContent) held.refusedNative = true
    else held.native = true
    event.preventDefault()
  }, { mozSystemGroup: true, signal })
  const chrome = window.docShell.chromeEventHandler
  chrome.addEventListener('DOMWillOpenModalDialog', () => (held.asked = held.waits = true), { capture: true, signal })
  chrome.addEventListener('DOMModalDialogClosed', () => {
    held.waits = false
    // After the handler that asked, if it was one of ours.
    Services.tm.dispatchToMainThread(held.release)
  }, { capture: true, signal })
  return (store.held = held)
}
