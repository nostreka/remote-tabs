// SPDX-License-Identifier: MPL-2.0
// Geometry is a prediction for local cursor feedback. Only interact() authorizes clicks.
function map(q) {
  const state = status()
  const origin = q.top ?? state.y
  const screen = q.top == null
  const delta = origin - state.y
  const boxes = [],
    panels = [],
    scrolls = []
  const layers = new Map(),
    owners = new Map(),
    seen = new Set()
  const anchors = new Map()
  const emitted = new Set(),
    through = new Set(),
    clips = new Map()
  const page = [0, delta, innerWidth, delta + innerHeight]
  const fallback = []
  const nodes = utils.nodesFromRect(0, delta, 0, innerWidth, innerHeight, 0, !screen, true, false)

  function layer(el) {
    if (!el || el === root) return -1
    if (layers.has(el)) return layers.get(el)
    const ancestor = parent(el)
    let id = layer(ancestor)
    const style = getComputedStyle(el)
    const fixed = style.position === 'fixed' || through.has(ancestor)
    if (fixed && style.pointerEvents === 'none') through.add(el)
    const pinned = fixed || (style.position === 'sticky' && style.top !== 'auto')
    // A transparent overlay container can cover the entire screen while
    // only its children participate in hit testing (dialogs, toasts).
    if (id === -1 && pinned && style.pointerEvents !== 'none' && style.opacity !== '0') {
      const [x, y, w, h] = rect(el.getBoundingClientRect())
      const top = fixed ? null : parseFloat(style.top)
      if (w >= 2 && h >= 2 && x < innerWidth && x + w > 0) {
        id = panels.length
        const end =
          top === null
            ? state.height
            : round(
                (el.offsetParent || el.parentElement || root).getBoundingClientRect().bottom + state.y
              )
        panels.push([x, y, w, h, top, identity(el), end])
      }
    } else if (id !== -1 && panels[id][4] === null && style.position === 'absolute') {
      // Menus and callouts can extend beyond the fixed navigation bar.
      const [x, y, w, h] = rect(el.getBoundingClientRect())
      const [, py, , ph] = panels[id]
      if (
        w >= 40 &&
        w < innerWidth &&
        h >= 22 &&
        h < innerHeight &&
        y + h > py + ph + 12 &&
        y < innerHeight &&
        x < innerWidth &&
        x + w > 0
      ) {
        id = panels.length
        panels.push([x, y, w, h, null, identity(el), state.height])
      }
    }
    layers.set(el, id)
    // An ellipsized link can have a much wider DOMRect than the visible text.
    let clip = fixed ? page : clips.get(ancestor) || page
    if (el !== document.body && (style.overflowX !== 'visible' || style.overflowY !== 'visible')) {
      const r = el.getBoundingClientRect()
      if (r.width && r.height) {
        const [l, t, right, bottom] = clip
        clip = [
          style.overflowX === 'visible' ? l : Math.max(l, round(r.left)),
          style.overflowY === 'visible' ? t : Math.max(t, round(r.top)),
          style.overflowX === 'visible' ? right : Math.min(right, round(r.right)),
          style.overflowY === 'visible' ? bottom : Math.min(bottom, round(r.bottom)),
        ]
      }
    }
    clips.set(el, clip)
    if (
      scrolls.length < 24 &&
      el.scrollHeight > el.clientHeight + 1 &&
      /^(auto|scroll)$/.test(style.overflowY) &&
      el.clientHeight > 30
    ) {
      const [x, y, w, h] = rect(el.getBoundingClientRect())
      scrolls.push([
        identity(el),
        x,
        y - delta,
        w,
        h,
        el.scrollTop,
        el.scrollHeight - el.clientHeight,
        id,
      ])
    }
    return id
  }

  function owner(el) {
    if (!owners.has(el)) owners.set(el, action(el))
    return owners.get(el)
  }
  function emit(node, target, panel) {
    if (seen.has(node) || boxes.length >= 1500) return
    seen.add(node)
    const clip = clips.get(parent(node)) || page
    const entries = target.matches(selector) ? boxes : fallback
    for (const r of node.getClientRects()) {
      if (emitted.size >= 1500) break
      const l = Math.max(clip[0], round(r.left)),
        t = Math.max(clip[1], round(r.top))
      const right = Math.min(clip[2], round(r.right)),
        bottom = Math.min(clip[3], round(r.bottom))
      if (l >= right || t >= bottom) continue
      const id = identity(target)
      const key = [id, l, t, right, bottom, panel].join()
      if (emitted.has(key)) continue
      emitted.add(key)
      const match = (x, y) => owner(at(x, y, !screen)) === target
      if (!match((l + right) / 2, (t + bottom) / 2)) {
        // Cards frequently have interactive media above a stretched link.
        // Test its visible edges before discarding the surrounding link.
        if (
          node !== target ||
          !target.matches('a,button,label,[role="button"]') ||
          right - l < 6 ||
          bottom - t < 6 ||
          !(
            match(l + 2, t + 2) ||
            match(right - 2, t + 2) ||
            match(l + 2, bottom - 2) ||
            match(right - 2, bottom - 2)
          )
        )
          continue
      }
      const kind = editable(target) ? (target.localName === 'textarea' ? 2 : 1) : 0
      entries.push([id, l, t - delta, right - l, bottom - t, kind, panel])
    }
  }

  for (const node of nodes) {
    if (layers.size > 3200 || emitted.size >= 1500) break
    const el = node.nodeType === 1 ? node : node.parentElement
    if (!el || seen.has(el)) continue
    const panel = layer(el)
    if (!screen && panel !== -1) continue
    if (
      (!screen || state.y === 0) &&
      panel === -1 &&
      /^(a|p|img|h[1-6]|article|li|picture|section)$/.test(el.localName)
    ) {
      const r = el.getBoundingClientRect()
      const band = Math.floor((r.top - delta) / 120)
      if (
        r.width >= 30 &&
        r.height >= 12 &&
        band >= 0 &&
        band < 7 &&
        (!anchors.has(band) || el.localName === 'img')
      ) {
        anchors.set(band, {
          el,
          y: round(r.top + state.y),
          x: round(r.x),
          width: round(r.width),
          image: el.localName === 'img' && !el.complete,
        })
      }
    }
    const target = owner(el)
    if (!target || target.hidden || control(target)?.disabled || protectedField(target)) continue
    if (!seen.has(target)) {
      emit(target, target, panel)
      // A stretched ::after link often covers an entire card. Gecko exposes
      // the generated boxes even when the link itself only wraps a heading.
      for (const child of InspectorUtils.getChildrenForNode(target, true, false)) {
        if (
          child.nodeName === '_moz_generated_content_after' ||
          child.nodeName === '_moz_generated_content_before'
        )
          emit(child, target, panel)
      }
    }
    if (el !== target) emit(el, target, panel)
  }
  boxes.push(...fallback)
  if (screen) {
    // A late banner or font swap can invalidate prefetched strips even if
    // the total page height stays constant. Keep only a handful of anchors.
    state.stale = []
    for (const [top, records] of store.strips) {
      let moved = 0,
        loaded = false
      for (const a of records) {
        if (!a.el.isConnected) {
          moved++
          continue
        }
        const r = a.el.getBoundingClientRect()
        if (
          Math.abs(r.top + state.y - a.y) > 3 ||
          Math.abs(r.x - a.x) > 3 ||
          Math.abs(r.width - a.width) > 3
        )
          moved++
        if (a.image && a.el.complete && a.el.naturalWidth) loaded = true
      }
      if (loaded || (moved && moved >= records.length / 3)) state.stale.push(top)
    }
    if (store.pointer) {
      const { x, v } = store.pointer
      state.pointer = { x, v, ...hit(x, v) }
    }
    if (store.editing) {
      const prev = store.editing.id
      const f = field(false)
      if (f && f.id === prev) state.field = { id: f.id, box: f.box, font: f.font, pad: f.pad }
    }
  }
  if ((!screen || state.y === 0) && anchors.size) {
    store.strips.delete(origin)
    store.strips.set(origin, Array.from(anchors.values()))
    if (store.strips.size > 20) store.strips.delete(store.strips.keys().next().value)
  }
  return { ...state, boxes, panels: screen ? panels : [], scrolls: screen ? scrolls : [] }
}
