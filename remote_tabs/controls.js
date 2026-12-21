// SPDX-License-Identifier: MPL-2.0
// Installed in a per-document Marionette system sandbox. No page script is evaluated.
const [request] = arguments
const utils = window.windowUtils
let root = document.scrollingElement || document.documentElement
const revision = () => window.windowGlobalChild.innerWindowId
const round = v => Math.round(v * devicePixelRatio) / devicePixelRatio
const parent = el => el.assignedSlot || el.parentElement || el.getRootNode()?.host
const rect = r => [r.x, r.y, r.width, r.height].map(round)
const selector = [
  'a[href]',
  'button',
  'label',
  'input',
  'textarea',
  'select',
  'summary',
  '[onclick]',
  '[role="button"]',
  '[role="link"]',
  '[role="tab"]',
  '[role="menuitem"]',
  '[role="option"]',
  '[role="switch"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="combobox"]',
  '[contenteditable="true"]',
].join(',')

if (!this.state || this.state.doc !== document) {
  this.state = { doc: document, serial: 0, ids: new WeakMap(), strips: new Map(), loads: 0 }
}
const store = this.state
function identity(el) {
  if (!el) return 0
  let entry = store.ids.get(el)
  const destination =
    el.localName === 'a'
      ? el.getAttribute('href') + '\n' + document.baseURI
      : [el.type, el.getAttribute('role'), el.getAttribute('formaction'), el.getAttribute('for')].join(
          '\n'
        )
  if (!entry || entry.destination !== destination) {
    entry = { id: ++store.serial, destination }
    store.ids.set(el, entry)
  }
  return entry.id
}

function control(el) {
  return el?.localName === 'label' && el.control ? el.control : el
}
function protectedField(element) {
  const el = control(element)
  return (
    el &&
    (el.matches('input[type="file" i],input[type="password" i],iframe,embed,object') ||
      /password|one-time-code|cc-|webauthn/i.test(el.getAttribute('autocomplete') || ''))
  )
}
function editable(el) {
  return (
    el &&
    !el.disabled &&
    !el.readOnly &&
    !protectedField(el) &&
    (el.localName === 'textarea' ||
      (el.localName === 'input' && ['search', 'text', 'url', 'tel'].includes(el.type)))
  )
}
function multiline(el) {
  // A single-row search widget can use a textarea for autosizing. Its
  // Enter key belongs to the site, just as it does in an input[type=search].
  return el.localName === 'textarea' && !(el.rows === 1 && el.enterKeyHint === 'search')
}
function action(el) {
  for (let node = el; node; node = node.getRootNode()?.host) {
    const target = node.closest(selector)
    if (target) return target.localName === 'label' && editable(target.control) ? target.control : target
  }
  if (el && (getComputedStyle(el).cursor === 'pointer' || typeof el.onclick === 'function')) {
    let owner = el
    while (owner.parentElement && getComputedStyle(owner.parentElement).cursor === 'pointer')
      owner = owner.parentElement
    return owner
  }
  return null
}

function at(x, y, outside = false) {
  let el = outside ? utils.elementFromPoint(x, y, true, false) : document.elementFromPoint(x, y)
  // Traverse exposed shadow roots, keeping native form controls as single targets.
  for (let depth = 0; el?.shadowRoot && depth < 16; depth++) {
    const inner = el.shadowRoot.elementFromPoint(x, y)
    if (!inner || inner === el) break
    el = inner
  }
  return el
}

function scroller(el) {
  for (; el && el !== root; el = parent(el)) {
    if (el.scrollHeight > el.clientHeight + 1 && /^(auto|scroll)$/.test(getComputedStyle(el).overflowY))
      return el
  }
  return null
}

function status() {
  const height = Math.max(innerHeight, root.scrollHeight)
  const overflow = getComputedStyle(root).overflowY
  const locked =
    overflow === 'hidden' ||
    overflow === 'clip' ||
    (overflow === 'visible' && document.body && getComputedStyle(document.body).overflowY === 'hidden')
  return {
    rev: revision(),
    url: location.href,
    title: document.title.slice(0, 512),
    height,
    y: scrollY,
    locked: !!locked,
    paint: utils.paintCount,
    loads: store.loads,
    loading: document.readyState !== 'complete',
  }
}

function activeElement() {
  let el = document.activeElement
  while (el?.shadowRoot?.activeElement) el = el.shadowRoot.activeElement
  return el
}

function field(bind) {
  const el = activeElement()
  if (!editable(el) || el.value.length > 16000) return null
  const previous = store.editing
  // A search form may replace its focused input when autocomplete loads.
  // Match its submission target and field, not just its screen position.
  const search = el.type === 'search' && el.name && el.form
    ? JSON.stringify([el.form.action, el.form.method, el.name, el.getAttribute('aria-label'), el.placeholder])
    : null
  const box = rect(el.getBoundingClientRect())
  if (!box[2] || !box[3]) return null
  // Search widgets sometimes replace the field when the suggestion bundle arrives.
  if (
    !bind &&
    previous &&
    previous.el !== el &&
    (!store.thread || (search && search === previous.search && !previous.el.isConnected)) &&
    (!previous.el.isConnected || !previous.el.getClientRects().length) &&
    el.type === previous.type &&
    el.value === previous.value &&
    Math.abs(box[1] - previous.box[1]) < 6 &&
    Math.abs(box[0] - previous.box[0]) < Math.min(box[2], previous.box[2]) / 2
  ) {
    identity(el)
    store.ids.get(el).id = previous.id
  }
  const id = identity(el)
  store.editing = { el, id, type: el.type, box, value: el.value, search }
  const style = getComputedStyle(el)
  const focus = {
    id,
    box,
    multi: multiline(el),
    value: el.value,
    start: el.selectionStart,
    end: el.selectionEnd,
    font: parseFloat(style.fontSize),
    pad: parseFloat(style.paddingLeft),
    limit: el.maxLength < 0 ? 16000 : Math.min(el.maxLength, 16000),
  }
  if (bind) {
    // Match the inside of the control while leaving the site's own border,
    // focus ring and decorations in the remote image.
    const sides = ['Top', 'Right', 'Bottom', 'Left']
    focus.insets = sides.map(side => parseFloat(style['border' + side + 'Width']))
    focus.padding = sides.map(side => parseFloat(style['padding' + side]))
    focus.color = style.color
    focus.direction = style.direction
    focus.align = style.textAlign
    focus.line = parseFloat(style.lineHeight) || null
    focus.radius = parseFloat(style.borderTopLeftRadius)
    for (let node = el; node; node = parent(node)) {
      const color = getComputedStyle(node).backgroundColor
      if (color.startsWith('rgb(')) {
        focus.background = color
        break
      }
    }
  }
  return focus
}

function edit(q) {
  const focus = field(false)
  if (focus?.id !== q.id || q.value.length > focus.limit) return false
  const { el } = store.editing
  const before = el.value,
    after = q.value
  if (before !== after) {
    let i = 0,
      n = 0
    const limit = Math.min(before.length, after.length)
    while (i < limit && before[i] === after[i]) i++
    while (n < limit - i && before.at(-1 - n) === after.at(-1 - n)) n++
    // Selection offsets use UTF-16. Never split a surrogate pair.
    if (i && /[\uD800-\uDBFF]/.test(before[i - 1])) i--
    if (n && /[\uDC00-\uDFFF]/.test(before[before.length - n])) n--
    el.setSelectionRange(i, before.length - n)
    const insert = after.slice(i, after.length - n)
    document.execCommand(insert ? 'insertText' : 'delete', false, insert)
  }
  if (el.value !== after || !el.isConnected) return false
  store.editing.value = after
  el.setSelectionRange(q.start, q.end)
  return true
}

function paste(q) {
  const focus = field(false)
  if (
    focus?.id !== q.id ||
    focus.value !== q.value ||
    q.value.length - (q.end - q.start) + q.text.length > focus.limit
  )
    return { refused: 'focus' }
  const { el } = store.editing
  const data = Cc['@mozilla.org/widget/transferable;1'].createInstance(Ci.nsITransferable)
  data.init(null)
  data.addDataFlavor('text/plain')
  const text = Cc['@mozilla.org/supports-string;1'].createInstance(Ci.nsISupportsString)
  text.data = q.text
  data.setTransferData('text/plain', text)
  el.setSelectionRange(q.start, q.end)
  // Target this editor directly. The host's system clipboard is never read or changed.
  el.editor.pasteTransferable(data)
  const result = field(false)
  if (result?.id !== q.id) return { refused: 'focus' }
  return { pasted: true, value: result.value, start: result.start, end: result.end }
}

// Use the browser's keyboard path in the same task as the target check. A
// second driver request could deliver Enter to a newly focused control.
function dispatchKey(key, shift = false) {
  const tip = Cc['@mozilla.org/text-input-processor;1'].createInstance(Ci.nsITextInputProcessor)
  if (!tip.beginInputTransactionForTests(window)) return false
  const event = new window.KeyboardEvent('', { key, code: key === ' ' ? 'Space' : key })
  const flags = key === ' ' ? 0 : tip.KEY_NON_PRINTABLE_KEY
  const modifier = tip.KEY_NON_PRINTABLE_KEY | tip.KEY_DONT_DISPATCH_MODIFIER_KEY_EVENT
  const left = new window.KeyboardEvent('', { key: 'Shift', code: 'ShiftLeft' })
  if (shift) tip.keydown(left, modifier)
  try {
    tip.keydown(event, flags)
    tip.keyup(event, flags)
  } finally {
    if (shift) tip.keyup(left, modifier)
  }
  return true
}

function tabstop() {
  const el = activeElement()
  if (!el || el.disabled || protectedField(el) || editable(el) || action(el) !== el) return null
  return { id: identity(el), space: !el.matches('a[href],[role="link"]') }
}

async function key(q) {
  const tab = q.key === 'Tab'
  if (q.id) {
    const current = field(false)
    if (current) {
      if (current.id !== q.id || q.key === ' ') return { refused: 'focus' }
    } else {
      const control = tabstop()
      if (control?.id !== q.id || !(q.key === 'Enter' || (q.key === ' ' && control.space)))
        return { refused: 'focus' }
    }
  } else if (!tab) return { refused: 'focus' }
  if (!dispatchKey(q.key, q.shift)) return { refused: 'focus' }
  // Autocomplete widgets often update their input in a microtask.
  if (q.key === 'ArrowDown' || q.key === 'ArrowUp') await settled()
  if (tab && !document.hasFocus()) {
    // When the viewer toolbar takes over, start the next forward traversal
    // at the document boundary. Otherwise a caret can skip the first field.
    window.getSelection()?.collapse(document.body || root, 0)
    return { exited: true }
  }
  return { focus: field(true), tabstop: tabstop() }
}

function mouse(type, x, y, buttons = 0, count = 1) {
  window.synthesizeMouseEvent(
    type,
    x,
    y,
    {
      identifier: utils.DEFAULT_MOUSE_POINTER_ID,
      button: 0,
      buttons,
      clickCount: count,
      inputSource: window.MouseEvent.MOZ_SOURCE_MOUSE,
    },
    { toWindow: true }
  )
}

function hit(x, v) {
  const el = at(x, v)
  const target = action(el)
  const owner = target || el
  if (!owner || control(owner)?.disabled || protectedField(el) || protectedField(owner))
    return { blocked: true }
  const box = Array.from(owner.getClientRects()).find(
    r => x >= r.left && x < r.right && v >= r.top && v < r.bottom
  )
  const link = target?.closest('a[href]')
  const url =
    link && typeof link.href === 'string' && link.href.startsWith('https://')
      ? link.href.slice(0, 2048)
      : ''
  return {
    id: identity(owner),
    box: box ? rect(box) : null,
    field: editable(owner),
    multi: multiline(owner),
    active: !!target,
    url,
    cursor: getComputedStyle(el).cursor,
  }
}

const settled = () => new Promise(resolve => window.requestAnimationFrame(() => resolve()))
async function interact(q) {
  if (q.rev !== revision()) return { refused: 'changed' }
  if (q.op === 'find') return find(q.text)
  if (q.op === 'escape') {
    window.getSelection()?.removeAllRanges()
    return { cleared: dispatchKey('Escape') }
  }
  if (q.op === 'paste') return paste(q)
  if (q.op === 'edit') return edit(q) ? { edited: true } : { refused: 'focus' }
  if (q.op === 'key') return key(q)
  if (q.op === 'leave') {
    store.pointer = null
    mouse('mousemove', -1, -1)
    return { left: true }
  }
  if (q.op === 'scroll') {
    if (Math.abs(scrollY - q.y) > 0.25 && !status().locked) {
      window.scrollTo({ top: q.y, behavior: 'instant' })
      if (!q.immediate) await settled()
    }
    return status()
  }
  if (Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
  const { x, v } = q
  if (q.op === 'drag' || q.op === 'range') return selection(q)
  if (q.op === 'wheel') {
    const node = scroller(at(x, v))
    if (!node || identity(node) !== q.id) return { refused: 'moved' }
    node.scrollTo({ top: q.top, behavior: 'instant' })
    return { inner: node.scrollTop }
  }
  // Hover can open a menu over the original button. Validate the new hit
  // and dispatch down/up in this same JS task without a second pointer move.
  store.pointer = { x, v }
  mouse('mousemove', x, v)
  if (q.op === 'hover') return { hit: hit(x, v) }
  await settled()
  if (q.rev !== revision() || Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
  const current = hit(x, v)
  if (current.blocked) return { refused: 'protected' }
  if (q.op === 'point' && (!q.id || current.id !== q.id)) return { refused: 'moved' }
  mouse('mousedown', x, v, 1)
  mouse('mouseup', x, v)
  return { focus: field(true) }
}

function run(q) {
  // A new document can be observed before its parser creates the root.
  root = document.scrollingElement || document.documentElement
  if (!root || (!document.body && document.readyState === 'loading')) return null
  if (q.op === 'state') return status()
  if (q.op === 'verify') return { ...status(), moved: movedTargets() }
  if (q.op === 'map') return map(q)
  return interact(q)
}
this.remoteTabs = run
return Promise.resolve(run(request)).then(result => JSON.stringify(result))
