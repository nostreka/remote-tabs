// SPDX-License-Identifier: MPL-2.0
// The native scroller owns motion. A verified viewport, document strips and
// sticky surfaces all use the same CSS coordinate system, including half pixels.
import { decode, fastLink, setShape, simulatedRTT } from './transport.js'
import { Animator } from './anim.js'

export const $ = id => document.getElementById(id)
export const view = $('view')
// The size of the remote page in CSS pixels and its density.
export let W = 1280,
  H = 800,
  D = 2
const paper = $('paper'),
  live = $('live')
const ctx = live.getContext('2d', { alpha: false })
const css = n => n + 'px'
const clamp = (n, l, h) => Math.min(h, Math.max(l, n))
const align = n => Math.round(n * D) / D
export const place = (el, x, y, w, h) =>
  Object.assign(el.style, { left: css(x), top: css(y), width: css(w), height: css(h) })
const inside = (x, y, l, t, w, h) => x >= l && x < l + w && y >= t && y < t + h

function canvas(w, h) {
  const c = document.createElement('canvas')
  c.width = w * D
  c.height = h * D
  c.style.width = css(w)
  c.style.height = css(h)
  return c
}

function dispose(c) {
  c.remove()
  c.width = c.height = 0
}

// A photo update can contain many small images. Bound both the number
// of decoders and the amount of work required to replay the patches.
function canReplay(parts, screens) {
  return (
    parts.length <= 32 &&
    parts.reduce((n, p) => n + (p.blob ? p.w * p.h : 0), 0) <= screens * W * H * D * D
  )
}

export class Surface {
  constructor() {
    this.shape = undefined
    this.pinned = false
    this.scale = 1
    this.strips = new Map()
    this.pins = new Map()
    this.under = []
    this.archive = new Map()
    this.animator = new Animator($('anims'))
    this.clear()
    this.fit()
    new ResizeObserver(() => this.fit()).observe($('stage'))
  }
  clear() {
    for (const entry of this.strips.values()) dispose(entry.canvas)
    this.strips.clear()
    this.under.forEach(dispose)
    this.under = []
    this.archive.clear()
    for (const pin of this.pins.values()) dispose(pin.image)
    this.pins.clear()
    $('pins').replaceChildren()
    this.animator.clear()
    this.frame = 0
    this.rev = 0
    this.scene = null
    this.ranges = []
    this.range = null
    paper.classList.remove('holding')
    this.correction = null
    this.destination = null
    this.height = H
    this.direction = 1
    this.speed = 0
    this.delivery = 0
    this.when = 0
    this.last = 0
    live.hidden = true
    $('hint').hidden = true
    $('scrollbar').hidden = true
    this.resize(H, false)
    this.jump(0)
  }
  // The space this window has for a page, whatever the page's own size is.
  get room() {
    const stage = $('stage')
    const bars = stage.parentElement.offsetHeight - stage.offsetHeight
    const width = Math.floor(window.innerWidth),
      height = Math.floor(window.innerHeight - bars)
    // A view that is still opening or folded away asks for no change.
    if (width < 120 || height < 120) return { width: W, height: H, density: D }
    return { width, height, density: window.devicePixelRatio }
  }
  reshape({ size, shape, pinned }) {
    ;[W, H, D] = size
    this.shape = shape
    this.pinned = pinned === true
    setShape(shape)
    live.width = W * D
    live.height = H * D
    for (const [name, value] of [['--w', css(W)], ['--h', css(H)], ['--ratio', W / H]])
      document.documentElement.style.setProperty(name, value)
  }
  fit() {
    const y = this.y
    const scale = $('stage').getBoundingClientRect().width / W || 1
    // Rounding in the layout must not blur a page that fits exactly.
    this.scale = Math.abs(scale - 1) * W < 1 ? 1 : scale
    paper.style.zoom = this.scale
    this.jump(y)
  }
  get y() {
    return align(clamp(view.scrollTop / this.scale, 0, this.height - H))
  }
  resize(height, locked) {
    this.height = height
    paper.style.height = css(height)
    view.style.overflowY = locked ? 'hidden' : 'auto'
  }
  jump(y) {
    view.scrollTop = y * this.scale
    this.expected = this.last = this.y
    this.present(this.last)
  }
  // The live frame can bridge two strips, or sit far from a prefetched
  // destination. Never count an incomplete bottom strip as a whole screen.
  coverage() {
    if (!this.scene) return
    const spans = [[this.scene.y, this.scene.y + H]]
    for (const [top, strip] of this.strips) {
      spans.push([top, Math.min(this.height, top + strip.canvas.height / D)])
    }
    const ranges = []
    for (const [top, end] of spans.sort((a, b) => a[0] - b[0])) {
      const prev = ranges.at(-1)
      if (prev && top <= prev[1]) prev[1] = Math.max(prev[1], end)
      else ranges.push([top, end])
    }
    this.ranges = ranges.filter(([top, end]) => end - top >= H)
    this.present(this.y)
  }
  get holding() {
    if (!this.range) return false
    const y = this.y
    return y < this.range[0] - 0.5 || y + H > this.range[1] + 0.5
  }
  present(y) {
    if (!this.scene) return
    const distance = ([top, end]) => Math.max(top - y, y + H - end, 0)
    const nearest = this.ranges.reduce((a, b) => distance(a) <= distance(b) ? a : b)
    if (this.range !== nearest) {
      this.range = nearest
      paper.style.setProperty('--first', css(nearest[0]))
      paper.style.setProperty('--last', css(nearest[1] - H))
    }
    paper.classList.toggle('holding', distance(nearest) > 0.5)
    const shown = clamp(y, nearest[0], nearest[1] - H)
    live.style.clipPath = Math.abs(shown - this.scene.y) > 0.5 ? this.movingClip : 'none'
  }
  // A held button follows the pointer past the edge of the page.
  location(e, held = false) {
    const r = view.getBoundingClientRect()
    const [w, h] = held ? [W, H] : [0, 0]
    return {
      x: clamp(Math.floor((e.clientX - r.left) / this.scale), -w, W - 1 + w),
      v: clamp(Math.floor((e.clientY - r.top) / this.scale), -h, H - 1 + h),
    }
  }
  moved() {
    const y = this.y
    const t = performance.now(),
      dt = t - this.when
    this.direction = y < this.last ? -1 : 1
    this.speed = dt > 120 ? 0 : 0.65 * this.speed + (0.35 * Math.abs(y - this.last)) / Math.max(dt, 4)
    this.when = t
    this.last = y
    const auto = y === this.expected
    this.expected = null
    if (this.scene) {
      this.present(y)
      if (this.height > H && !this.scene.locked) {
        const bar = $('scrollbar')
        const h = Math.max(24, (H * H) / this.height)
        bar.hidden = false
        bar.style.height = css(h * this.scale)
        bar.style.transform = 'translateY(' + css(((H - h) * this.scale * y) / (this.height - H)) + ')'
        clearTimeout(this.fade)
        this.fade = setTimeout(() => {
          bar.hidden = true
        }, 550)
      }
    }
    return !auto
  }
  get references() {
    const first = Math.floor(this.y / H) * H
    const tops = this.y === first ? [first] : [first, first + H]
    return { frame: this.frame, strips: tops.map(top => this.strips.get(top)?.id).filter(Boolean) }
  }
  priority() {
    if (!this.scene || this.scene.locked) return []
    const y = this.destination ?? this.y
    const first = Math.floor(y / H) * H
    const fling = this.speed > 1.4 && performance.now() - this.when < 180
    const delay = this.delivery + ($('delay').checked ? simulatedRTT : 0)
    const slow = delay > 240
    let order
    if (this.destination != null) order = [0, 1, -1, 2]
    else if (this.direction > 0 || !first) {
      const halfway = y - first >= H / 2
      // Spend the fifth canvas ahead if a delivery could take a full screen
      // of motion. Otherwise keep one behind for an immediate reversal.
      const forward = fling ? !fastLink || this.speed * delay >= H : !fastLink && slow && halfway
      if (forward) order = [0, 1, 2, 3, 4]
      else {
        order = [0, 1, 2, -1]
        if (fling || slow || halfway) order.push(3)
      }
    } else order = fling || slow ? [0, 1, -1, -2, -3] : [0, 1, -1, -2]
    return order.map(n => first + n * H).filter(top => top >= 0 && top < this.height)
  }
  wanted(scrolling) {
    const near = this.priority()
    // A feed can grow after we captured its short last strip. That partial
    // canvas no longer covers the region even if all its anchors stayed put.
    const gaps = near.filter(top => {
      const strip = this.strips.get(top)
      return !strip || strip.canvas.height < D * Math.min(H, this.height - top)
    })
    if (scrolling || gaps.length) return gaps
    // Keep serving older pixels while the gesture is in progress. New
    // images in lazy-loaded cards must not outrank missing page regions.
    return near.filter(top => this.strips.get(top)?.stale)
  }
  // Keep the viewport and a small margin ready for a gesture on the first
  // frame after returning to this tab. The rest can come from the compressed cache.
  trim() {
    this.correction = null
    const y = this.y
    for (const [top, strip] of this.strips) {
      if (top + H > y - 192 && top < y + H + 192) continue
      if (this.archive.get(top)?.id !== strip.id) continue
      dispose(strip.canvas)
      this.strips.delete(top)
    }
    this.coverage()
  }
  // Keep the last few compressed strips even after releasing their Retina canvases.
  // A direction change can then reuse pixels without another round trip.
  async recall(top) {
    const saved = this.archive.get(top)
    if (!saved || this.strips.has(top)) return false
    const images = await Promise.all(saved.parts.filter(p => p.blob).map(p => decode(p.blob)))
    try {
      if (this.archive.get(top) !== saved || !this.priority().includes(top)) return true
      this.remember(top, saved.id, images, saved.boxes, saved.parts)
      if (saved.stale) this.invalidate(top)
      return true
    } finally {
      for (const image of images) image.close()
    }
  }
  invalidate(top, frame = Infinity) {
    for (const cache of [this.strips, this.archive]) {
      const strip = cache.get(top)
      if (strip && strip.id < frame) strip.stale = true
    }
  }
  stripReference(top) {
    const saved = this.archive.get(top)
    if (!saved || saved.id !== this.strips.get(top)?.id || !canReplay(saved.parts, 2)) return
    const copyFrame = this.correction?.bases.includes(saved.id) ? this.frame : undefined
    return { strip: saved.id, copyFrame }
  }
  remember(top, id, images, boxes, parts, base, copyFrame) {
    const previous = this.strips.get(top)
    if (previous?.id >= id || (base && previous?.id !== base)) return
    if (copyFrame && (copyFrame !== this.frame || !this.correction?.bases.includes(base))) return
    const saved = this.archive.get(top)
    const dy = copyFrame ? (this.scene.y - top) * D : 0
    let layers = base ? null : parts
    if (!parts && this.stripReference(top)?.copyFrame) {
      // The top strip was repainted from the live canvas. Replay its late
      // photos too, otherwise a return to the top restores the placeholders.
      layers = saved.parts.concat(this.correction.parts)
    } else if (base && saved?.id === base) {
      layers = saved.parts.slice()
      // The decoded strip can copy from the live canvas. Its compressed
      // history must replay the same correction after the canvas is gone.
      if (copyFrame) {
        for (const patch of this.correction.parts) {
          const y = patch.y + dy
          if (y + patch.h > 0 && y < H * D) layers.push({ ...patch, y })
        }
      }
      layers.push(...parts)
    }
    if (layers) {
      this.archive.delete(top)
      const size = layers.reduce((sum, p) => sum + (p.blob?.size || 0), 0)
      this.archive.set(top, { parts: layers, boxes, id, size })
      let bytes = 0,
        count = 0
      for (const [key, entry] of [...this.archive].reverse()) {
        bytes += entry.size
        if (bytes > 24 * 1024 * 1024 || ++count > 20) this.archive.delete(key)
      }
    } else if (this.archive.has(top)) {
      // A patched viewport supersedes this cached image. Keep it as a preview
      // until a newer complete strip arrives.
      this.archive.get(top).stale = true
    }
    let c = previous?.canvas
    const height = !parts
      ? images[0].height
      : Math.min(
          H * D,
          parts.reduce((max, p) => (p.blob ? Math.max(max, p.y + p.h) : max), 0)
        )
    if (!base && c?.height !== height) {
      if (c) dispose(c)
      c = canvas(W, height / D)
      c.style.top = css(top)
      $('strips').append(c)
    }
    const group = c.getContext('2d', { alpha: false })
    if (copyFrame) group.drawImage(live, 0, dy)
    if (!parts) group.drawImage(images[0], 0, 0)
    else {
      let i = 0
      for (const part of parts) {
        if (part.shift) group.drawImage(c, 0, part.shift)
        else group.drawImage(images[i++], part.x, part.y)
      }
    }
    this.strips.set(top, { id, canvas: c, boxes })
    if (this.strips.size > 5) {
      const y = this.y + (this.direction > 0 ? H * 0.65 : -H * 0.65)
      const near = this.priority()
      const far = [...this.strips.keys()]
        .filter(top => !near.includes(top))
        .sort((a, b) => Math.abs(b - y) - Math.abs(a - y))[0]
      dispose(this.strips.get(far).canvas)
      this.strips.delete(far)
    }
    this.coverage()
  }
  backdrop(r, images) {
    this.under.forEach(dispose)
    this.under = r.under.map(([x, y], i) => {
      const img = images[r.patches.length + i]
      const c = canvas(img.width / D, img.height / D)
      c.style.left = css(x / D)
      c.style.top = css(y / D)
      c.getContext('2d', { alpha: false }).drawImage(img, 0, 0)
      c.className = 'backdrop'
      live.before(c)
      return c
    })
  }
  draw(q, r, images, parts, delay = 0) {
    if (r.top !== undefined) {
      if (r.rev === this.rev) {
        this.remember(r.top, r.strip, images, r.boxes, parts, r.base, r.copyFrame)
        if (r.under && this.strips.get(0)?.id === r.strip) this.backdrop(r, images)
      }
      return true
    }
    if (!r.frame || (r.frame <= this.frame && !r.reset)) return true
    if (r.reset) {
      if (r.size && r.shape !== this.shape) this.reshape(r)
      this.clear()
      this.fit()
    }
    if (r.base === 'frame' && this.frame !== (r.on ?? q.frame)) return false
    const patchCount = r.patches.length
    const underCount = r.under?.length || 0
    const animImages = images.slice(patchCount + underCount)
    if (r.under) this.backdrop(r, images)
    images = images.slice(0, patchCount)
    if (Array.isArray(r.base)) {
      const tiles = r.base.map(id => [...this.strips].find(([, tile]) => tile.id === id))
      if (tiles.some(tile => !tile)) return false
      for (const [top, tile] of tiles) {
        const y = (top - r.y) * D
        if (y < H * D) ctx.drawImage(tile.canvas, 0, y)
      }
    }
    if (r.shift) ctx.drawImage(live, 0, r.shift)
    if (r.followed) {
      const [x, y, w, h, dx, dy] = r.followed
      ctx.drawImage(live, x, y, w, h, x + dx, y + dy, w, h)
    }
    for (let i = 0; i < images.length; i++) {
      const [x, y] = r.patches[i]
      ctx.drawImage(images[i], x, y)
    }
    // Only a viewport assembled from these exact strip IDs can lend
    // pixels back to them. Drop the history on a shift or a full repaint.
    if (Array.isArray(r.base)) this.correction = { bases: r.base, parts }
    else if (this.correction && r.base === 'frame' && !r.shift && !r.followed) this.correction.parts.push(...parts)
    else this.correction = null
    if (this.correction && !canReplay(this.correction.parts, 1)) this.correction = null
    this.frame = r.frame
    this.rev = r.rev
    this.scene = r
    this.resize(r.height, r.locked)
    live.dataset.frame = r.frame
    live.style.top = css(r.y)
    live.hidden = false
    for (const top of r.stale || []) this.invalidate(top, r.frame)
    if (r.strip) {
      this.remember(0, r.strip, r.base ? [live] : images, r.boxes, r.base ? null : parts)
      this.correction = { bases: [r.strip], parts: [] }
    }
    this.updatePins(r, images)
    this.animator.update(r.anims, animImages, r.y, D, delay)
    this.coverage()
    return true
  }
  updatePins(r, images) {
    const current = new Map()
    const clips = []
    for (const [x, y, w, h, top, id, end] of r.panels) {
      if (w < 2 || h < 2 || w > W + 1 || h > H || x >= W || y >= H || y + h <= 0) continue
      const sx = Math.max(0, x),
        sy = Math.max(0, y)
      const width = Math.min(W, x + w) - sx,
        height = Math.min(H, y + h) - sy
      if (width <= 0 || height <= 0) continue
      let pin = this.pins.get(id)
      const fixed = top === null
      const start = fixed ? sy : y > top + 0.5 ? y + r.y : (pin?.start ?? Math.max(0, y))
      const inset = fixed ? sy : top
      if (!pin || pin.image.width !== width * D || pin.image.height !== height * D) {
        if (pin) {
          dispose(pin.image)
          pin.wrap.remove()
        }
        const wrap = document.createElement('div')
        wrap.className = 'pin'
        const image = canvas(width, height)
        wrap.append(image)
        $('pins').append(wrap)
        pin = { wrap, image, fresh: true }
      }
      Object.assign(pin, { id, start, inset, fixed, end, x, y, w, h })
      current.set(id, pin)
      const span = Math.max(height, end - start)
      place(pin.wrap, sx, start, width, span)
      pin.wrap.style.zIndex = fixed ? '2' : '1'
      pin.image.style.top = css(inset)
      if (
        pin.fresh ||
        r.base !== 'frame' ||
        images.some((img, i) => {
          const [l, t] = r.patches[i]
          return (
            l < (sx + width) * D &&
            t < (sy + height) * D &&
            l + img.width > sx * D &&
            t + img.height > sy * D
          )
        })
      ) {
        pin.image.getContext('2d', { alpha: false }).drawImage(live, -sx * D, -sy * D)
        pin.fresh = false
      }
      clips.push('M' + sx + ' ' + sy + 'h' + width + 'v' + height + 'h-' + width + 'Z')
    }
    for (const [id, pin] of this.pins)
      if (!current.has(id)) {
        dispose(pin.image)
        pin.wrap.remove()
      }
    this.pins = current
    this.movingClip = clips.length ? 'path(evenodd,"M0 0H' + W + 'V' + H + 'H0Z ' + clips.join(' ') + '")' : 'none'
  }
  pinAt(panel, y) {
    const p = this.pins.get(panel[5])
    if (!p) return panel[1] + this.scene.y - y
    if (p.fixed) return p.y
    return Math.min(Math.max(p.start - y, p.inset), p.end - y - p.h)
  }
  target(x, v, scroll = false) {
    if (!this.scene) return null
    const y = this.y,
      { panels, boxes, scrolls } = this.scene
    let best = null,
      priority = -1
    const consider = (entries, origin, local) => {
      for (const entry of entries) {
        const [id, l, t, w, h, flag] = entry
        if (x < l || x >= l + w) continue
        const panel = local ? panels[entry.at(-1)] : null
        if (!local && entry.at(-1) >= 0) continue
        const b = panel ? t + this.pinAt(panel, y) - panel[1] : t + origin - y
        if (v < b || v >= b + h) continue
        const z = panel ? (panel[4] === null ? 4 : 3) : local ? 2 : 1
        if (z < priority || (best && priority === z && best.w * best.h <= w * h)) continue
        priority = z
        best = {
          id,
          x: l,
          y: b,
          w,
          h,
          field: !!flag,
          multi: flag === 2,
          rich: !!this.scene.editors?.includes(id),
          login: flag === 3 ? 'password' : flag === 4 ? 'otp' : null,
          pinned: !!panel,
          top: flag,
          max: entry[6],
        }
      }
    }
    consider(scroll ? scrolls : boxes, this.scene.y, true)
    if (!best?.pinned && panels.some(p => inside(x, v, p[0], this.pinAt(p, y), p[2], p[3]))) return null
    if (!scroll && !best) {
      const origin = Math.floor((y + v) / H) * H
      const tile = this.strips.get(origin)
      if (tile && (y + v < this.scene.y || y + v >= this.scene.y + H))
        consider(tile.boxes, origin, false)
    }
    return best
  }
}
