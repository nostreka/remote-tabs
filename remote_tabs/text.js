// SPDX-License-Identifier: MPL-2.0
// Geometry only for previews and searches. Return text exclusively on a
// completed selection, never an editor value or a document transcript.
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
  const start = caret(q.x, q.v)
  const end = q.word ? start : caret(q.endX, q.endY)
  if (
    !readable(start?.offsetNode) ||
    !readable(end?.offsetNode) ||
    protectedField(at(q.x, q.v)) ||
    (q.word ? action(at(q.x, q.v)) : protectedField(at(q.endX, q.endY)))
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
  const selected = window.getSelection()
  if (q.word) {
    selected.removeAllRanges()
    selected.addRange(range)
  } else selected.setBaseAndExtent(start.offsetNode, start.offset, end.offsetNode, end.offset)
  return {
    rects,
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
