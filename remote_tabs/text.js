// SPDX-License-Identifier: MPL-2.0
// Previews and searches are geometry only. Thread mode separately projects
// a bounded reading sample and native choices, never typed text.
function readable(node) {
  const el = node?.parentElement
  return (
    node?.nodeType === Node.TEXT_NODE &&
    el &&
    node.getRootNode() === document &&
    !el.closest('input,textarea,select,button,[contenteditable]') &&
    getComputedStyle(el).userSelect !== 'none'
  )
}

function exposed(el) {
  return (
    !el.closest('[hidden],[inert],[aria-hidden=true]') &&
    el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
  )
}

// Only mask copies in read-only text from this document. The viewer writes
// focus values back to the page and must receive them verbatim.
function maskCardNumbers(text) {
  if (privateInput || !/\d(?:[\s-]*\d){11}/.test(text)) return text
  for (const el of document.querySelectorAll(':is(input,textarea,select)[autocomplete*="cc-number" i]')) {
    const digits = el.value.replace(/[\s-]/g, '')
    if (digits.length > text.length || !/^\d{12,}$/.test(digits)) continue
    const pattern = new RegExp(digits.split('').join('[\\s-]*'), 'g')
    text = text.replace(pattern, match => match.replace(/\d/g, '•'))
  }
  return text
}

function projectedControl(el, id, x, v, budget) {
  if (!exposed(el) || protectedField(at(x, v))) return null
  const host = editingHost(el)
  // The page's own controls inside an editor stay part of that editor.
  if (host ? host !== el : el.closest('[contenteditable]')) return null
  const field = editable(el)
  const link = el.matches('a[href],[role=link]')
  const label = el.labels?.[0]
  // A label or clickable container may wrap other form controls. Don't
  // include their contents, even when the wrapper itself is readable.
  const caption = node => {
    if (!node || node.matches('input,textarea,select') || node.querySelector('textarea,[contenteditable]'))
      return ''
    return node.innerText
  }
  let name = maskCardNumbers(
    el.getAttribute('aria-label') ||
    (label && exposed(label) && caption(label)) ||
    el.getAttribute('placeholder') ||
    el.getAttribute('aria-placeholder') ||
    // The text in an editor belongs to the person, like the value of a field.
    (!host && caption(el)) ||
    el.getAttribute('title') ||
    el.querySelector('img[alt]')?.alt ||
    ''
  ).trim().replace(/\s+/g, ' ').slice(0, 160).toWellFormed()
  if (el instanceof window.HTMLSelectElement && !el.multiple) {
    if (el.matches(':disabled')) return null
    const options = []
    for (const option of el.options) {
      if (hiddenOption(option)) continue
      const { label, value, selected } = option
      // Never truncate an identifier or present an incomplete list as complete.
      const cost = label.length + value.length + 64
      if (cost > budget.remaining || !label.isWellFormed() || !value.isWellFormed())
        return { id, x, v, name, options, truncated: true }
      budget.remaining -= cost
      options.push({ id: identity(option), label, value, selected, disabled: option.matches(':disabled') })
    }
    return { id, x, v, name, options }
  }
  if (!name && host) name = 'Rich text'
  if (!name) return null
  const item = { id, x, v, name, link, field }
  if (host) item.rich = true
  if (el.getAttribute('aria-selected') === 'true') item.selected = true
  return item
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
      if (!readable(child) || !child.data.trim() || !exposed(el)) continue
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
          const a = document.caretPositionFromPoint(l + 0.1, y)
          const b = document.caretPositionFromPoint(right - 0.1, y)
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
