// SPDX-License-Identifier: MPL-2.0
// Previews and searches are geometry only. Thread mode separately projects
// a bounded reading sample and native choices, never typed text.
const EMPTY = []

function shadowRoots(node) {
  let r = node?.getRootNode()
  if (r === document) return EMPTY
  const roots = []
  for (let depth = 0; r && r !== document && depth < 16; depth++) {
    if (!r.host || shadowRoot(r.host) !== r) return null
    roots.push(r)
    r = r.host.getRootNode()
  }
  return r === document ? roots : null
}

function readable(node, shadow = false) {
  const el = node?.parentElement
  if (node?.nodeType !== Node.TEXT_NODE || !el) return false
  const root = node.getRootNode()
  if (root === document) {
    return (
      !el.closest('input,textarea,select,button,[contenteditable]') &&
      getComputedStyle(el).userSelect !== 'none'
    )
  }
  if (!shadow || !shadowRoots(node)) return false
  for (let n = el; n; n = n.getRootNode()?.host) {
    if (n.closest('input,textarea,select,button,[contenteditable]')) return false
  }
  return getComputedStyle(el).userSelect !== 'none'
}

function exposed(el) {
  if (el.getRootNode() === document) {
    return (
      !el.closest('[hidden],[inert],[aria-hidden=true]') &&
      el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
    )
  }
  for (let n = el; n; n = n.getRootNode()?.host) {
    if (n.closest('[hidden],[inert],[aria-hidden=true]')) return false
  }
  return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
}

// All matching elements, also inside shadow roots.
function everywhere(selector, root = document, depth = 0, out = []) {
  if (depth > 16) return out
  for (const el of root.querySelectorAll(selector)) out.push(el)
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT)
  for (let el; (el = walker.nextNode());) {
    const sr = shadowRoot(el)
    if (sr) everywhere(selector, sr, depth + 1, out)
  }
  return out
}

// Only mask copies in read-only text from this document. The viewer writes
// focus values back to the page and must receive them verbatim.
function maskCardNumbers(text) {
  if (privateInput || !/\d(?:[\s-]*\d){11}/.test(text)) return text
  cardFields ??= everywhere(':is(input,textarea,select)[autocomplete*="cc-number" i]')
  for (const el of cardFields) {
    const digits = el.value.replace(/[\s-]/g, '')
    if (digits.length > text.length || !/^\d{12,}$/.test(digits)) continue
    const pattern = new RegExp(digits.split('').join('[\\s-]*'), 'g')
    text = text.replace(pattern, match => match.replace(/\d/g, '•'))
  }
  return text
}

function browserInputLabel(el) {
  if (el.localName !== 'input') return ''
  if (el.type === 'submit' || el.type === 'reset')
    return Array.from(InspectorUtils.getChildrenForNode(el, true, false), n => n.textContent).join('')
  if (el.type === 'file') {
    for (const child of InspectorUtils.getChildrenForNode(el, true, false)) {
      if (child.localName === 'button') return child.textContent
    }
  }
  return ''
}

function controlKind(el, host) {
  if (host) return 'Rich text'
  if (el.localName === 'textarea') return 'Text field'
  if (el.localName === 'button') return 'Button'
  if (el.localName === 'select') return 'List'
  if (el.localName === 'input') {
    if (el.type === 'checkbox') return 'Check box'
    if (el.type === 'radio') return 'Radio button'
    if (el.type === 'file') return 'File upload'
    if (el.type === 'submit') return 'Submit'
    if (el.type === 'reset') return 'Reset'
    if (el.type === 'button' || el.type === 'image') return 'Button'
    if (el.type === 'range') return 'Slider'
    if (el.type === 'color') return 'Color'
    return 'Text field'
  }
  const role = el.getAttribute('role')
  if (role === 'checkbox') return 'Check box'
  if (role === 'radio') return 'Radio button'
  if (role === 'switch') return 'Switch'
  if (role === 'combobox') return 'Combo box'
  if (role === 'gridcell' && el.hasAttribute('aria-selected')) return 'Grid item'
  if (role === 'option') return 'Option'
  return ''
}

function projectedControl(el, id, x, v, budget) {
  if (!exposed(el) || protectedField(at(x, v))) return null
  const host = editingHost(el)
  // The page's own controls inside an editor stay part of that editor.
  if (host ? host !== el : el.closest('[contenteditable]')) return null
  const field = editable(el) || numeric(el)
  const link = el.matches('a[href],[role=link]')
  const label = el.labels?.[0]
  // A label or clickable container may wrap other form controls. Read only
  // the wrapper's own visible text, never the contents of fields inside it.
  const caption = node => {
    if (!node || node.matches('input,textarea,select')) return ''
    const sr = shadowRoot(node)
    if (!sr && !node.querySelector('input,textarea,select,[contenteditable]')) return node.innerText.trim()
    let text = ''
    for (const tree of sr ? [node, sr] : [node]) {
      const nodes = document.createNodeIterator(tree, NodeFilter.SHOW_TEXT)
      for (let n; (n = nodes.nextNode());) {
        const owner = n.parentElement
        if (!owner || owner.closest('input,textarea,select,[contenteditable],script,style') || !exposed(owner))
          continue
        text += n.data
        if (text.length > 400) break
      }
    }
    return text.trim()
  }
  const buttonValue =
    el.localName === 'input' &&
    ((['button', 'submit', 'reset'].includes(el.type) && el.value.trim() && el.value) ||
      (el.type === 'image' && el.getAttribute('alt')))
  let name = maskCardNumbers(
    el.getAttribute('aria-label') ||
    (label && exposed(label) && caption(label)) ||
    el.getAttribute('placeholder') ||
    el.getAttribute('aria-placeholder') ||
    // The text in an editor belongs to the person, like the value of a field.
    (!host && caption(el)) ||
    buttonValue ||
    el.getAttribute('title') ||
    el.querySelector('img[alt]')?.alt ||
    browserInputLabel(el) ||
    ''
  ).trim().replace(/\s+/g, ' ').slice(0, 160).toWellFormed()
  if (el instanceof window.HTMLSelectElement) {
    if (el.matches(':disabled')) return null
    const options = []
    for (const option of el.options) {
      if (hiddenOption(option)) continue
      const { label, value, selected } = option
      // Never truncate an identifier or present an incomplete list as complete.
      const cost = label.length + value.length + 64
      if (cost > budget.remaining || !label.isWellFormed() || !value.isWellFormed())
        return { id, x, v, name, options, truncated: true, ...(el.multiple && { multiple: true }) }
      budget.remaining -= cost
      options.push({ id: identity(option), label, value, selected, disabled: option.matches(':disabled') })
    }
    return { id, x, v, name, options, ...(el.multiple && { multiple: true }) }
  }
  let unnamed = false
  if (!name) {
    name = controlKind(el, host)
    unnamed = el.matches('[role="gridcell"][aria-selected],[role="option"]')
  }
  if (!name) return null
  const item = { id, x, v, name, link, field }
  if (unnamed) item.unnamed = true
  if (host) item.rich = true
  if (el.getAttribute('aria-selected') === 'true') item.selected = true
  return item
}

// Whether a text is on the page, in view or not. It answers only for text that a
// snapshot shows after scrolling, never for what somebody typed.
function pageHas(text) {
  let found = ''
  const collect = (tree, depth) => {
    const walker = document.createTreeWalker(tree, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, node => {
      if (node.nodeType === Node.TEXT_NODE) return NodeFilter.FILTER_ACCEPT
      const shown = node.getClientRects().length ? exposed(node) : getComputedStyle(node).display === 'contents'
      return node.matches('input,textarea,select,[contenteditable],script,style,noscript,template') || !shown
        ? NodeFilter.FILTER_REJECT
        : NodeFilter.FILTER_ACCEPT
    })
    for (let n; (n = walker.nextNode());) {
      if (n.nodeType === Node.TEXT_NODE) {
        if (n.parentElement?.getClientRects().length || n.parentNode === tree) found += n.data
      } else if (depth < 16 && shadowRoot(n)) collect(shadowRoot(n), depth + 1)
    }
  }
  collect(document.body || root, 0)
  // Line breaks between elements depend on their layout, so compare without spaces.
  const plain = value => value.replace(/\s+/g, '')
  return plain(maskCardNumbers(found)).includes(plain(text))
}

function viewportText(nodes, clip) {
  const [left, top, maxX, maxY] = clip || [0, 0, innerWidth, innerHeight]
  const seen = new Set()
  const lines = []
  const range = document.createRange()
  let remaining = 12000
  for (const node of nodes) {
    if (remaining <= 0 || seen.size >= 3200) break
    const el = node.nodeType === 1 ? node : node.parentElement
    if (!el || seen.has(el)) continue
    seen.add(el)
    for (const child of el.childNodes) {
      if (remaining <= 0) break
      if (!readable(child, true) || !child.data.trim() || !exposed(el)) continue
      const roots = shadowRoots(child)
      const opts = roots.length ? { shadowRoots: roots } : undefined
      range.selectNodeContents(child)
      const rects = range.getClientRects()
      for (const r of rects) {
        if (remaining <= 0) break
        const l = Math.max(left, r.left),
          t = Math.max(top, r.top)
        const right = Math.min(maxX, r.right),
          bottom = Math.min(maxY, r.bottom)
        const y = (t + bottom) / 2
        if (right <= l || bottom <= t || at((l + right) / 2, y) !== el) continue
        let part = child.data
        if (rects.length > 1 || l !== r.left || right !== r.right) {
          const a = document.caretPositionFromPoint(l + 0.1, y, opts)
          const b = document.caretPositionFromPoint(right - 0.1, y, opts)
          if (a?.offsetNode !== child || b?.offsetNode !== child) continue
          part = part.substring(a.offset, b.offset)
        }
        const text = part.trim().slice(0, Math.min(remaining, 1000)).toWellFormed()
        if (!text) continue
        lines.push(clip ? { x: (l + right) / 2, v: y, text } : { x: l, v: t, text })
        remaining -= text.length + 1
      }
    }
  }
  lines.sort((a, b) => a.v - b.v || a.x - b.x)
  const text = lines.map(line => line.text).join(' ')
  const masked = maskCardNumbers(text)
  if (!clip) return masked
  // Keep the frame coordinates even if a number spans multiple lines.
  if (masked !== text) {
    let offset = 0
    for (const line of lines) {
      line.text = masked.slice(offset, offset + line.text.length)
      offset += line.text.length + 1
    }
  }
  return lines
}

function caret(x, y) {
  const pos = document.caretPositionFromPoint(x, y)
  const el = pos?.offsetNode
  // A stretched link's ::after can capture the hit over its own label.
  // Choose the closest rendered grapheme boundary in that label only.
  if (
    el?.localName !== 'a' ||
    el.childNodes.length !== 1 ||
    !readable(el.firstChild) ||
    el.firstChild.length > 256
  )
    return pos
  const node = el.firstChild,
    range = document.createRange()
  let best = pos,
    distance = Infinity
  function consider(offset) {
    range.setStart(node, offset)
    range.collapse(true)
    const r = range.getBoundingClientRect()
    if (y >= r.top && y < r.bottom && Math.abs(x - r.left) < distance) {
      best = { offsetNode: node, offset }
      distance = Math.abs(x - r.left)
    }
  }
  for (const part of new Intl.Segmenter().segment(node.data)) consider(part.index)
  consider(node.length)
  return distance <= 16 ? best : pos
}

// A caret can fall on either edge of a letter. Inspect both neighbors,
// but only accept a word whose painted box contains the actual pointer.
function wordAt(pos, x, y) {
  const node = pos.offsetNode
  const words = new Intl.Segmenter(undefined, { granularity: 'word' }).segment(node.data)
  const range = document.createRange()
  for (const index of [pos.offset, pos.offset - 1]) {
    const part = words.containing(index)
    if (!part?.isWordLike) continue
    range.setStart(node, part.index)
    range.setEnd(node, part.index + part.segment.length)
    for (const r of range.getClientRects()) {
      if (x >= r.left && x < r.right && y >= r.top && y < r.bottom) return range
    }
  }
}

function selection(q) {
  // Rich text can be selected, too. Firefox paints that selection itself.
  const host = editingHost(at(q.x, q.v))
  const inHost = node => host && !protectedField(host) && host.contains(node)
  const start = caret(q.x, q.v)
  const end = q.word ? start : caret(q.endX, q.endY)
  const usable = node => readable(node) || (inHost(node) && (!q.word || node.nodeType === Node.TEXT_NODE))
  if (
    !usable(start?.offsetNode) ||
    !usable(end?.offsetNode) ||
    !!inHost(start.offsetNode) !== !!inHost(end.offsetNode) ||
    protectedField(at(q.x, q.v)) ||
    (q.word ? !host && action(at(q.x, q.v)) : protectedField(at(q.endX, q.endY)))
  )
    return { rects: [], selection: '' }
  let range
  if (q.word) {
    range = wordAt(start, q.x, q.v)
    if (!range) return { rects: [], selection: '' }
  } else {
    range = document.createRange()
    range.setStart(start.offsetNode, start.offset)
    range.setEnd(end.offsetNode, end.offset)
    if (range.collapsed) {
      range.setStart(end.offsetNode, end.offset)
      range.setEnd(start.offsetNode, start.offset)
    }
  }
  const rects = []
  for (const r of range.getClientRects()) {
    if (r.bottom > 0 && r.top < innerHeight && r.width && r.height && r.height < 160) rects.push(rect(r))
    if (rects.length >= 320) break
  }
  if (q.describe) return { range, rects }
  if (q.op === 'range') return { rects }
  // A pair of synthesized mouse moves may be coalesced by Gecko. Use its
  // actual caret boundaries instead, without activating a link mid-drag.
  if (host) host.focus({ preventScroll: true })
  const selected = window.getSelection()
  if (q.word) {
    selected.removeAllRanges()
    selected.addRange(range)
  } else selected.setBaseAndExtent(start.offsetNode, start.offset, end.offsetNode, end.offset)
  return {
    rects: host ? [] : rects,
    rich: richState(),
    selection: selected
      .toString()
      .slice(0, 32000)
      .replace(/[\uD800-\uDBFF]$/, ''),
  }
}

// Use structural selectors only. IDs, classes and form values can contain
// personal data. Each embedding document supplies its own part of the path.
function pathTo(el) {
  const path = []
  for (; el && el !== document.documentElement; el = el.parentElement) {
    if (path.length >= 48) return null
    let i = 1
    for (let prev = el.previousElementSibling; prev; prev = prev.previousElementSibling) i++
    path.unshift(':nth-child(' + i + ')')
  }
  return el && [':root', ...path].join(' > ')
}

// Inspect every layer under the crop, including overlays in ancestors of a
// picked frame. Never include a neighbouring frame or a protected field.
function checkCrop(box, paint, frame) {
  const [x, v, w, h] = box
  const nodes = utils.nodesFromRect(x, v, 0, w, h, 0, false, true, false)
  if (utils.paintCount !== paint || utils.isMozAfterPaintPending) return { refused: 'changed' }
  const texts = []
  for (const node of nodes) {
    const el = node.nodeType === 1 ? node : node.parentElement
    if (!el || el === frame) continue
    if (protectedField(el) || fileInput(el)) {
      const r = el.getBoundingClientRect()
      if (r.left < x + w && r.right > x && r.top < v + h && r.bottom > v)
        return { redacted: true }
    }
    if (node.nodeType === 3) texts.push(node.data)
  }
  const text = texts.join(' ')
  return { redacted: maskCardNumbers(text) !== text }
}

// Range.toString includes hidden text, option labels and the original
// contents of textareas. Read only the visible text around form controls.
function pickedText(root, range) {
  const nodes = document.createNodeIterator(root, NodeFilter.SHOW_TEXT)
  let text = ''
  for (let n; (n = nodes.nextNode());) {
    if (range && !range.intersectsNode(n)) continue
    const el = n.parentElement
    if (!el || el.closest('input,textarea,select,script,style') || !exposed(el)) continue
    text += n.data.slice(
      n === range?.startContainer ? range.startOffset : 0,
      n === range?.endContainer ? range.endOffset : undefined
    )
    if (text.length > 4000) break
  }
  return text
}

function describe(q) {
  const node = at(q.x, q.v)
  if (!node || !exposed(node) || node.localName === 'iframe') return { refused: 'moved' }
  const selecting = q.endX !== q.x || q.endY !== q.v
  const el = selecting ? node : action(node) || node
  const selector = pathTo(el)
  if (!selector) return { refused: 'moved' }
  let box, text, rects
  if (selecting) {
    const selected = selection(q)
    if (!selected.range || !selected.rects.length) return { refused: 'moved' }
    const range = selected.range
    text = pickedText(range.commonAncestorContainer, range)
    if (!text.trim() || text.length > 4000) return { refused: 'moved' }
    box = range.getBoundingClientRect()
    rects = selected.rects
  } else {
    box = el.getBoundingClientRect()
    const label = el.ariaLabelledByElements?.[0] || el.labels?.[0]
    text = el.getAttribute('aria-label') || (label && pickedText(label).trim()) ||
      el.getAttribute('placeholder') || el.getAttribute('aria-placeholder') ||
      pickedText(el).trim() || el.getAttribute('title') || el.getAttribute('alt') ||
      el.querySelector('img[alt]')?.alt || el.getAttribute('name') || ''
  }
  const [left, top, right, bottom] = q.clip || [0, 0, innerWidth, innerHeight]
  const x = Math.max(left, box.left), v = Math.max(top, box.top)
  const w = Math.min(right, box.right) - x, h = Math.min(bottom, box.bottom) - v
  if (w <= 0 || h <= 0) return { refused: 'moved' }
  const crop = [x, v, w, h]
  const check = checkCrop(crop, q.paint)
  if (check.refused) return check
  const label = maskCardNumbers(text)
  return {
    rects: rects || [crop],
    description: {
      id: identity(el), selector, box: crop, frames: [], tag: el.localName,
      text: label.trim().replace(/\s+/g, ' ').slice(0, selecting ? 4000 : 160).toWellFormed(),
      redacted: check.redacted || !!protectedField(el) || fileInput(el) || label !== text,
    },
  }
}

function find(text) {
  const documentRange = document.createRange()
  documentRange.selectNodeContents(document.body || root)
  let start = documentRange.cloneRange()
  const end = documentRange.cloneRange()
  start.collapse(true)
  end.collapse(false)
  const finder = Cc['@mozilla.org/embedcomp/rangefind;1'].createInstance(Ci.nsIFind)
  finder.caseSensitive = false
  finder.matchDiacritics = false
  // Only document-relative results can be jumped to by the local scroller.
  const excluded = new Map()
  function outOfFlow(el) {
    if (!el || el === root) return false
    if (!excluded.has(el)) {
      const style = getComputedStyle(el)
      const isolated =
        style.position === 'fixed' ||
        style.position === 'sticky' ||
        (el.scrollHeight > el.clientHeight + 1 && /^(auto|scroll)$/.test(style.overflowY))
      excluded.set(el, isolated || outOfFlow(parent(el)))
    }
    return excluded.get(el)
  }
  const matches = []
  for (let i = 0; i < 2000; i++) {
    const hit = finder.Find(text, documentRange, start, end)
    if (!hit || hit.collapsed) return { matches }
    start = hit.cloneRange()
    start.collapse(false)
    if (!readable(hit.startContainer) || outOfFlow(hit.startContainer.parentElement)) continue
    const boxes = []
    for (const r of hit.getClientRects()) {
      if (r.width && r.height && r.x < innerWidth && r.right > 0 && r.y + scrollY >= 0)
        boxes.push([round(r.x), round(r.y + scrollY), round(r.width), round(r.height)])
      if (boxes.length === 12) break
    }
    if (!boxes.length) continue
    if (matches.length === 500) break
    matches.push(boxes)
  }
  return { matches, limited: true }
}
