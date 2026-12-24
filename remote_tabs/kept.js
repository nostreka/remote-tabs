// SPDX-License-Identifier: MPL-2.0
// Remember a field an agent points at, and find it again for the person who
// arrives later. The same document usually has the node itself. After a reload,
// or once the site has replaced the node, only a description is left, never with
// a value, and exactly one field may fit it. Nothing here clicks, focuses, types or submits.
let scan
function keptField(q) {
  // An agent works in a person's own tab there, and nobody arrives later.
  if (desktop) return { refused: 'request' }
  store.kept ??= new Map()
  for (const id of store.kept.keys()) if (!q.live.includes(id)) store.kept.delete(id)
  // Firefox works for one tab at a time. Read every form and label once per
  // search, and end one that takes too long.
  scan = { forms: new Map(), labels: new Map(), until: q.ms ? Date.now() + q.ms : Infinity }
  try {
    if (q.op === 'seek') return seekField(q)
    if (q.op === 'show') return showField(q)
    if (Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
    return keepControl(q)
  } finally {
    scan = null
  }
}
const late = () => Date.now() > scan.until

// A document that is still arriving, or already leaving for the next one. Its
// photos can still load. A frame starts with an empty document of its own.
const arriving = () =>
  document.readyState !== 'interactive' &&
  window.docShell.QueryInterface(Ci.nsIWebProgress).isLoadingDocument

function* elements(tree = document, depth = 0) {
  const walker = document.createTreeWalker(tree, NodeFilter.SHOW_ELEMENT)
  for (let el; (el = walker.nextNode());) {
    yield el
    const sr = depth < 16 && shadowRoot(el)
    if (sr) yield* elements(sr, depth + 1)
  }
}

const site = () => {
  const { isNullPrincipal, originNoSuffix } = document.nodePrincipal
  return isNullPrincipal ? 'null' : originNoSuffix
}

// Whether a fixed box inside it belongs to it, and not to the view.
const holdsFixed = style =>
  ['transform', 'translate', 'rotate', 'scale', 'perspective', 'filter', 'backdropFilter'].some(
    key => style[key] !== 'none'
  ) ||
  /strict|content|layout|paint/.test(style.contain) ||
  /transform|translate|rotate|scale|perspective|filter/.test(style.willChange)

// Whether a person can get to see it by scrolling. The clips in map() end at the
// view and at every scrolling panel, so they can't tell that. A collapsed section
// keeps its fields at full size and only cuts them off.
function shown(el) {
  let { left, top, right, bottom } = el.getBoundingClientRect()
  if (right <= left || bottom <= top || !exposed(el)) return false
  let { position } = getComputedStyle(el)
  for (let node = parent(el); node && node !== root && node !== document.body; node = parent(node)) {
    const style = getComputedStyle(node)
    // It has no box of its own, so it cuts nothing off.
    if (style.display === 'contents') continue
    // An absolute or fixed box ignores what clips the boxes between it and its container.
    const free = position === 'fixed' || (position === 'absolute' && style.position === 'static')
    if (free && !holdsFixed(style)) continue
    position = style.position
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue
    const r = node.getBoundingClientRect()
    if (/auto|scroll/.test(style.overflowX)) ({ left, right } = r)
    else if (style.overflowX !== 'visible') [left, right] = [Math.max(left, r.left), Math.min(right, r.right)]
    if (/auto|scroll/.test(style.overflowY)) ({ top, bottom } = r)
    else if (style.overflowY !== 'visible') [top, bottom] = [Math.max(top, r.top), Math.min(bottom, r.bottom)]
    if (right - left <= 1 || bottom - top <= 1) return false
  }
  return position === 'fixed' || (right + scrollX > 0 && bottom + scrollY > 0)
}

// The labels property of a field searches the whole page every time.
function labelOf(el) {
  const tree = el.getRootNode()
  let labels = scan.labels.get(tree)
  if (!labels) {
    scan.labels.set(tree, (labels = new Map()))
    for (const label of tree.querySelectorAll('label')) {
      if (late()) break
      const target = label.control
      if (target && !labels.has(target)) labels.set(target, label)
    }
  }
  return labels.get(el)
}

// The text in an editor belongs to the person, like the value of a field. So
// does the choice that a list made by the page shows as its own text.
function fieldLabel(el) {
  const chosen =
    el.matches('[aria-haspopup=listbox]') ||
    /^(combobox|listbox|textbox|searchbox|spinbutton|slider)$/.test(el.getAttribute('role'))
  const read = node =>
    node && !node.isContentEditable && !node.querySelector('[contenteditable]') ? pickedText(node).trim() : ''
  const caption = el.localName === 'input' && ['button', 'submit', 'reset'].includes(el.type) && el.value
  const text =
    el.getAttribute('aria-label') || read(el.ariaLabelledByElements?.[0]) || read(labelOf(el)) ||
    el.getAttribute('placeholder') || el.getAttribute('aria-placeholder') || (!chosen && read(el)) || caption ||
    el.getAttribute('title') || el.querySelector('img[alt]')?.alt || ''
  return text.replace(/\d(?:[\s-]*\d){11,}/g, '•').trim().replace(/\s+/g, ' ').slice(0, 200).toWellFormed()
}

// Many forms have neither a name nor an address of their own. What their button
// says tells a sign-in from a newsletter. A number in an ID is often random.
const formOf = ({ form }) => {
  if (!form) return ''
  if (!scan.forms.has(form)) scan.forms.set(form, readForm(form))
  return scan.forms.get(form)
}
function readForm(form) {
  const id = form.getAttribute('id') || ''
  const button = Array.prototype.find.call(form.elements, el => el.type === 'submit')
  // An address can carry a secret after its path.
  const url = URL.parse(form.action, document.baseURI)
  return [
    form.getAttribute('name') || '',
    /\d/.test(id) ? '' : id,
    url ? url.origin + url.pathname : '',
    button ? fieldLabel(button) : '',
  ].join('\n')
}

// The label is read last, because it costs the most.
const traits = {
  tag: el => el.localName,
  type: el => el.type || '',
  role: el => el.getAttribute('role') || '',
  name: el => el.getAttribute('name') || '',
  autocomplete: hint,
  form: formOf,
  label: fieldLabel,
}
const fits = (el, details) => Object.keys(traits).every(key => traits[key](el) === details[key]) && shown(el)

function keepControl(q) {
  let el, details
  if (q.frame) el = store.frames?.get(q.frame)
  else {
    for (const node of elements()) {
      if (store.ids.get(node)?.id !== q.id) continue
      // The same refusal for a protected field as for none at all.
      // Ask for the ID last, because that can use up a new one.
      if (!protectedField(node) && identity(node) === q.id && shown(node)) {
        // A styled check box often hides the real one behind its label.
        el = shown(control(node)) ? control(node) : node
      }
      break
    }
  }
  if (!el) return { refused: 'moved' }
  store.kept.set(q.kept, el)
  if (!q.frame) {
    details = Object.fromEntries(Object.entries(traits).map(([key, read]) => [key, read(el)]))
  }
  return { site: site(), details }
}

function fieldsOfKind(kind) {
  const usable = el => !el.disabled && !el.readOnly && shown(el)
  const wanted = kind === 'code' ? 'otp' : 'password'
  const meant = el => kind === 'card'
    ? el.matches(':is(input,textarea,select)[autocomplete*="cc-number" i]')
    : loginKind(el) === wanted && !cardField(el)
  const fields = []
  for (const el of elements()) {
    if (fields.length > 1 || late()) break
    if (!meant(el) || !usable(el)) continue
    const boxes = fields.at(-1)
    // A code split over several boxes is one field, as in signInFields. No
    // code is longer than eight digits, so more boxes are a second one.
    if (
      kind === 'code' && el.maxLength === 1 && boxes?.[0].maxLength === 1 &&
      boxes[0].form === el.form && boxes.length < 8
    ) boxes.push(el)
    else fields.push([el])
  }
  return fields
}

// Count what fits in this document, at most two, and list the frames that can
// hold more. Without a count nobody can tell, because a part is still missing.
function seekField(q) {
  const { kind, details, frames: path } = q.field
  const depth = q.depth
  let inner = []
  store.sought = []
  const known = store.kept.get(q.kept)
  const elsewhere = !kind && depth && path[depth - 1] !== site()
  // Many sites render a form again and drop the old nodes. A hidden one stays.
  if (known && (known.isConnected || !details)) {
    if (known.isConnected && shown(known)) {
      if (known.localName === 'iframe') inner = [known]
      else store.sought = [[known]]
    }
  } else if (elsewhere && document.readyState === 'loading' && document.URL !== 'about:blank') {
    // The page of another site is arriving here already, so nothing in it can fit.
  } else if (arriving()) {
    // The first of two can look like the only one.
    return { refused: 'changed' }
  } else if (!elsewhere) {
    if (kind) store.sought = fieldsOfKind(kind)
    const here = details && depth === path.length
    for (const el of elements()) {
      if (store.sought.length > 1 || late()) break
      if (here && fits(el, details)) store.sought.push([el])
      if (el.localName === 'iframe' && depth < (kind ? 4 : path.length) && shown(el)) inner.push(el)
      if (inner.length > q.left) return { refused: 'changed' }
    }
  }
  if (late()) return { refused: 'changed' }
  const frames = []
  store.frames ??= new Map()
  for (const el of inner) {
    const frame = frameView(el)
    if (!frame) continue
    store.frames.set(frame.id, el)
    frames.push(frame)
  }
  return { count: store.sought.length, frames }
}

// Firefox's own scrollIntoView also moves the pages around a frame, but later
// and by itself. Move only this document and return where the box is then.
function bring(el, [x, v, w, h]) {
  const into = (node, left, top, width, height) => {
    const before = el.getBoundingClientRect()
    const aside = node !== window && (x < left || x + w > left + width)
    node.scrollBy({
      left: aside ? x + Math.min(w, width) / 2 - left - width / 2 : 0,
      top: v + Math.min(h, height) / 2 - top - height / 2,
      behavior: 'instant',
    })
    const after = el.getBoundingClientRect()
    x += after.x - before.x
    v += after.y - before.y
  }
  for (let node = el; node && getComputedStyle(node).position !== 'fixed';) {
    node = parent(node)
    if (!node || node === root) {
      if (!status().locked) into(window, 0, 0, innerWidth, innerHeight)
      break
    }
    const { overflowX, overflowY } = getComputedStyle(node)
    if (!/auto|scroll/.test(overflowX + overflowY)) continue
    const r = node.getBoundingClientRect()
    into(node, r.x + node.clientLeft, r.y + node.clientTop, node.clientWidth, node.clientHeight)
  }
  return [x, v, w, h]
}

function showField(q) {
  let el, box
  if (q.within) {
    el = store.frames?.get(q.within)
    const frame = el && frameView(el)
    if (!frame) return { refused: 'changed' }
    const [x, v, w, h] = q.box
    const l = Math.max(x, 0), t = Math.max(v, 0)
    const right = Math.min(x + w, frame.width), bottom = Math.min(v + h, frame.height)
    box = [frame.x + l * frame.sx, frame.v + t * frame.sy, (right - l) * frame.sx, (bottom - t) * frame.sy]
  } else {
    const boxes = store.sought?.[0] ?? []
    if (!boxes.length || !boxes.every(node => node.isConnected && shown(node))) return { refused: 'changed' }
    el = boxes[0]
    const rects = boxes.map(node => node.getBoundingClientRect())
    const l = Math.min(...rects.map(r => r.left)), t = Math.min(...rects.map(r => r.top))
    box = [l, t, Math.max(...rects.map(r => r.right)) - l, Math.max(...rects.map(r => r.bottom)) - t]
  }
  box = (q.still ? box : bring(el, box)).map(round)
  const [x, v, w, h] = box
  if (!(w > 0 && h > 0 && x < innerWidth && x + w > 0 && v < innerHeight && v + h > 0)) return { refused: 'changed' }
  // From now on this document has the node itself.
  if (!q.field.kind) store.kept.set(q.kept, el)
  return { id: identity(el), box, y: scrollY }
}
