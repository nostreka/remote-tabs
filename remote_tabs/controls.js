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
  '[role="gridcell"][aria-selected]',
  '[role="switch"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="combobox"]',
  '[contenteditable="true"]',
].join(',')

if (!this.state || this.state.doc !== document) {
  this.state = {
    doc: document,
    base: request.base || 0,
    serial: request.base || 0,
    ids: new WeakMap(),
    strips: new Map(),
    loads: 0,
  }
}
const store = this.state
// Scoped to a single worker dispatch. The same document can be handed back
// while the editor is still focused, or viewed from a different device.
let privateInput = false
const loginFields = new WeakMap()
function identity(el) {
  if (!el) return 0
  let entry = store.ids.get(el)
  const destination =
    el.localName === 'a'
      ? el.getAttribute('href') + '\n' + document.baseURI
      : el.localName === 'option'
        ? JSON.stringify([el.label, el.value])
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
function loginKind(el) {
  if (el?.localName !== 'input') return null
  const known = loginFields.get(el)
  if (known) return known
  const hint = el.getAttribute('autocomplete') || ''
  const kind = /one-time-code/i.test(hint)
    ? 'otp'
    : el.type === 'password' || /password/i.test(hint)
      ? 'password'
      : null
  // Keep the protection if the site toggles "show password".
  if (kind) loginFields.set(el, kind)
  return kind
}
function protectedField(element) {
  const el = control(element)
  if (!el) return false
  const hint = el.getAttribute('autocomplete') || ''
  if (el.matches('input[type="file" i],iframe,embed,object') || /cc-/i.test(hint)) return true
  if (el.localName !== 'input') return /password|one-time-code|webauthn/i.test(hint)
  return !privateInput && (loginKind(el) || /webauthn/i.test(hint))
}
function editable(el) {
  return (
    el &&
    !el.disabled &&
    !el.readOnly &&
    !protectedField(el) &&
    (el.localName === 'textarea' ||
      (el.localName === 'input' &&
        (['search', 'text', 'url', 'tel', 'email'].includes(el.type) ||
          (privateInput && (el.type === 'password' || (el.type === 'number' && loginKind(el)))))))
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

// Email and number inputs have a native text editor, but no Web selection API.
function selectRange(el, start, end) {
  if (el.selectionStart !== null) el.setSelectionRange(start, end)
  else if (!el.value.length) el.select()
  else {
    const text = el.editor.rootElement.firstChild
    el.editor.selection.setBaseAndExtent(text, start, text, end)
  }
}

function field(bind) {
  const el = activeElement()
  if (!editable(el) || el.value.length > 16000) return null
  const login = loginKind(el)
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
    !login &&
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
  store.editing = { el, id, type: el.type, box, value: login ? undefined : el.value, search }
  const style = getComputedStyle(el)
  const selection = el.selectionStart === null ? el.editor.selection : null
  // Private editors know only the number of bullets. Convert DOM offsets
  // here so the viewer never needs the value or the positions of surrogates.
  const offset = n => login ? [...el.value.slice(0, n)].length : n
  const focus = {
    id,
    box,
    multi: multiline(el),
    ...(login ? { login, length: [...el.value].length } : { value: el.value }),
    start: offset(el.selectionStart ?? Math.min(selection.anchorOffset, selection.focusOffset)),
    end: offset(el.selectionEnd ?? Math.max(selection.anchorOffset, selection.focusOffset)),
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
  if (focus?.id !== q.id || focus.login || q.value.length > focus.limit) return false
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
    selectRange(el, i, before.length - n)
    const insert = after.slice(i, after.length - n)
    document.execCommand(insert ? 'insertText' : 'delete', false, insert)
  }
  if (el.value !== after || !el.isConnected) return false
  store.editing.value = after
  selectRange(el, q.start, q.end)
  return true
}

function pasteText(el, value) {
  const data = Cc['@mozilla.org/widget/transferable;1'].createInstance(Ci.nsITransferable)
  data.init(null)
  data.addDataFlavor('text/plain')
  const text = Cc['@mozilla.org/supports-string;1'].createInstance(Ci.nsISupportsString)
  text.data = value
  data.setTransferData('text/plain', text)
  // Target this editor directly. The host's system clipboard is never read or changed.
  el.editor.pasteTransferable(data)
}

function paste(q) {
  const focus = field(false)
  if (
    focus?.id !== q.id ||
    focus.login ||
    focus.value !== q.value ||
    q.value.length - (q.end - q.start) + q.text.length > focus.limit
  )
    return { refused: 'focus' }
  const { el } = store.editing
  selectRange(el, q.start, q.end)
  pasteText(el, q.text)
  const result = field(false)
  if (result?.id !== q.id || result.login) return { refused: 'focus' }
  return { pasted: true, value: result.value, start: result.start, end: result.end }
}

function insert(q) {
  if (!privateInput) return { refused: 'protected' }
  const focus = field(false)
  if (focus?.id !== q.id || !focus.login || focus.length !== q.length) return { refused: 'focus' }
  const { el } = store.editing
  // Firefox selection and maxlength use UTF-16 code units.
  const points = [...el.value]
  const start = points.slice(0, q.start).join('').length
  const end = start + points.slice(q.start, q.end).join('').length
  const size = el.value.length - (end - start) + q.text.length
  // Some one-time-code widgets distribute a single paste across several boxes.
  if (size > focus.limit && !(q.paste && focus.login === 'otp')) return { refused: 'focus' }
  // Only follow an automatic jump to the neighbouring code box that was
  // already present when we typed this digit. Never guess a paste target.
  let next
  if (!q.paste && focus.login === 'otp' && focus.limit === 1 && /^\d$/.test(q.text)) {
    const form = el.form?.elements
    const after = form ? form[Array.prototype.indexOf.call(form, el) + 1] : el.nextElementSibling
    if (loginKind(after) === 'otp' && after.maxLength === 1 && !after.value) next = after
  }
  selectRange(el, start, end)
  if (q.paste) pasteText(el, q.text)
  else if (q.text || q.start !== q.end)
    document.execCommand(q.text ? 'insertText' : 'delete', false, q.text)
  // A page may cancel or transform the edit, submit, or move focus. Never
  // resend it, nor copy a value back into an acknowledgement.
  const active = activeElement()
  const changed = active !== el || el.value.length !== size
  if (next && active === next && !next.value && el.value === q.text)
    return { inserted: true, changed, focus: field(true) }
  return { inserted: true, changed }
}

// Use the browser's keyboard path in the same task as the target check. A
// second driver request could deliver Enter to a newly focused control.
function dispatchKey(key, shift = false) {
  const tip = Cc['@mozilla.org/text-input-processor;1'].createInstance(Ci.nsITextInputProcessor)
  if (!tip.beginInputTransactionForTests(window)) return false
  const event = new window.KeyboardEvent('', {
    key,
    code: key === ' ' ? 'Space' : key,
    // Firefox derives the code of a named key, but not of a printable one.
    keyCode: key === ' ' ? 32 : 0,
  })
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
  return {
    id: identity(el),
    space: !el.matches('a[href],[role="link"]'),
    list: el.matches('select:not([multiple])') && el.size <= 1,
  }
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
  let sent
  const list = opened(q, () => (sent = dispatchKey(q.key, q.shift)))
  if (!sent) return { refused: 'focus' }
  if (list) return { choices: list }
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
  if (!owner || control(owner)?.disabled) return { blocked: true }
  if (protectedField(el) || protectedField(owner))
    return { blocked: true, login: loginKind(control(owner)) }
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
    login: loginKind(owner),
    multi: multiline(owner),
    active: !!target,
    url,
    cursor: getComputedStyle(el).cursor,
  }
}

const settled = () => new Promise(resolve => window.requestAnimationFrame(() => resolve()))

function hiddenOption(option) {
  const group = option.closest('optgroup')
  return (
    option.closest('[hidden],[inert],[aria-hidden=true]') ||
    getComputedStyle(option).display === 'none' ||
    (group && getComputedStyle(group).display === 'none')
  )
}

// Firefox asks its own window to show a list, which nobody can see. Browser
// turned that popup off. Run the input and read the list it asked for, so a
// page that cancels the click or draws its own menu keeps working.
function opened(q, input) {
  let el = null
  const show = event => (el = event.composedTarget)
  const chrome = window.docShell.chromeEventHandler
  chrome.addEventListener('mozshowdropdown', show, true)
  try {
    input()
  } finally {
    chrome.removeEventListener('mozshowdropdown', show, true)
  }
  if (q.embedded || !el?.isConnected || protectedField(el)) return null
  const box = rect(el.getBoundingClientRect())
  const middle = (start, size, limit) =>
    Math.floor((Math.max(start, 0) + Math.min(start + size, limit)) / 2)
  let x = middle(box[0], box[2], innerWidth),
    v = middle(box[1], box[3], innerHeight)
  if (q.op === 'point' && action(at(q.x, q.v)) === el) ({ x, v } = q)
  if (action(at(x, v)) !== el) return null
  const groups = []
  let last // undefined until the first option, null outside a group
  for (const option of el.options) {
    if (hiddenOption(option)) continue
    const group = option.closest('optgroup')
    if (group !== last) {
      groups.push({ label: group && group.label.toWellFormed(), options: [] })
      last = group
    }
    groups.at(-1).options.push({
      id: identity(option),
      label: option.label.slice(0, 1000).toWellFormed(),
      selected: option.selected,
      disabled: option.matches(':disabled'),
    })
  }
  // Sites often lay a transparent native list over their own styling.
  store.opened = el
  const name = projectedControl(el, 0, x, v, { remaining: 0 })?.name
  return { id: identity(el), name, x, v, y: scrollY, box, groups }
}

function selectOption(q) {
  const node = at(q.x, q.v)
  const el = action(node)
  if (!(el instanceof window.HTMLSelectElement) || el.multiple || identity(el) !== q.id)
    return { refused: 'moved' }
  const visible = exposed(el) || el === store.opened
  if (!visible || protectedField(node) || protectedField(el) || el.matches(':disabled'))
    return { refused: 'protected' }
  let index = -1
  if (q.option !== null) {
    const option = Array.prototype.find.call(el.options, o => store.ids.get(o)?.id === q.option)
    if (!option || identity(option) !== q.option || hiddenOption(option) || option.matches(':disabled'))
      return { refused: 'option' }
    index = option.index
  }
  if (el.selectedIndex !== index) {
    el.selectedIndex = index
    el.dispatchEvent(new window.Event('input', { bubbles: true, composed: true }))
    el.dispatchEvent(new window.Event('change', { bubbles: true }))
  }
  // A change listener may replace the list or restore its previous selection.
  // Do not acknowledge another value or replay the events.
  const selected = el.options[el.selectedIndex]
  if (!el.isConnected || (selected ? identity(selected) : null) !== q.option) return {}
  return { selected: selected ? [selected.value] : [] }
}

async function interact(q) {
  if (q.rev !== revision()) return { refused: 'changed' }
  if (q.embedded && ['edit', 'paste', 'insert', 'key'].includes(q.op) && !document.hasFocus())
    return { refused: 'focus' }
  if (q.op === 'find') return find(q.text)
  if (q.op === 'escape') {
    window.getSelection()?.removeAllRanges()
    return { cleared: dispatchKey('Escape') }
  }
  if (q.op === 'paste') return paste(q)
  if (q.op === 'insert') return insert(q)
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
  if (q.op === 'select') return selectOption(q)
  const { x, v } = q
  if (q.op === 'drag' || q.op === 'range') return selection(q)
  if (q.op === 'wheel') {
    let node = scroller(at(x, v))
    const relative = q.deltaY !== undefined
    // Agent scrolls name a visible control. The viewer names the scroller itself.
    if (relative && (hit(x, v).id !== q.id || !exposed(at(x, v)))) return { refused: 'moved' }
    if (!node && (relative || q.embedded) && !status().locked) node = root
    if (!node || (!relative && identity(node) !== q.id)) return { refused: 'moved' }
    node.scrollTo({ top: relative ? node.scrollTop + q.deltaY : q.top, behavior: 'instant' })
    return { inner: node.scrollTop }
  }
  // Hover can open a menu over the original button. A stationary click
  // can use the frame already scheduled by that move, but never its hit.
  const last = store.pointer
  if (q.op === 'hover' || last?.x !== x || last.v !== v || last.y !== q.y || last.id !== q.id) {
    if (q.embedded && (q.op !== 'hover' || (q.id && hit(x, v).id !== q.id))) return { refused: 'moved' }
    mouse('mousemove', x, v)
    store.pointer = { x, v, y: q.y, id: q.id, ready: settled() }
    if (q.op === 'hover') {
      if (q.embedded) await store.pointer.ready
      const current = hit(x, v)
      store.pointer.id = current.id
      return { hit: current }
    }
  }
  await store.pointer.ready
  // The target check and the button events must run in the same JS task.
  if (q.rev !== revision() || Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
  const current = hit(x, v)
  if (current.blocked) return { refused: 'protected' }
  if (q.embedded && !exposed(at(x, v))) return { refused: 'moved' }
  if (q.op === 'point' && (!q.id || current.id !== q.id)) return { refused: 'moved' }
  const list = opened(q, () => {
    mouse('mousedown', x, v, 1)
    mouse('mouseup', x, v)
  })
  if (list) return { choices: list }
  return { focus: field(true) }
}

function run(q) {
  if (q.clip && (q.rev !== revision() || q.context !== window.browsingContext.id)) return null
  privateInput = q.privateInput === true
  // A new document can be observed before its parser creates the root.
  root = document.scrollingElement || document.documentElement
  if (!root || (!document.body && document.readyState === 'loading')) return null
  if (q.op === 'state') return status()
  if (q.op === 'verify') return { ...status(), moved: movedTargets() }
  if (q.op === 'map') return map(q)
  return interact(q)
}
this.remoteTabs = run
this.remoteFrame = remoteFrame
return Promise.resolve(run(request)).then(result => JSON.stringify(result))
