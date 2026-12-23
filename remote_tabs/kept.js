// SPDX-License-Identifier: MPL-2.0
// Remember a field an agent points at, and find it again for the person who
// arrives later. The same document usually has the node itself. After a reload,
// or once the site has replaced the node, only a description is left, never with
// a value, and exactly one field may fit it. Nothing here clicks, focuses, types or submits.
function keptField(q) {
  // An agent works in a person's own tab there, and nobody arrives later.
  if (desktop) return { refused: 'request' }
  store.kept ??= new Map()
  for (const id of store.kept.keys()) if (!q.live.includes(id)) store.kept.delete(id)
  if (q.op === 'seek') return seekField(q)
  if (q.op === 'show') return showField(q)
  if (Math.abs(scrollY - q.y) > 0.25) return { refused: 'moved' }
  return keepControl(q)
}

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

function shown(el) {
  const { width, height } = el.getBoundingClientRect()
  return width > 0 && height > 0 && exposed(el)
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
    el.getAttribute('aria-label') || read(el.ariaLabelledByElements?.[0]) || read(el.labels?.[0]) ||
    el.getAttribute('placeholder') || el.getAttribute('aria-placeholder') || (!chosen && read(el)) || caption ||
    el.getAttribute('title') || el.querySelector('img[alt]')?.alt || ''
  return text.replace(/\d(?:[\s-]*\d){11,}/g, '•').trim().replace(/\s+/g, ' ').slice(0, 200).toWellFormed()
}

// Many forms have neither a name nor an address of their own. What their button
// says tells a sign-in from a newsletter. A number in an ID is often random.
const formOf = ({ form }) => {
  if (!form) return ''
  const id = form.getAttribute('id') || ''
  const button = Array.from(form.elements).find(el => el.type === 'submit')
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
      if (identity(node) === q.id && !protectedField(node) && shown(node)) {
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
    // Two of a kind stay two of a kind, even if one is gone later.
    let same = 0
    for (const node of elements()) if (fits(node, details) && ++same > 1) break
    if (same !== 1) details = null
  }
  return { site: site(), details }
}

function fieldsOfKind(kind) {
  const usable = el => !el.disabled && !el.readOnly && shown(el)
  if (kind === 'card') return cardNumberInputs().filter(usable).map(el => [el])
  const wanted = kind === 'code' ? 'otp' : 'password'
  const fields = []
  for (const el of elements()) {
    if (loginKind(el) !== wanted || cardField(el) || !usable(el)) continue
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

// Count what fits in this document and list the frames that can hold more.
function seekField(q) {
  const { kind, details, frames: path } = q.field
  const depth = q.depth
  let inner = []
  store.sought = []
  const known = store.kept.get(q.kept)
  // Many sites render a form again and drop the old nodes. A hidden one stays.
  if (known && (known.isConnected || !details)) {
    if (known.isConnected && shown(known)) {
      if (known.localName === 'iframe') inner = [known]
      else store.sought = [[known]]
    }
  } else if (document.readyState !== 'loading' && (kind || !depth || path[depth - 1] === site())) {
    // While a page still arrives, the first of two can look like the only one.
    if (kind) store.sought = fieldsOfKind(kind)
    const here = details && depth === path.length
    for (const el of elements()) {
      if (here && fits(el, details)) store.sought.push([el])
      if (el.localName === 'iframe' && depth < (kind ? 4 : path.length)) inner.push(el)
    }
  }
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
  box = bring(el, box).map(round)
  const [x, v, w, h] = box
  if (!(w > 0 && h > 0 && x < innerWidth && x + w > 0 && v < innerHeight && v + h > 0)) return { refused: 'changed' }
  // From now on this document has the node itself.
  if (!q.field.kind) store.kept.set(q.kept, el)
  return { id: identity(el), box }
}
