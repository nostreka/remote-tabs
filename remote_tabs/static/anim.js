// SPDX-License-Identifier: MPL-2.0
// Play validated transform and opacity keyframes locally at full refresh rate.
// No site script or stylesheet enters here; only bounded numbers do.

const DIRECTIONS = ['normal', 'reverse', 'alternate', 'alternate-reverse']
const FILLS = ['none', 'forwards', 'backwards', 'both', 'auto']
const STEPS = ['jump-start', 'jump-end', 'jump-none', 'jump-both']

const num = (v, min = -1e6, max = 1e6) => typeof v === 'number' && Number.isFinite(v) && v >= min && v <= max

function buildEasing(e) {
  if (!Array.isArray(e) || !e.length) return null
  if (e[0] === 0 && e.length === 1) return 'linear'
  if (
    e[0] === 1 &&
    e.length === 5 &&
    num(e[1], 0, 1) &&
    num(e[2], -10, 10) &&
    num(e[3], 0, 1) &&
    num(e[4], -10, 10)
  )
    return `cubic-bezier(${e[1]},${e[2]},${e[3]},${e[4]})`
  if (
    e[0] === 2 &&
    e.length === 3 &&
    Number.isInteger(e[1]) &&
    e[1] >= 1 &&
    e[1] <= 1000 &&
    Number.isInteger(e[2]) &&
    e[2] >= 0 &&
    e[2] <= 3
  )
    return `steps(${e[1]},${STEPS[e[2]]})`
  return null
}

function buildTransform(ops) {
  if (!Array.isArray(ops) || ops.length > 16) return null
  if (!ops.length) return 'none'
  const out = []
  for (const op of ops) {
    if (!Array.isArray(op) || !Number.isInteger(op[0])) return null
    const c = op[0]
    if (c === 1 && op.length === 3 && num(op[1]) && num(op[2]))
      out.push(`translate(${op[1]}px,${op[2]}px)`)
    else if (c === 2 && op.length === 4 && num(op[1]) && num(op[2]) && num(op[3]))
      out.push(`translate3d(${op[1]}px,${op[2]}px,${op[3]}px)`)
    else if (c === 3 && op.length === 3 && num(op[1], -1000, 1000) && num(op[2], -1000, 1000))
      out.push(`scale(${op[1]},${op[2]})`)
    else if (
      c === 4 &&
      op.length === 4 &&
      num(op[1], -1000, 1000) &&
      num(op[2], -1000, 1000) &&
      num(op[3], -1000, 1000)
    )
      out.push(`scale3d(${op[1]},${op[2]},${op[3]})`)
    else if (c === 5 && op.length === 2 && num(op[1])) out.push(`rotate(${op[1]}deg)`)
    else if (c === 6 && op.length === 5 && num(op[1]) && num(op[2]) && num(op[3]) && num(op[4]))
      out.push(`rotate3d(${op[1]},${op[2]},${op[3]},${op[4]}deg)`)
    else if (c === 7 && op.length === 3 && num(op[1], -360, 360) && num(op[2], -360, 360))
      out.push(`skew(${op[1]}deg,${op[2]}deg)`)
    else if (c === 8 && op.length === 7 && op.slice(1).every(v => num(v)))
      out.push(`matrix(${op.slice(1).join(',')})`)
    else if (c === 9 && op.length === 17 && op.slice(1).every(v => num(v)))
      out.push(`matrix3d(${op.slice(1).join(',')})`)
    else return null
  }
  return out.join(' ')
}

export function validateAnim(item) {
  if (!item || typeof item !== 'object') return null
  const { id, box, origin, clip, timing, easing, keyframes } = item
  if (!Number.isInteger(id) || id <= 0) return null
  if (!Array.isArray(box) || box.length !== 4 || !box.every(v => num(v, -1e5, 1e5)) || box[2] <= 0 || box[3] <= 0)
    return null
  if (!Array.isArray(origin) || origin.length !== 2 || !origin.every(v => num(v, -1e5, 1e5))) return null
  if (!Array.isArray(clip) || clip.length !== 4 || !clip.every(v => num(v, -1e5, 1e5)) || clip[2] <= 0 || clip[3] <= 0)
    return null
  if (!Array.isArray(timing) || timing.length !== 9) return null
  const [duration, delay, endDelay, iterations, iterationStart, dirCode, fillCode, playbackRate, currentTime] = timing
  if (
    !num(duration, 0.001, 3600000) ||
    !num(delay, -3600000, 3600000) ||
    !num(endDelay, -3600000, 3600000) ||
    !(iterations === null || num(iterations, 0.0001, 1e6)) ||
    !num(iterationStart, 0, 1e6) ||
    !Number.isInteger(dirCode) ||
    dirCode < 0 ||
    dirCode >= DIRECTIONS.length ||
    !Number.isInteger(fillCode) ||
    fillCode < 0 ||
    fillCode >= FILLS.length ||
    !num(playbackRate, -100, 100) ||
    playbackRate === 0 ||
    !num(currentTime, -1e9, 1e9)
  )
    return null
  const animEasing = buildEasing(easing)
  if (!animEasing) return null
  if (!Array.isArray(keyframes) || keyframes.length < 2 || keyframes.length > 64) return null
  const kfs = []
  let prevOffset = -1
  for (const kf of keyframes) {
    if (!Array.isArray(kf) || kf.length !== 4) return null
    const [offset, ke, op, tr] = kf
    if (!num(offset, 0, 1) || offset < prevOffset) return null
    prevOffset = offset
    const kfEasing = buildEasing(ke)
    if (!kfEasing) return null
    const entry = { offset, easing: kfEasing }
    if (op !== null) {
      if (!num(op, 0, 1)) return null
      entry.opacity = op
    }
    if (tr !== null) {
      const s = buildTransform(tr)
      if (!s) return null
      entry.transform = s
    }
    kfs.push(entry)
  }
  const options = {
    duration,
    delay,
    endDelay,
    iterations: iterations === null ? Infinity : iterations,
    iterationStart,
    direction: DIRECTIONS[dirCode],
    fill: FILLS[fillCode],
    easing: animEasing,
  }
  const signature = JSON.stringify([box, origin, clip, timing.slice(0, 8), easing, keyframes])
  return { id, box, origin, clip, keyframes: kfs, options, playbackRate, currentTime, signature }
}

function disposeCanvas(c) {
  c.remove()
  c.width = c.height = 0
}

export class Animator {
  constructor(root) {
    this.root = root
    this.active = new Map()
  }

  clear() {
    for (const entry of this.active.values()) {
      entry.player.cancel()
      disposeCanvas(entry.layer)
      if (entry.cover) disposeCanvas(entry.cover)
      entry.clip.remove()
    }
    this.active.clear()
    this.root.replaceChildren()
    this.root.hidden = true
  }

  update(list, images, y, density, delayMs = 0) {
    if (!list?.length) {
      if (this.active.size) this.clear()
      return
    }
    this.root.style.top = y + 'px'
    this.root.hidden = false
    const next = new Map()
    let imgIdx = 0
    for (const item of list) {
      const layerImg = images[imgIdx++]
      const coverImg = item.cover ? images[imgIdx++] : null
      const spec = validateAnim(item)
      if (!spec || !layerImg) continue
      const existing = this.active.get(spec.id)
      let entry
      if (existing && existing.signature === spec.signature) {
        this.active.delete(spec.id)
        entry = existing
        if (entry.cover) {
          disposeCanvas(entry.cover)
          entry.cover = null
        }
        const expected = spec.currentTime + delayMs * spec.playbackRate
        if (Math.abs((entry.player.currentTime ?? 0) - expected) > 120) {
          entry.player.currentTime = expected
        }
      } else {
        const clip = document.createElement('div')
        clip.className = 'anim-clip'
        const [cl, ct, cw, ch] = spec.clip
        Object.assign(clip.style, {
          left: cl + 'px',
          top: ct + 'px',
          width: cw + 'px',
          height: ch + 'px',
        })
        const [x, t, w, h] = spec.box
        const layer = document.createElement('canvas')
        layer.className = 'anim-layer'
        layer.width = layerImg.width
        layer.height = layerImg.height
        Object.assign(layer.style, {
          left: x - cl + 'px',
          top: t - ct + 'px',
          width: w + 'px',
          height: h + 'px',
          transformOrigin: `${spec.origin[0]}px ${spec.origin[1]}px`,
        })
        layer.getContext('2d').drawImage(layerImg, 0, 0)
        clip.append(layer)
        this.root.append(clip)
        const player = layer.animate(spec.keyframes, spec.options)
        player.playbackRate = spec.playbackRate
        player.currentTime = spec.currentTime + delayMs * spec.playbackRate
        entry = { clip, layer, cover: null, player, signature: spec.signature }
      }
      if (coverImg && Array.isArray(item.cover) && item.cover.length === 5) {
        const [cx, cy, cw, ch] = item.cover
        if (num(cx, 0, 1e5) && num(cy, 0, 1e5) && num(cw, 1, 1e5) && num(ch, 1, 1e5)) {
          const cover = document.createElement('canvas')
          cover.className = 'anim-cover'
          cover.width = coverImg.width
          cover.height = coverImg.height
          Object.assign(cover.style, {
            left: cx / density + 'px',
            top: cy / density + 'px',
            width: cw / density + 'px',
            height: ch / density + 'px',
          })
          cover.getContext('2d', { alpha: false }).drawImage(coverImg, 0, 0)
          entry.clip.before(cover)
          entry.cover = cover
        }
      }
      next.set(spec.id, entry)
    }
    for (const entry of this.active.values()) {
      entry.player.cancel()
      disposeCanvas(entry.layer)
      if (entry.cover) disposeCanvas(entry.cover)
      entry.clip.remove()
    }
    this.active = next
    this.root.hidden = !this.active.size
  }
}
