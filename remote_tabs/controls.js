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
  '[contenteditable="" i]',
  '[contenteditable="true" i]',
  '[contenteditable="plaintext-only" i]',
].join(',')

if (!this.state || this.state.doc !== document) {
  this.state = {
    doc: document,
    base: request.base || 0,
    serial: request.base || 0,
    ids: new WeakMap(),
    strips: new Map(),
    loads: 0,
    photos: 0,
    fresh: new WeakMap(),
    trees: new WeakSet([document]),
    masked: new Set(),
    restless: new WeakSet(),
    spent: 0,
    measured: 0,
    mask: null,
  }
  document.addEventListener('load', loadedPhoto, true)
}
const store = this.state
// Fields somebody changed since this document loaded. Firefox reports typing,
// pasting, lists, checkboxes and rich text editors with an input event. Call
// markEdited for a change that has none.
if (!store.edited) {
  store.edited = new Set()
  const listen = (name, handle) => window.addEventListener(name, event => event.isTrusted && handle(event),
    { capture: true, mozSystemGroup: true })
  listen('input', event => markEdited(event.composedTarget))
  listen('submit', ({ target }) => {
    for (const el of store.edited) if (el.form === target || target.contains(el)) store.edited.delete(el)
  })
}
function markEdited(el) {
  store.edited.add(el)
}
// A sent message leaves its field empty, and a finished form often disappears.
function hasEdits() {
  for (const el of store.edited) {
    if (!el.isConnected) store.edited.delete(el)
    else if (/^(checkbox|radio|select)/.test(el.type) || (el.value ?? el.textContent).trim() || el.querySelector('img'))
      return true
  }
  return false
}
// Scoped to a single worker dispatch. The same document can be handed back
// while the editor is still focused, or viewed from a different device.
let privateInput = false
let cardFields = null
// Whether somebody can answer a file picker here.
let uploads = false
// A tab on a person's own desktop. It is often hidden, and the keyboard focus
// stays where that person works. Nothing may open on their screen.
let desktop = false
// An agent asks. A person's viewer has no editor for a number yet.
let agent = false
const focused = () => desktop || document.hasFocus()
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
function cardField(el) {
  return el?.matches(':is(input,textarea,select)[autocomplete*="cc-" i]')
}
function loginKind(el) {
  if (el?.localName !== 'input') return null
  const known = loginFields.get(el)
  if (known) return known
  const hint = el.getAttribute('autocomplete') || ''
  if (cardField(el)) {
    const masked =
      el.type === 'password' || (privateInput && getComputedStyle(el).webkitTextSecurity !== 'none')
    return masked ? (/cc-csc/i.test(hint) ? 'otp' : 'password') : null
  }
  const kind = /one-time-code/i.test(hint)
    ? 'otp'
    : el.type === 'password' || /password/i.test(hint)
      ? 'password'
      : null
  // Keep the protection if the site toggles "show password".
  if (kind) loginFields.set(el, kind)
  return kind
}
const fileInput = el => el?.localName === 'input' && el.type === 'file'
function protectedField(element) {
  const el = control(element)
  if (!el) return false
  const hint = el.getAttribute('autocomplete') || ''
  if (el.matches('iframe,embed,object') || (fileInput(el) && !uploads)) return true
  if (/cc-/i.test(hint)) return !privateInput || !cardField(el)
  if (el.localName !== 'input') return /password|one-time-code|webauthn/i.test(hint)
  return !privateInput && (loginKind(el) || /webauthn/i.test(hint))
}
function editable(el) {
  if (!el || el.disabled || el.readOnly || protectedField(el)) return false
  if (el.localName === 'textarea') return true
  if (el.localName !== 'input') return false
  if (['search', 'text', 'url', 'tel', 'email'].includes(el.type)) return true
  return privateInput && (el.type === 'password' || (el.type === 'number' && !!(loginKind(el) || cardField(el))))
}
function numeric(el) {
  return el?.matches('input[type=number]:enabled:read-write') && !protectedField(el)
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

function shadowRoot(el) {
  const sr = el?.openOrClosedShadowRoot
  return sr && !sr.isUAWidget() ? sr : null
}

function at(x, y, outside = false) {
  let el = outside ? utils.elementFromPoint(x, y, true, false) : document.elementFromPoint(x, y)
  // Traverse author shadow roots, keeping native form controls as single targets.
  for (let depth = 0, sr; (sr = shadowRoot(el)) && depth < 16; depth++) {
    const inner = sr.elementFromPoint(x, y)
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
    title: maskCardNumbers(document.title).slice(0, 512),
    height,
    y: scrollY,
    locked: !!locked,
    paint: utils.paintCount,
    // Also counts what a page draws on a canvas. The one above does not.
    drawn: utils.lastTransactionId,
    moving: motion.moving(window),
    framed: window.browsingContext.children.length > 0,
    loads: store.loads,
    photos: store.photos,
    loading: document.readyState !== 'complete',
    rich: richState(),
  }
}

function activeElement() {
  let el = document.activeElement
  for (let depth = 0, sr; (sr = shadowRoot(el))?.activeElement && depth < 16; depth++)
    el = sr.activeElement
  return el
}

function editingHost(el) {
  if (!el?.isContentEditable) return null
  while (parent(el)?.isContentEditable) el = parent(el)
  return el
}

// A rich text editor owns its document, so the viewer never mirrors it. It
// gets the caret, and the selected text for a local copy.
function richEditor() {
  const el = activeElement()
  return el?.isContentEditable && focused() && !protectedField(el) ? el : null
}
function richState() {
  const el = richEditor()
  if (!el) return undefined
  const selected = window.getSelection()
  // The page may keep its selection outside the focused editor.
  const node = el.contains(selected?.focusNode) ? selected.focusNode : null
  let box
  if (node) {
    const range = document.createRange()
    range.setStart(node, selected.focusOffset)
    // An empty line has no caret rectangle, but its line break has one.
    box = range.getClientRects()[0] || node.childNodes[selected.focusOffset]?.getClientRects?.()[0]
  }
  const style = getComputedStyle(node?.nodeType === Node.TEXT_NODE ? node.parentElement : node || el)
  const line = parseFloat(style.fontSize) * 1.2
  if (!box?.height) {
    const outer = (node?.nodeType === Node.ELEMENT_NODE ? node : el).getBoundingClientRect()
    box = { x: outer.x + parseFloat(style.paddingLeft), y: outer.y + parseFloat(style.paddingTop), height: line }
  }
  const text = node && selected.toString()
  return {
    id: identity(el),
    box: [box.x, box.y, 0, Math.min(box.height, 4 * line)].map(round),
    color: style.color,
    ...(text ? { selection: text.slice(0, 32000).toWellFormed() } : {}),
  }
}

// Give the page its own task after every key, as real typing does. Editors
// that update later would otherwise lose all but the last character.
const nextTask = () => new Promise(resolve => Services.tm.dispatchToMainThread(resolve))

async function type(q) {
  const el = richEditor()
  if (!el || identity(el) !== q.id) return { refused: 'focus' }
  let changed = false
  if (q.paste) pasteText(window.docShell.editor, q.text)
  else {
    for (const character of q.text) {
      // Never type the rest into another control the page moved to.
      if ((changed = richEditor() !== el || identity(el) !== q.id)) break
      dispatchKey(character)
      await nextTask()
    }
  }
  return { inserted: true, changed, rich: richState() }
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
  if (!(editable(el) || (agent && numeric(el))) || el.value.length > 16000) return null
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
  // A viewer that opened the field from memory says what it expects there.
  if (q.from !== undefined && q.from !== focus.value) return false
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

function pasteText(editor, value) {
  const data = Cc['@mozilla.org/widget/transferable;1'].createInstance(Ci.nsITransferable)
  data.init(null)
  data.addDataFlavor('text/plain')
  const text = Cc['@mozilla.org/supports-string;1'].createInstance(Ci.nsISupportsString)
  text.data = value
  data.setTransferData('text/plain', text)
  // Target this editor directly. The host's system clipboard is never read or changed.
  editor.pasteTransferable(data)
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
  pasteText(el.editor, q.text)
  const result = field(false)
  if (result?.id !== q.id || result.login) return { refused: 'focus' }
  return { pasted: true, value: result.value, start: result.start, end: result.end }
}

function insert(q) {
  if (q.length === undefined) return type(q)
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
  if (q.paste) pasteText(el.editor, q.text)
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
function dispatchKey(key, { shift = false, ctrl = false } = {}) {
  const tip = Cc['@mozilla.org/text-input-processor;1'].createInstance(Ci.nsITextInputProcessor)
  if (!tip.beginInputTransactionForTests(window)) return false
  const named = /^[A-Z][A-Za-z]+$/.test(key)
  const event = new window.KeyboardEvent('', {
    key: ctrl && shift && !named ? key.toUpperCase() : key,
    // Firefox derives the code of a named key, but not of a printable one.
    code: named ? key : tip.guessCodeValueOfPrintableKeyInUSEnglishKeyboardLayout(key, 0),
    keyCode: named ? 0 : tip.guessKeyCodeValueOfPrintableKeyInUSEnglishKeyboardLayout(key, 0),
  })
  const flags = named ? tip.KEY_NON_PRINTABLE_KEY : 0
  const modifier = tip.KEY_NON_PRINTABLE_KEY | tip.KEY_DONT_DISPATCH_MODIFIER_KEY_EVENT
  const held = []
  if (ctrl) held.push(new window.KeyboardEvent('', { key: 'Control', code: 'ControlLeft' }))
  if (shift) held.push(new window.KeyboardEvent('', { key: 'Shift', code: 'ShiftLeft' }))
  for (const key of held) tip.keydown(key, modifier)
  try {
    const consumed = tip.keydown(event, flags)
    // A plain editor gets these from the browser, unless the page took the key.
    const format = ctrl && !shift && { b: 'bold', i: 'italic', u: 'underline' }[key]
    if (format && !consumed && richEditor()) document.execCommand(format)
    tip.keyup(event, flags)
  } finally {
    for (const key of held) tip.keyup(key, modifier)
  }
  return true
}

function tabstop() {
  const el = activeElement()
  if (!el || el === document.body || el === root || el.matches(':disabled,iframe')) return null
  if (protectedField(el) || editable(el) || el.isContentEditable) return null
  return {
    id: identity(el),
    space: !el.matches('a[href],[role="link"]'),
    list: el.matches('select:not([multiple])') && el.size <= 1,
    // Arrows on a plain link or button scroll the page.
    keys: !el.matches(':is(a[href],button,summary):not([role])'),
  }
}

async function key(q) {
  const tab = q.key === 'Tab'
  if (q.id) {
    const current = field(false)
    const rich = richEditor()
    if (rich) {
      if (identity(rich) !== q.id) return { refused: 'focus' }
    } else if (current) {
      if (current.id !== q.id || q.key === ' ') return { refused: 'focus' }
    } else {
      const control = tabstop()
      if (control?.id !== q.id || (q.key === ' ' && !control.space))
        return { refused: 'focus' }
    }
  } else if (!tab) return { refused: 'focus' }
  const target = activeElement()
  for (let n = 0; n < (q.count || 1); n++) {
    // Only a held key repeats. Stop as soon as it moves to another control.
    if (n) await nextTask()
    if (n && activeElement() !== target) break
    let sent
    const list = opened(q, () => (sent = dispatchKey(q.key, q)))
    if (!sent) return { refused: 'focus' }
    if (list) return { choices: list }
  }
  // Autocomplete widgets often update their input in a microtask. A rich text
  // editor reads a new caret or selection only after Firefox reports it.
  if (q.key === 'ArrowDown' || q.key === 'ArrowUp' || richEditor()) await settled()
  if (tab && !focused()) {
    // When the viewer toolbar takes over, start the next forward traversal
    // at the document boundary. Otherwise a caret can skip the first field.
    window.getSelection()?.collapse(document.body || root, 0)
    return { exited: true }
  }
  return { focus: field(true), tabstop: tabstop(), rich: richState() }
}

function mouse(type, x, y, buttons = 0, count = 1, button = 0, modifiers = 0) {
  window.synthesizeMouseEvent(
    type,
    x,
    y,
    {
      identifier: utils.DEFAULT_MOUSE_POINTER_ID,
      button,
      buttons,
      clickCount: count,
      modifiers,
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
  if (protectedField(el) || protectedField(owner)) {
    if (cardField(control(owner))) return { blocked: true, card: true }
    return { blocked: true, login: loginKind(control(owner)) }
  }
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
    rich: owner.isContentEditable,
    login: loginKind(owner),
    multi: multiline(owner),
    active: !!target,
    url,
    cursor: getComputedStyle(el).cursor,
  }
}

// A hidden document gets no animation frames.
const settled = () => desktop && document.hidden
  ? nextTask()
  : new Promise(resolve => window.requestAnimationFrame(() => resolve()))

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
  const show = event => {
    el = event.composedTarget
    // On a desktop the list would open in front of the person.
    if (desktop) event.stopImmediatePropagation()
  }
  const chrome = window.docShell.chromeEventHandler
  chrome.addEventListener('mozshowdropdown', show, true)
  try {
    input()
  } finally {
    chrome.removeEventListener('mozshowdropdown', show, true)
  }
  if (!el?.isConnected || protectedField(el)) return null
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
  if (!(el instanceof window.HTMLSelectElement) || el.multiple !== !!q.options || identity(el) !== q.id)
    return { refused: 'moved' }
  if (!privateInput && cardField(el)) return { refused: 'privateCard' }
  const visible = exposed(el) || el === store.opened
  if (!visible || protectedField(node) || protectedField(el) || el.matches(':disabled'))
    return { refused: 'protected' }
  const chosen = new Set()
  for (const id of q.options ?? (q.option === null ? [] : [q.option])) {
    const option = Array.prototype.find.call(el.options, o => store.ids.get(o)?.id === id)
    if (!option || identity(option) !== id || hiddenOption(option) || option.matches(':disabled'))
      return { refused: 'option' }
    chosen.add(option)
  }
  const options = Array.from(el.options)
  if (options.some(o => o.selected !== chosen.has(o))) {
    if (el.multiple) for (const option of options) option.selected = chosen.has(option)
    // Deselecting the last option directly would select the first one again.
    else el.selectedIndex = options.findIndex(o => chosen.has(o))
    el.dispatchEvent(new window.Event('input', { bubbles: true, composed: true }))
    el.dispatchEvent(new window.Event('change', { bubbles: true }))
  }
  if (el.multiple) return el.isConnected ? { selected: Array.from(el.selectedOptions, o => o.value) } : {}
  // A change listener may replace the list or restore its previous selection.
  // Do not acknowledge another value or replay the events.
  const selected = el.options[el.selectedIndex]
  if (!el.isConnected || (selected ? identity(selected) : null) !== q.option) return {}
  return { selected: selected ? [selected.value] : [] }
}

// Files dropped by a person. Without paths this only asks whether the page
// takes files there, before any of them travels. The page may scroll in the
// meantime, so remember the element rather than the point.
async function drop(q) {
  let el = store.drop?.id === q.drop ? store.drop.el : null
  if (!el) {
    if (Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
    el = at(q.x, q.v)
  }
  if (!el?.isConnected || protectedField(el)) return { refused: 'moved' }
  const files = await Promise.all((q.paths || []).map(path => window.File.createFromFileName(path)))
  const input = control(action(el))
  if (fileInput(input)) {
    if (input.matches(':disabled') || input.webkitdirectory) return { refused: 'drop' }
    if (q.count > 1 && !input.multiple) return { refused: 'multiple' }
    if (files.length) {
      input.mozSetFileArray(files)
      input.dispatchEvent(new window.Event('input', { bubbles: true, composed: true }))
      input.dispatchEvent(new window.Event('change', { bubbles: true }))
    }
  } else {
    // Only files added with the page's own rights are readable by the page.
    const page = new Cu.Sandbox(window, { sandboxPrototype: window })
    const content = files.length ? files : [new window.File([], 'file')]
    page.files = Cu.cloneInto(content, page, { wrapReflectors: true })
    const dataTransfer = Cu.evalInSandbox(
      'const data = new DataTransfer(); for (const file of files) data.items.add(file); data', page)
    const box = el.getBoundingClientRect()
    const inside = files.length ? [box.x + box.width / 2, box.y + box.height / 2] : [q.x, q.v]
    const [clientX, clientY] = inside
    // Firefox itself would open a file that the page ignores. Only the page's
    // own answer counts, and nothing is ever loaded in its place.
    const ignore = event => event.preventDefault()
    const send = type => {
      const event = new window.DragEvent(type, {
        bubbles: true, composed: true, cancelable: true, clientX, clientY, dataTransfer, view: window,
      })
      window.addEventListener(type, ignore, { mozSystemGroup: true, once: true })
      el.dispatchEvent(event)
      window.removeEventListener(type, ignore, { mozSystemGroup: true })
      return event.defaultPreventedByContent
    }
    send('dragenter')
    const taken = send('dragover')
    if (taken && files.length) {
      send('drop')
      markEdited(el)
    } else send('dragleave')
    if (!taken) return { refused: 'drop' }
  }
  store.drop = files.length ? null : { id: q.drop, el }
  return { dropped: files.length }
}

const interrupted = refused => ({ refused, outcome: 'unknown' })

// A hidden frame stops getting animation frames even while the button is down.
function dragFrame() {
  // A desktop tab in the background gets none at all and still takes the gesture.
  if (desktop && document.hidden) return nextTask().then(() => true)
  return new Promise(resolve => {
    const frame = window.requestAnimationFrame(() => {
      window.clearTimeout(timer)
      resolve(true)
    })
    const timer = window.setTimeout(() => {
      window.cancelAnimationFrame(frame)
      resolve(false)
    }, 500)
  })
}

// A native slider in a hidden tab returns to its old value as soon as the pointer moves.
// A press on its track moves it to the same place, as long as the press is on the slider.
function sliderEnd(q) {
  const el = at(q.x, q.v)
  if (!desktop || !document.hidden || !el?.matches('input[type=range]')) return null
  const r = el.getBoundingClientRect()
  const inside = (value, low, high) => Math.min(Math.max(value, low + 1), high - 1)
  const x = inside(q.endX, r.left, r.right),
    v = inside(q.endY, r.top, r.bottom)
  return at(x, v) === el ? { x, v } : null
}

async function mouseDrag(q) {
  let { x, v } = q
  const checkEnd = () => {
    const end = hit(q.endX, q.endY)
    if (end.blocked) return end.card ? 'privateCard' : 'protected'
    if (q.endId && end.id !== q.endId) return 'moved'
  }
  const refused = checkEnd()
  if (refused) return { refused }
  if (x === q.endX && v === q.endY) return { refused: 'distance' }
  const slider = sliderEnd(q)
  if (slider) ({ x, v } = slider)
  store.pointer = null
  let pressed = true
  let complete = false
  const release = () => {
    if (!pressed) return
    pressed = false
    // An interrupted gesture must not release on a newly covered endpoint.
    mouse('mouseup', complete ? x : -1, complete ? v : -1, 0, 0)
  }
  // Cancel the native session before it takes over the pointer in headless Firefox.
  let native = false
  const cancel = event => {
    if (event.defaultPrevented) return
    native = true
    event.preventDefault()
  }
  const options = { capture: true, mozSystemGroup: true }
  window.addEventListener('dragstart', cancel, options)
  window.addEventListener('pagehide', release, options)
  try {
    // Firefox generates a click on release unless the press also has count zero.
    mouse('mousedown', x, v, 1, 0)
    for (let i = 1; i <= 10 && !slider; i++) {
      if (q.interrupted) return interrupted('dialog')
      if (!(await dragFrame())) return interrupted('timeout')
      if (q.interrupted) return interrupted('dialog')
      if (!pressed || q.rev !== revision()) return interrupted('changed')
      x = q.x + (q.endX - q.x) * i / 10
      v = q.v + (q.endY - q.v) * i / 10
      mouse('mousemove', x, v, 1)
      if (native) return interrupted('htmlDrag')
    }
    if (q.interrupted) return interrupted('dialog')
    const reason = checkEnd()
    if (reason) return interrupted(reason)
    complete = true
    return {}
  } finally {
    window.removeEventListener('dragstart', cancel, options)
    window.removeEventListener('pagehide', release, options)
    release()
  }
}

async function interact(q) {
  if (q.op === 'fill') return fill(q)
  if (q.rev !== revision()) return { refused: 'changed' }
  if (q.embedded && ['edit', 'paste', 'insert', 'key'].includes(q.op) && !focused())
    return { refused: 'focus' }
  if (['keep', 'seek', 'show'].includes(q.op)) return keptField(q)
  if (q.op === 'find') return find(q.text)
  if (q.op === 'drop') return drop(q)
  // A held button follows the pointer wherever the page scrolled meanwhile.
  if (q.op === 'grab' && q.step !== 'start') return grab(q)
  if (q.op === 'escape') {
    window.getSelection()?.removeAllRanges()
    return { cleared: dispatchKey('Escape') }
  }
  if (!privateInput && q.id && ['edit', 'paste', 'key'].includes(q.op)) {
    const active = activeElement()
    if (cardField(active) && identity(active) === q.id) return { refused: 'privateCard' }
  }
  if (q.op === 'paste') return paste(q)
  if (q.op === 'insert') return insert(q)
  if (q.op === 'login') return login(q)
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
  if (q.describe) return describe(q)
  if (q.op === 'select') return selectOption(q)
  const { x, v } = q
  if (q.op === 'menu') return menu(q)
  if (q.op === 'image') return image({ ...q, id: q.image })
  if (q.op === 'grab') return grab(q)
  if (q.op === 'drag' || q.op === 'range') {
    const selected = selection(q)
    if (selected.rich) await settled()
    return selected
  }
  if (q.op === 'wheel') {
    let node = scroller(at(x, v))
    const relative = q.deltaY !== undefined
    // Agent scrolls name a visible control. The viewer names the scroller itself.
    if (relative && (hit(x, v).id !== q.id || !exposed(at(x, v)))) return { refused: 'moved' }
    if (!node && (relative || q.embedded) && !status().locked) node = root
    if (!node || (!relative && identity(node) !== q.id)) return { refused: 'moved' }
    node.scrollTo({ top: relative ? node.scrollTop + q.deltaY : q.top, behavior: 'instant' })
    if (relative) await settled()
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
  if (q.interrupted) return interrupted('dialog')
  // The target check and the button events must run in the same JS task.
  if (q.rev !== revision() || Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
  const current = hit(x, v)
  if (current.blocked) return { refused: current.card ? 'privateCard' : 'protected' }
  if (q.embedded && !exposed(at(x, v))) return { refused: 'moved' }
  if (!q.id || current.id !== q.id) return { refused: 'moved' }
  if (q.op === 'mouseDrag') return mouseDrag(q)
  if (q.button === 'middle') {
    // Firefox opens a link in a background tab. A page can handle it itself.
    mouse('mousedown', x, v, 4, 1, 1)
    mouse('mouseup', x, v, 0, 1, 1)
    return {}
  }
  const modifiers = (q.ctrl ? utils.MODIFIER_CONTROL : 0) | (q.shift ? utils.MODIFIER_SHIFT : 0)
  const clicks = q.clickCount || 1
  for (let count = 1; count <= clicks; count++) {
    if (count > 1 && (hit(x, v).id !== q.id || Math.abs(scrollY - q.y) > 0.25))
      return interrupted('moved')
    const list = opened(q, () => {
      mouse('mousedown', x, v, 1, count, 0, modifiers)
      if (q.interrupted) mouse('mouseup', -1, -1, 0, 0)
      else mouse('mouseup', x, v, 0, count, 0, modifiers)
    })
    if (q.interrupted) return interrupted('dialog')
    if (list) return count < clicks ? { choices: list, ...interrupted('choices') } : { choices: list }
  }
  return { focus: field(true), tabstop: tabstop(), rich: richState() }
}

function run(q) {
  if (q.clip && (q.rev !== revision() || q.context !== window.browsingContext.id)) return null
  privateInput = q.privateInput === true
  uploads = q.uploads === true
  desktop = q.desktop === true
  agent = desktop || q.metadataOnly === true
  cardFields = null
  // A new document can be observed before its parser creates the root.
  root = document.scrollingElement || document.documentElement
  if (!root || (!document.body && document.readyState === 'loading')) return null
  if (q.op === 'state' || q.op === 'verify' || q.op === 'map' || q.op === 'edits') {
    try {
      if (q.op === 'state') {
        const played = q.play === undefined ? {} : { played: playback(q.play) }
        return { ...status(), ...played }
      }
      if (q.op === 'verify') return { ...status(), moved: movedTargets() }
      if (q.op === 'map') {
        if (q.play === false) playback(false)
        return map(q)
      }
      return { rev: revision(), draft: hasEdits() }
    } finally {
      cardFields = null
    }
  }
  // Marionette returns to the caller while a page prompt suspends this script.
  const chrome = q.op === 'mouseDrag' || q.clickCount > 1 ? window.docShell.chromeEventHandler : null
  const stop = () => { q.interrupted = true }
  chrome?.addEventListener('DOMWillOpenModalDialog', stop, true)
  return interact(q)
    .then(result => ({ ...result, draft: hasEdits() }))
    .finally(() => {
      chrome?.removeEventListener('DOMWillOpenModalDialog', stop, true)
      cardFields = null
    })
}
this.remoteTabs = run
this.remoteFrame = remoteFrame
return Promise.resolve(run(request)).then(result => JSON.stringify(result))
