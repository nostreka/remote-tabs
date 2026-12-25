// SPDX-License-Identifier: MPL-2.0
// A floating button or footer is visible twice during a gesture if it is
// baked into the first strip as well as pinned locally. Read the pixels
// behind small fixed elements in one task. The page never gains a class,
// style attribute or stylesheet node. Only numeric selectors enter the rule.
function nthPath(el) {
  const path = []
  for (let n = el; n && n !== document.documentElement; n = n.parentElement) {
    let i = 1
    for (let prev = n.previousElementSibling; prev; prev = prev.previousElementSibling) i++
    path.unshift(':nth-child(' + i + ')')
  }
  return path.length ? ':root > ' + path.join(' > ') : null
}

function underlay(nodes) {
  const regions = [],
    selectors = []
  let budget = (innerWidth * innerHeight) / 4
  for (const el of nodes) {
    if (
      !el.isConnected ||
      el.getRootNode() !== document ||
      el.closest('dialog,[role=dialog],[aria-modal=true]')
    )
      continue
    const box = el.getBoundingClientRect()
    const l = Math.max(0, Math.floor(box.left)),
      t = Math.max(0, Math.floor(box.top))
    const w = Math.min(innerWidth, Math.ceil(box.right)) - l
    const h = Math.min(innerHeight, Math.ceil(box.bottom)) - t
    if (!t || w <= 0 || h <= 0 || w * h > budget) continue
    const selector = nthPath(el)
    if (!selector) continue
    selectors.push(selector)
    regions.push({ el, l, t, w, h })
    budget -= w * h
    if (regions.length === 6) break
  }
  if (!regions.length) return []
  const uri = 'data:text/css,' + encodeURIComponent(selectors.join(',') + '{opacity:0!important}')
  const images = []
  const scale = devicePixelRatio
  // drawWindow is synchronous. Remove the user rule before scripts or events can run.
  utils.loadSheetUsingURIString(uri, utils.USER_SHEET)
  try {
    for (const { el, l, t, w, h } of regions) {
      if (getComputedStyle(el).opacity !== '0') continue
      const canvas = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
      canvas.width = w * scale
      canvas.height = h * scale
      const ctx = canvas.getContext('2d', { alpha: false, willReadFrequently: true })
      ctx.scale(scale, scale)
      ctx.drawWindow(window, l, t, w, h, 'white')
      images.push([l * scale, t * scale, canvas.toDataURL('image/png').split(',')[1]])
    }
  } finally {
    utils.removeSheetUsingURIString(uri, utils.USER_SHEET)
  }
  return images
}

// A snapshot crosses process boundaries. A banner can move a link after
// measurement, even when neither the scroll offset nor page height changes.
// Check just the rectangles that contributed to local interaction, so an
// unrelated animation or caret blink never forces a second capture.
function insideOffloaded(node) {
  if (!store.offloadedEls?.size) return false
  for (let n = node.nodeType === 1 ? node : node.parentElement; n; n = parent(n)) {
    if (store.offloadedEls.has(n)) return true
  }
  return false
}

function movedTargets() {
  const targets = store.targets
  store.targets = null
  if (!targets) return false
  for (const [node, before] of targets) {
    if (insideOffloaded(node)) continue
    const after = node.getClientRects()
    if (before.length !== after.length) return true
    for (let i = 0; i < before.length; i++) {
      const a = before[i],
        b = after[i]
      if (
        Math.abs(a.x - b.x) > 1 ||
        Math.abs(a.y - b.y) > 1 ||
        Math.abs(a.width - b.width) > 1 ||
        Math.abs(a.height - b.height) > 1
      )
        return true
    }
  }
  return false
}

// An offscreen photo can replace a complete placeholder without a paint
// or a layout change. Keep no image bytes or URLs in the interaction map.
function loadedPhoto(event) {
  if (!event.isTrusted || event.target.localName !== 'img') return
  store.fresh.set(event.target, ++store.photos)
  for (const strip of store.strips.values()) {
    if (!strip.loaded && strip.images.has(event.target)) {
      strip.loaded = true
      store.loads++
    }
  }
}

// The frame's content quad excludes its border and padding. Only an
// axis-aligned embedding has a simple mapping for our rectangular editor.
function frameView(el) {
  const id = el.browsingContext?.id
  if (!id || !el.isConnected || !exposed(el)) return null
  const quad = el.getBoxQuads({ box: 'content' })[0]
  if (!quad) return null
  const { p1, p2, p3, p4 } = quad
  if (p1.x !== p4.x || p1.y !== p2.y || p3.x !== p2.x || p3.y !== p4.y) return null
  const style = getComputedStyle(el)
  const width = el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
  const height = el.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
  const sx = (p2.x - p1.x) / width,
    sy = (p4.y - p1.y) / height
  if (!(sx > 0 && sy > 0 && width > 0 && height > 0)) return null
  return { id, rev: revision(), y: scrollY, x: p1.x, v: p1.y, sx, sy, width, height }
}

// Only this sandbox knows the embedding element. Recheck it and the
// ancestor's hit test both after reading the child and before dispatch.
function remoteFrame(frame, points, enter, crop, paint) {
  // A held button also has to go up in a frame that the page moved or hid.
  if (enter === 'held') {
    const el = store.entered?.get(frame.id)?.deref()
    return el?.isConnected ? el : null
  }
  const el = store.frames?.get(frame.id)
  const live = el && frameView(el)
  if (!live || !Object.keys(live).every(k => live[k] === frame[k])) return null
  const visible = ([x, v]) => at(x, v) === el
  if (enter) {
    if (points && !points.every(visible)) return null
    store.entered ??= new Map()
    store.entered.set(frame.id, new WeakRef(el))
    return el
  }
  if (crop) {
    const selector = pathTo(el)
    if (!selector || !points.every(visible)) return null
    cardFields = null
    try {
      return { selector, ...checkCrop(crop, paint, el) }
    } finally {
      cardFields = null
    }
  }
  return points.map(visible)
}

// The directions in which a finger moves something in the page instead of
// scrolling it: 1 for sideways, 2 for up and down, 3 for both.
function fingers({ touchAction }) {
  if (/auto|manipulation/.test(touchAction)) return 0
  return (/pan-(x|left|right)/.test(touchAction) ? 0 : 1) | (/pan-(y|up|down)/.test(touchAction) ? 0 : 2)
}
// Touch screens decide before the finger moves, so the viewer has to know
// these areas in advance.
function touchArea(el, style, above) {
  if (el.localName !== 'input' || el.type !== 'range') return above | fingers(style)
  return above | (el.clientWidth < el.clientHeight ? 2 : 1)
}
// Where it can be touched now, as [x, v, width, height, directions].
function visibleArea(el, clip, area) {
  const r = el.getBoundingClientRect()
  const l = Math.max(clip[0], r.left),
    t = Math.max(clip[1], r.top)
  const w = Math.min(clip[2], r.right) - l,
    h = Math.min(clip[3], r.bottom) - t
  if (w <= 0 || h <= 0) return []
  // Something else may cover it, such as a dialog.
  let top = at(l + w / 2, t + h / 2)
  while (top && top !== el) top = parent(top)
  return top ? [[...[l, t, w, h].map(round), area]] : []
}

// Geometry is a prediction for local cursor feedback. Only interact() authorizes clicks.
function map(q) {
  // Photos decode on other threads meanwhile.
  if (q.photos) sharePhotos(q)
  const state = status()
  store.targets = []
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
  const images = new WeakSet()
  let late = false
  const emitted = new Set(),
    through = new Set(),
    clips = new Map(),
    touch = new Map(),
    drags = []
  const controls = screen && q.thread ? new Map() : null
  const tiles = controls ? new Map() : null
  const editors = new Set()
  const inputs = new Set()
  const optionBudget = { remaining: q.options ?? 64000 }
  if (screen) {
    store.frames = new Map()
    state.frames = []
    store.thread = !!q.thread
    // Resolve a remounted search field before assigning any hit points.
    if (store.editing && (!q.clip || focused())) {
      const prev = store.editing.id
      const f = field(false)
      if (f && f.id === prev) state.field = { id: f.id, box: f.box, font: f.font, pad: f.pad }
    }
  }
  const page = q.clip || [0, delta, innerWidth, delta + innerHeight]
  const fallback = [],
    fixedNodes = []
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
        if (screen && fixed && y > 0) fixedNodes.push(el)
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
    const above = touch.get(ancestor) || 0
    const area = touchArea(el, style, above)
    touch.set(el, area)
    if (screen && area !== above && drags.length < 24) drags.push([el, clips.get(ancestor) || page, area])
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
  // A hit includes the leading edge and excludes the trailing edge. Rounding
  // both up to the device grid preserves that rule at fractional glyph edges.
  const edge = n => Math.ceil(n * devicePixelRatio) / devicePixelRatio
  function emit(node, target, panel) {
    if (seen.has(node) || boxes.length >= 1500) return
    seen.add(node)
    const clip = clips.get(parent(node)) || page
    const entries = target.matches(selector) ? boxes : fallback
    const rects = node.getClientRects()
    const previous = entries.length
    for (const r of rects) {
      if (emitted.size >= 1500) break
      const l = Math.max(clip[0], edge(r.left)),
        t = Math.max(clip[1], edge(r.top))
      const right = Math.min(clip[2], edge(r.right)),
        bottom = Math.min(clip[3], edge(r.bottom))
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
      let kind = 0
      if (editable(target)) {
        const login = loginKind(target)
        kind = login === 'password' ? 3 : login === 'otp' ? 4 : multiline(target) ? 2 : 1
      }
      entries.push([id, l, t - delta, right - l, bottom - t, kind, panel])
      if (target.isContentEditable) editors.add(id)
      if (controls && !controls.has(id) && !tiles.has(id) && (controls.size < 130 || tiles.size < 500)) {
        const x = Math.floor((l + right) / 2),
          v = Math.floor((t + bottom) / 2)
        if (match(x, v)) {
          const item = projectedControl(target, id, x, v, optionBudget)
          if (item) {
            if (item.unnamed) {
              if (tiles.size < 500) tiles.set(id, item)
            } else if (controls.size < 130) {
              controls.set(id, item)
            }
          }
        }
      }
    }
    if (entries.length > previous) store.targets.push([node, rects])
  }

  for (const node of nodes) {
    if (layers.size > 3200 || emitted.size >= 1500) break
    const el = node.nodeType === 1 ? node : node.parentElement
    if (!el || seen.has(el)) continue
    const panel = layer(el)
    if (screen && el.localName === 'iframe' && store.frames.size < 12) {
      const frame = frameView(el)
      if (frame && !store.frames.has(frame.id)) {
        const [l, t, right, bottom] = clips.get(el) || page
        const { x, v, sx, sy } = frame
        frame.panel = panel
        frame.clip = [
          Math.max(0, (l - x) / sx),
          Math.max(0, (t - v) / sy),
          Math.min(frame.width, (right - x) / sx),
          Math.min(frame.height, (bottom - v) / sy),
        ]
        store.frames.set(frame.id, el)
        state.frames.push(frame)
      }
    }
    if (!screen && panel !== -1) continue
    if (
      (!screen || state.y === 0) &&
      panel === -1 &&
      /^(a|p|img|h[1-6]|article|li|picture|section)$/.test(el.localName)
    ) {
      const r = el.getBoundingClientRect()
      if (el.localName === 'img' && r.width >= 30 && r.height >= 12) {
        images.add(el)
        // Load does not cross a shadow boundary.
        const tree = el.getRootNode()
        const known = store.trees.has(tree)
        if (!known) {
          store.trees.add(tree)
          tree.addEventListener('load', loadedPhoto, true)
        }
        // The capture may have started before this photo arrived.
        if (q.since != null)
          late ||= known ? store.fresh.get(el) > q.since : el.complete && !!el.currentSrc
      }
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
        })
      }
    }
    if (privateInput && screen && el.localName === 'input') inputs.add(el)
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
  // A picture of the page would show them, unlike the text. The limits above don't apply here.
  if (desktop) {
    const frames = new Set(store.frames?.values())
    const filled = el => (el.isContentEditable ? el.textContent.trim() : el.value)
    state.covered = Array.from(nodes)
      .filter(el =>
        el.localName === 'iframe'
          ? !frames.has(el) && exposed(el)
          : el.nodeType === 1 &&
            el.matches('input,textarea,select,[contenteditable]') &&
            protectedField(el) &&
            filled(el),
      )
      .map(el => rect(el.getBoundingClientRect()))
  }
  state.drags = drags.flatMap(entry => visibleArea(...entry))
  boxes.push(...fallback)
  state.editors = [...editors]
  if (inputs.size) state.login = signInFields([...inputs])
  if (controls) {
    const primary = Array.from(controls.values())
    const room = Math.max(0, 130 - primary.length)
    const extra = room
      ? Array.from(tiles.values()).sort((a, b) => a.v - b.v || a.x - b.x).slice(0, room)
      : []
    state.controls = [...primary, ...extra].sort((a, b) => a.v - b.v || a.x - b.x)
    state.text = viewportText(nodes, q.clip)
    state.optionsLeft = optionBudget.remaining
    // The text a waiting agent looks for may lie outside the view.
    if (q.wanted) state.found = pageHas(q.wanted)
    state.clickModifiers = true
    state.canvasInput = true
    state.colorScheme = true
  }
  // Only the frame currently under the pointer contributes a fresh hit.
  if (screen && q.pointer && (q.clip || q.pointer.rev === state.rev)) {
    const { x, v } = q.pointer
    state.pointer = { x, v, ...hit(x, v) }
    const el = at(x, v)
    const frame = el && state.frames.find(f => store.frames.get(f.id) === el)
    if (frame) frame.pointer = { x: (x - frame.x) / frame.sx, v: (v - frame.v) / frame.sy }
  }
  if (q.clip) {
    // The child document scrolls inside its embedding element. Its fixed
    // descendants move with that element in the viewer, too.
    if (!state.locked && state.height > innerHeight)
      scrolls.push([identity(root), 0, 0, innerWidth, innerHeight, state.y, state.height - innerHeight, -1])
    return { ...state, base: store.base, boxes, scrolls }
  }
  if (screen) {
    store.fixed = fixedNodes
    // A late banner or font swap can invalidate prefetched strips even if
    // the total page height stays constant. Keep only a handful of anchors.
    state.stale = []
    for (const [top, { records, loaded }] of store.strips) {
      let moved = 0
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
      }
      if (loaded || (moved && moved >= records.length / 3)) state.stale.push(top)
    }
  }
  if (!screen || state.y === 0) {
    store.strips.delete(origin)
    store.strips.set(origin, { records: Array.from(anchors.values()), images, loaded: late })
    if (late) store.loads++
    if (store.strips.size > 20) store.strips.delete(store.strips.keys().next().value)
  }
  if (!desktop && origin === 0 && (!screen || q.previous !== state.rev || state.stale.includes(0))) {
    state.under = state.locked ? [] : underlay(store.fixed || [])
  }
  if (screen && !desktop && !q.clip) {
    if (q.animations) state.anims = cssAnimations(layer)
    else watchOffloaded([])
    state.mutated = store.mutated
  }
  return { ...state, boxes, panels: screen ? panels : [], scrolls: screen ? scrolls : [] }
}

// Send the parent process the original files of the photos in this capture,
// with the pixels that a viewer gets from them. The photos are already decoded
// here. Drawing them the way static/transport.js does gives the same pixels.
const PHOTOS = ['image/jpeg', 'image/webp', 'image/avif', 'image/png']
const PHOTO_MIN = 128 * 128
async function sharePhotos({ photos: turn, top = scrollY }) {
  const { NetUtil } = ChromeUtils.importESModule('resource://gre/modules/NetUtil.sys.mjs')
  const D = devicePixelRatio
  const width = Math.round(innerWidth * D),
    height = Math.round(innerHeight * D)
  const share = async el => {
    const request = el.complete && shownBy(el)
    if (!request?.image || !PHOTOS.includes(request.mimeType) || request.image.animated) return
    const quad = el.getBoxQuads({ box: 'content' })[0]
    if (!quad) return
    const { p1, p2, p3, p4 } = quad
    if (p1.x !== p4.x || p1.y !== p2.y || p3.x !== p2.x || p3.y !== p4.y) return
    const { objectFit, objectPosition } = getComputedStyle(el)
    let w = p2.x - p1.x,
      h = p4.y - p1.y,
      l = p1.x,
      t = p1.y + scrollY - top
    if (!(w > 0 && h > 0)) return
    const x = Math.max(0, Math.round(l * D)),
      y = Math.max(0, Math.round(t * D))
    const cw = Math.min(width, Math.round((l + w) * D)) - x,
      ch = Math.min(height, Math.round((t + h) * D)) - y
    if (cw <= 0 || ch <= 0 || cw * ch < PHOTO_MIN) return
    if (objectFit !== 'fill') {
      const at = objectPosition.match(/^([\d.]+)% ([\d.]+)%$/)
      const scale = { cover: Math.max, contain: Math.min }[objectFit]?.(w / el.naturalWidth, h / el.naturalHeight)
      if (!at || !scale) return
      l += ((w - el.naturalWidth * scale) * at[1]) / 100
      t += ((h - el.naturalHeight * scale) * at[2]) / 100
      w = el.naturalWidth * scale
      h = el.naturalHeight * scale
    }
    const dx = Math.round(l * D),
      dy = Math.round(t * D)
    const dw = Math.round((l + w) * D) - dx,
      dh = Math.round((t + h) * D) - dy
    if (dw * dh > 4 * width * height) return
    const stream = await original(el, el.currentSrc)
    const size = stream?.available()
    // A lossless pixel of a photo rarely takes more than a byte or two.
    if (!size || size > cw * ch) return
    const file = NetUtil.readInputStream(stream, size)
    const smaller = request.image.width > dw
    const bitmap = await createImageBitmap(el, {
      colorSpaceConversion: 'none',
      ...(smaller && { resizeWidth: dw, resizeHeight: dh, resizeQuality: 'high' }),
    })
    const group = new OffscreenCanvas(cw, ch).getContext('2d', { alpha: false, willReadFrequently: true })
    group.drawImage(bitmap, dx - x, dy - y, dw, dh)
    bitmap.close()
    const pixels = group.getImageData(0, 0, cw, ch).data.buffer
    return { place: [x, y, cw, ch, [dx - x, dy - y, dw, dh, smaller]], file, pixels }
  }
  const found = await Promise.all(Array.from(document.images, el => share(el).catch(() => null)))
  Services.cpmm.sendAsyncMessage('RemoteTabs:Photos', { rev: revision(), turn, photos: found.filter(Boolean) })
}

const ANIM_META = new Set(['offset', 'computedOffset', 'easing', 'composite', 'simulateComputeValuesFailure'])
const ANIM_DIRECTIONS = ['normal', 'reverse', 'alternate', 'alternate-reverse']
const ANIM_FILLS = ['none', 'forwards', 'backwards', 'both', 'auto']
const ANIM_STEPS = { 'jump-start': 0, start: 0, 'jump-end': 1, end: 1, 'jump-none': 2, 'jump-both': 3 }
const NUM_RE = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i

function parseNum(s) {
  const t = s.trim()
  if (!NUM_RE.test(t)) return NaN
  const n = Number(t)
  return Number.isFinite(n) ? n : NaN
}

function parseLen(s, basis) {
  const t = s.trim()
  if (t === '0') return 0
  if (t.endsWith('px')) return parseNum(t.slice(0, -2))
  if (basis !== null && t.endsWith('%')) {
    const n = parseNum(t.slice(0, -1))
    return Number.isFinite(n) ? (n * basis) / 100 : NaN
  }
  return NaN
}

function parseAngle(s) {
  const t = s.trim().toLowerCase()
  if (t === '0') return 0
  if (t.endsWith('deg')) return parseNum(t.slice(0, -3))
  if (t.endsWith('rad')) {
    const n = parseNum(t.slice(0, -3))
    return Number.isFinite(n) ? (n * 180) / Math.PI : NaN
  }
  if (t.endsWith('grad')) {
    const n = parseNum(t.slice(0, -4))
    return Number.isFinite(n) ? n * 0.9 : NaN
  }
  if (t.endsWith('turn')) {
    const n = parseNum(t.slice(0, -4))
    return Number.isFinite(n) ? n * 360 : NaN
  }
  return NaN
}

function parseEasing(str) {
  if (typeof str !== 'string') return null
  const t = str.trim().toLowerCase()
  if (t === 'linear') return [0]
  if (t === 'ease') return [1, 0.25, 0.1, 0.25, 1]
  if (t === 'ease-in') return [1, 0.42, 0, 1, 1]
  if (t === 'ease-out') return [1, 0, 0, 0.58, 1]
  if (t === 'ease-in-out') return [1, 0.42, 0, 0.58, 1]
  let m = /^cubic-bezier\(\s*([^,]+),\s*([^,]+),\s*([^,]+),\s*([^,]+)\s*\)$/.exec(t)
  if (m) {
    const nums = m.slice(1).map(parseNum)
    if (
      nums.every(Number.isFinite) &&
      nums[0] >= 0 &&
      nums[0] <= 1 &&
      nums[2] >= 0 &&
      nums[2] <= 1 &&
      Math.abs(nums[1]) <= 10 &&
      Math.abs(nums[3]) <= 10
    )
      return [1, ...nums]
    return null
  }
  m = /^steps\(\s*(\d+)(?:\s*,\s*([a-z-]+))?\s*\)$/.exec(t)
  if (m) {
    const count = Number(m[1])
    const pos = m[2] ? ANIM_STEPS[m[2]] : 1
    if (Number.isInteger(count) && count >= 1 && count <= 1000 && pos !== undefined) return [2, count, pos]
  }
  return null
}

function parseTransform(str, w, h) {
  if (typeof str !== 'string') return null
  const t = str.trim()
  if (t === 'none') return []
  const ops = []
  const re = /\s*([a-z0-9]+)\(([^()]*)\)\s*/gi
  let last = 0,
    m
  while ((m = re.exec(t))) {
    if (m.index !== last || ops.length >= 16) return null
    last = re.lastIndex
    const fn = m[1].toLowerCase()
    const args = m[2].split(',').map(s => s.trim())
    let op = null
    if (fn === 'translate' && (args.length === 1 || args.length === 2)) {
      op = [1, parseLen(args[0], w), args.length === 2 ? parseLen(args[1], h) : 0]
    } else if (fn === 'translatex' && args.length === 1) {
      op = [1, parseLen(args[0], w), 0]
    } else if (fn === 'translatey' && args.length === 1) {
      op = [1, 0, parseLen(args[0], h)]
    } else if (fn === 'translatez' && args.length === 1) {
      op = [2, 0, 0, parseLen(args[0], null)]
    } else if (fn === 'translate3d' && args.length === 3) {
      op = [2, parseLen(args[0], w), parseLen(args[1], h), parseLen(args[2], null)]
    } else if (fn === 'scale' && (args.length === 1 || args.length === 2)) {
      const sx = parseNum(args[0])
      op = [3, sx, args.length === 2 ? parseNum(args[1]) : sx]
    } else if (fn === 'scalex' && args.length === 1) {
      op = [3, parseNum(args[0]), 1]
    } else if (fn === 'scaley' && args.length === 1) {
      op = [3, 1, parseNum(args[0])]
    } else if (fn === 'scalez' && args.length === 1) {
      op = [4, 1, 1, parseNum(args[0])]
    } else if (fn === 'scale3d' && args.length === 3) {
      op = [4, parseNum(args[0]), parseNum(args[1]), parseNum(args[2])]
    } else if ((fn === 'rotate' || fn === 'rotatez') && args.length === 1) {
      op = [5, parseAngle(args[0])]
    } else if (fn === 'rotatex' && args.length === 1) {
      op = [6, 1, 0, 0, parseAngle(args[0])]
    } else if (fn === 'rotatey' && args.length === 1) {
      op = [6, 0, 1, 0, parseAngle(args[0])]
    } else if (fn === 'rotate3d' && args.length === 4) {
      op = [6, parseNum(args[0]), parseNum(args[1]), parseNum(args[2]), parseAngle(args[3])]
    } else if (fn === 'skew' && (args.length === 1 || args.length === 2)) {
      op = [7, parseAngle(args[0]), args.length === 2 ? parseAngle(args[1]) : 0]
    } else if (fn === 'skewx' && args.length === 1) {
      op = [7, parseAngle(args[0]), 0]
    } else if (fn === 'skewy' && args.length === 1) {
      op = [7, 0, parseAngle(args[0])]
    } else if (fn === 'matrix' && args.length === 6) {
      op = [8, ...args.map(parseNum)]
    } else if (fn === 'matrix3d' && args.length === 16) {
      op = [9, ...args.map(parseNum)]
    }
    if (!op || op.some(n => !Number.isFinite(n) || Math.abs(n) > 1e6)) return null
    ops.push(op)
  }
  return last === t.length && ops.length ? ops : null
}

function animSignature(anim) {
  const t = anim.effect.getComputedTiming()
  return JSON.stringify([anim.playbackRate, t.duration, t.delay, t.endDelay, t.iterations, t.direction, t.fill, t.easing])
}

function watchOffloaded(entries) {
  store.offloaded.clear()
  store.offloadedEls.clear()
  for (const { anim, el, sig } of entries) {
    store.offloaded.set(anim, { el, sig })
    store.offloadedEls.add(el)
  }
  if (entries.length && !store.observer) {
    store.observer = new MutationObserver(() => store.mutated++)
    store.observer.observe(document.documentElement, {
      subtree: true,
      childList: true,
      attributes: true,
      characterData: true,
    })
  } else if (!entries.length && store.observer) {
    store.observer.disconnect()
    store.observer = null
  }
}

function recordAnimRects() {
  const running = document.getAnimations?.().filter(a => a.playState === 'running') || []
  if (!running.length) {
    store.animRects = null
    return running
  }
  const rects = new Map()
  for (const a of running) {
    const el = a.effect?.target
    if (el?.nodeType === 1 && el.isConnected) rects.set(el, el.getBoundingClientRect())
  }
  store.animRects = rects
  return running
}

function offloadedActive(running) {
  if (!store.offloaded?.size) return false
  let matched = 0
  for (const a of running) {
    const info = store.offloaded.get(a)
    if (info) {
      if (!info.el.isConnected || animSignature(a) !== info.sig) return false
      matched++
    } else {
      const el = a.effect?.target
      if (!el || el.nodeType !== 1 || !el.isConnected) return false
      const r = store.animRects?.get(el) || el.getBoundingClientRect()
      if (r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth)
        return false
    }
  }
  return matched === store.offloaded.size
}

function cssAnimations(layerFn) {
  const all = document.getAnimations?.() || []
  const byEl = new Map()
  for (const a of all) {
    if (a.playState !== 'running') continue
    const el = a.effect?.target
    if (!el || el.nodeType !== 1) continue
    let list = byEl.get(el)
    if (!list) byEl.set(el, (list = []))
    list.push(a)
  }
  if (!byEl.size) {
    watchOffloaded([])
    return []
  }
  const scale = devicePixelRatio
  let budget = (innerWidth * innerHeight) / 2
  const candidates = []
  for (const [el, list] of byEl) {
    if (candidates.length >= 8) break
    if (list.length !== 1) continue
    const anim = list[0]
    if (
      !el.isConnected ||
      el.getRootNode() !== document ||
      el === document.documentElement ||
      el === document.body ||
      anim.effect.pseudoElement ||
      el.closest('dialog,[role=dialog],[aria-modal=true]') ||
      protectedField(el) ||
      el.querySelector('input[type=password],input[autocomplete*="cc-" i]')
    )
      continue
    if (layerFn(el) !== -1) continue
    let badAncestor = false
    let cl = 0,
      ct = 0,
      cr = innerWidth,
      cb = innerHeight
    for (let anc = el.parentElement; anc && anc !== document.documentElement; anc = anc.parentElement) {
      if (byEl.has(anc)) {
        badAncestor = true
        break
      }
      const as = getComputedStyle(anc)
      if (
        as.transform !== 'none' ||
        as.opacity !== '1' ||
        as.filter !== 'none' ||
        as.clipPath !== 'none' ||
        as.maskImage !== 'none' ||
        as.mixBlendMode !== 'normal'
      ) {
        badAncestor = true
        break
      }
      if (anc !== document.body && (as.overflowX !== 'visible' || as.overflowY !== 'visible')) {
        const ar = anc.getBoundingClientRect()
        if (as.overflowX !== 'visible') {
          cl = Math.max(cl, ar.left)
          cr = Math.min(cr, ar.right)
        }
        if (as.overflowY !== 'visible') {
          ct = Math.max(ct, ar.top)
          cb = Math.min(cb, ar.bottom)
        }
      }
    }
    if (badAncestor || cl >= cr || ct >= cb) continue
    const style = getComputedStyle(el)
    if (
      style.visibility !== 'visible' ||
      style.display === 'none' ||
      style.translate !== 'none' ||
      style.scale !== 'none' ||
      style.rotate !== 'none' ||
      style.mixBlendMode !== 'normal' ||
      style.backdropFilter !== 'none' ||
      style.filter !== 'none' ||
      style.boxShadow !== 'none' ||
      style.outlineStyle !== 'none'
    )
      continue
    const timing = anim.effect.getTiming()
    const computed = anim.effect.getComputedTiming()
    const duration = computed.duration
    const rate = anim.playbackRate
    const current = anim.currentTime
    const dir = ANIM_DIRECTIONS.indexOf(timing.direction)
    const fill = ANIM_FILLS.indexOf(timing.fill)
    const easing = parseEasing(timing.easing)
    if (
      !Number.isFinite(duration) ||
      duration <= 0 ||
      duration > 3600000 ||
      !Number.isFinite(rate) ||
      !rate ||
      Math.abs(rate) > 100 ||
      !Number.isFinite(current) ||
      !(computed.iterations > 0) ||
      dir < 0 ||
      fill < 0 ||
      !easing
    )
      continue
    const finite = Number.isFinite(computed.activeDuration)
    const remaining = finite ? (computed.activeDuration - current) / Math.abs(rate) : null
    if (finite && remaining <= 120) continue
    const rawKfs = anim.effect.getKeyframes()
    if (rawKfs.length < 2 || rawKfs.length > 64) continue
    let ok = true,
      hasProp = false
    for (const kf of rawKfs) {
      if (kf.composite && kf.composite !== 'auto' && kf.composite !== 'replace') {
        ok = false
        break
      }
      for (const k of Object.keys(kf)) {
        if (ANIM_META.has(k)) continue
        if (k !== 'transform' && k !== 'opacity') {
          ok = false
          break
        }
        hasProp = true
      }
      if (!ok) break
    }
    if (!ok || !hasProp) continue
    const cur = el.getBoundingClientRect()
    const prev = store.animRects?.get(el) || cur
    // Skip if another element sits on top of this one.
    if (style.pointerEvents !== 'none' && cur.width > 2 && cur.height > 2) {
      const cx = Math.max(cl, Math.min(cr - 1, cur.left + cur.width / 2))
      const cy = Math.max(ct, Math.min(cb - 1, cur.top + cur.height / 2))
      if (cx >= cl && cx < cr && cy >= ct && cy < cb) {
        const hit = at(cx, cy)
        if (hit && hit !== el && !el.contains(hit)) continue
      }
    }
    const sel = nthPath(el)
    if (!sel) continue
    const covL = Math.max(0, Math.floor(Math.min(cur.left, prev.left)) - 4)
    const covT = Math.max(0, Math.floor(Math.min(cur.top, prev.top)) - 4)
    const covR = Math.min(innerWidth, Math.ceil(Math.max(cur.right, prev.right)) + 4)
    const covB = Math.min(innerHeight, Math.ceil(Math.max(cur.bottom, prev.bottom)) + 4)
    const covW = Math.max(0, covR - covL)
    const covH = Math.max(0, covB - covT)
    if (covW * covH > budget) continue
    candidates.push({
      el,
      anim,
      sel,
      clip: [round(cl), round(ct), round(cr - cl), round(cb - ct)],
      coverRect: [covL, covT, covW, covH],
      timing: [
        duration,
        timing.delay || 0,
        timing.endDelay || 0,
        Number.isFinite(computed.iterations) ? computed.iterations : null,
        timing.iterationStart || 0,
        dir,
        fill,
        rate,
        current,
      ],
      easing,
      rawKfs,
      remaining,
    })
    budget -= covW * covH
  }
  if (!candidates.length) {
    watchOffloaded([])
    return []
  }

  // 1. Capture clean opaque backdrops for all candidates in one synchronous sheet load.
  const hideUri =
    'data:text/css,' +
    encodeURIComponent(candidates.map(c => c.sel).join(',') + '{visibility:hidden!important}')
  utils.loadSheetUsingURIString(hideUri, utils.USER_SHEET)
  try {
    for (const c of candidates) {
      const [l, t, w, h] = c.coverRect
      if (w <= 0 || h <= 0) {
        c.coverB64 = null
        continue
      }
      const canvas = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
      canvas.width = w * scale
      canvas.height = h * scale
      const ctx = canvas.getContext('2d', { alpha: false, willReadFrequently: true })
      ctx.scale(scale, scale)
      ctx.drawWindow(window, l, t, w, h, 'white')
      c.coverB64 = canvas.toDataURL('image/png').split(',')[1]
    }
  } finally {
    utils.removeSheetUsingURIString(hideUri, utils.USER_SHEET)
  }

  // 2. Capture each candidate's untransformed, full-opacity transparent layer via exact black/white alpha recovery.
  const out = []
  const tracked = []
  for (const c of candidates) {
    const { el, anim, sel } = c
    const sheetFor = bg =>
      'data:text/css,' +
      encodeURIComponent(
        `html,body{background:${bg}!important}:root,:root *:not(${sel}):not(${sel} *){visibility:hidden!important}${sel}{visibility:visible!important;transform:none!important;opacity:1!important}`
      )
    let r, ox, oy, bImg, wImg, kfs, l, t, w, h
    const blackUri = sheetFor('rgb(0,0,0)')
    utils.loadSheetUsingURIString(blackUri, utils.USER_SHEET)
    try {
      r = el.getBoundingClientRect()
      if (
        r.width < 2 ||
        r.height < 2 ||
        r.width > innerWidth ||
        r.height > innerHeight ||
        r.right <= 0 ||
        r.left >= innerWidth ||
        r.bottom <= 0 ||
        r.top >= innerHeight
      )
        continue
      const s = getComputedStyle(el)
      if (
        s.overflowX === 'visible' &&
        s.overflowY === 'visible' &&
        (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1)
      )
        continue
      kfs = []
      let valid = true
      for (const kf of c.rawKfs) {
        const ke = parseEasing(kf.easing || 'linear')
        const op = kf.opacity !== undefined ? parseNum(String(kf.opacity)) : null
        const tr = kf.transform !== undefined ? parseTransform(kf.transform, r.width, r.height) : null
        if (
          !ke ||
          !Number.isFinite(kf.computedOffset) ||
          (op !== null && (!Number.isFinite(op) || op < 0 || op > 1)) ||
          (kf.transform !== undefined && tr === null)
        ) {
          valid = false
          break
        }
        kfs.push([kf.computedOffset, ke, op, tr])
      }
      if (!valid) continue
      const parts = s.transformOrigin.split(/\s+/)
      ox = parseLen(parts[0] || '0px', r.width)
      oy = parseLen(parts[1] || '0px', r.height)
      if (!Number.isFinite(ox) || !Number.isFinite(oy)) {
        ox = r.width / 2
        oy = r.height / 2
      }
      l = Math.floor(r.left)
      t = Math.floor(r.top)
      w = Math.ceil(r.right) - l
      h = Math.ceil(r.bottom) - t
      if (w * h > budget) continue
      const bc = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
      bc.width = w * scale
      bc.height = h * scale
      const bctx = bc.getContext('2d', { alpha: false, willReadFrequently: true })
      bctx.scale(scale, scale)
      bctx.drawWindow(window, l, t, w, h, 'rgb(0,0,0)')
      bImg = bctx.getImageData(0, 0, bc.width, bc.height)
    } finally {
      utils.removeSheetUsingURIString(blackUri, utils.USER_SHEET)
    }
    const whiteUri = sheetFor('rgb(255,255,255)')
    utils.loadSheetUsingURIString(whiteUri, utils.USER_SHEET)
    try {
      const wc = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
      wc.width = w * scale
      wc.height = h * scale
      const wctx = wc.getContext('2d', { alpha: false, willReadFrequently: true })
      wctx.scale(scale, scale)
      wctx.drawWindow(window, l, t, w, h, 'rgb(255,255,255)')
      wImg = wctx.getImageData(0, 0, wc.width, wc.height)
    } finally {
      utils.removeSheetUsingURIString(whiteUri, utils.USER_SHEET)
    }
    const outCanvas = document.createElementNS('http://www.w3.org/1999/xhtml', 'canvas')
    outCanvas.width = w * scale
    outCanvas.height = h * scale
    const octx = outCanvas.getContext('2d', { alpha: true })
    const oImg = octx.createImageData(outCanvas.width, outCanvas.height)
    const bd = Cu.waiveXrays(bImg.data),
      wd = Cu.waiveXrays(wImg.data),
      od = Cu.waiveXrays(oImg.data)
    for (let i = 0; i < od.length; i += 4) {
      const diff = ((wd[i] - bd[i]) + (wd[i + 1] - bd[i + 1]) + (wd[i + 2] - bd[i + 2])) / 3
      const a = Math.max(0, Math.min(255, Math.round(255 - diff)))
      if (a > 0) {
        od[i] = Math.min(255, Math.round((bd[i] * 255) / a))
        od[i + 1] = Math.min(255, Math.round((bd[i + 1] * 255) / a))
        od[i + 2] = Math.min(255, Math.round((bd[i + 2] * 255) / a))
        od[i + 3] = a
      }
    }
    octx.putImageData(oImg, 0, 0)
    const layerB64 = outCanvas.toDataURL('image/png').split(',')[1]
    budget -= w * h
    // Re-read currentTime right after capture so phase is fresh.
    c.timing[8] = Number.isFinite(anim.currentTime) ? anim.currentTime : c.timing[8]
    const [cl, ct, cw, ch] = c.coverRect
    out.push({
      id: identity(el),
      box: [l, t, w, h],
      origin: [round(ox + (r.left - l)), round(oy + (r.top - t))],
      clip: c.clip,
      layerB64,
      cover: c.coverB64 ? [cl * scale, ct * scale, cw * scale, ch * scale, c.coverB64] : null,
      timing: c.timing,
      easing: c.easing,
      keyframes: kfs,
      remaining: c.remaining,
    })
    tracked.push({ anim, el, sig: animSignature(anim) })
  }
  watchOffloaded(tracked)
  return out
}
