// SPDX-License-Identifier: MPL-2.0
// Play an animation of the page over its picture. Only a decoded picture and
// numbers get here, never a script or a style of the site.
const DIRECTIONS = ['normal', 'reverse', 'alternate', 'alternate-reverse']
const JUMPS = ['jump-start', 'jump-end', 'jump-none', 'jump-both']
// Firefox writes these the same way, so both sides move alike between keyframes.
const STEPS = {
  1: [2, (x, y) => `translate(${x}px,${y}px)`],
  2: [2, (x, y) => `scale(${x},${y})`],
  3: [1, a => `rotate(${a}deg)`],
  4: [3, (x, y, a) => `rotate${x ? 'X' : 'Y'}(${a}deg)`],
  5: [2, (x, y) => `skew(${x}deg,${y}deg)`],
  6: [6, (...m) => `matrix(${m.join()})`],
}
// How far the clock of a playing animation may drift before it jumps.
const DRIFT = 120

const numbers = (list, length, limit = 1e7) =>
  Array.isArray(list) && list.length === length && list.every(n => Number.isFinite(n) && Math.abs(n) <= limit)
function fail() {
  throw Error('animation')
}

function easing(e) {
  if (numbers(e, 1) && e[0] === 0) return 'linear'
  if (numbers(e, 5) && e[0] === 1 && [e[1], e[3]].every(x => x >= 0 && x <= 1)) return `cubic-bezier(${e.slice(1).join()})`
  if (numbers(e, 3) && e[0] === 2 && Number.isInteger(e[1]) && e[1] > (e[2] === 2 ? 1 : 0) && JUMPS[e[2]])
    return `steps(${e[1]},${JUMPS[e[2]]})`
  fail()
}

function transform(ops) {
  if (!Array.isArray(ops) || ops.length > 8) fail()
  const steps = ops.map(op => {
    const [count, write] = (Array.isArray(op) && Object.hasOwn(STEPS, op[0]) && STEPS[op[0]]) || fail()
    return numbers(op, count + 1) ? write(...op.slice(1)) : fail()
  })
  return steps.join(' ') || 'none'
}

/** What the browser needs for one animation. Throws unless everything is a plain number in its range. */
export function read({ id, box, origin, clip, timing, keyframes }) {
  if (!Number.isSafeInteger(id) || !numbers(box, 4) || !numbers(origin, 2) || !numbers(clip, 4)) fail()
  if (!Array.isArray(timing) || timing.length !== 8 || !Array.isArray(keyframes)) fail()
  const [duration, delay, endDelay, iterations, iterationStart, direction, rate, time] = timing
  // The clock runs for as long as the page is open.
  if (!numbers([duration, delay, endDelay, iterations ?? 0, iterationStart, direction, rate, time], 8, 1e12)) fail()
  if (duration <= 0 || (iterations ?? 0) < 0 || iterationStart < 0 || !DIRECTIONS[direction]) fail()
  if (keyframes.length < 2 || keyframes.length > 32 || !keyframes.every(f => Array.isArray(f) && f.length === 4)) fail()
  const frames = keyframes.map(([offset, curve, opacity, ops], i) => {
    if (!numbers([offset], 1) || offset < (keyframes[i - 1]?.[0] ?? 0) || offset > 1) fail()
    if (opacity !== null && !(numbers([opacity], 1) && opacity >= 0 && opacity <= 1)) fail()
    return {
      offset,
      easing: easing(curve),
      ...(opacity !== null && { opacity }),
      ...(ops !== null && { transform: transform(ops) }),
    }
  })
  return {
    frames,
    rate,
    time,
    // Stay in the last position until the picture of the stopped element arrives.
    options: {
      duration,
      delay,
      endDelay,
      iterations: iterations ?? Infinity,
      iterationStart,
      direction: DIRECTIONS[direction],
      fill: 'both',
    },
  }
}

export class Player {
  constructor(root) {
    this.root = root
    this.shown = new Map()
  }
  clear() {
    this.show([], [], 0)
  }
  show(items, images, y) {
    const before = this.shown
    this.shown = new Map()
    this.root.style.top = y + 'px'
    let next = 0
    for (const item of items) {
      const image = item.size ? images[next++] : null
      const key = JSON.stringify([item.box, item.origin, item.clip, item.keyframes, item.timing.slice(0, -1)])
      const old = before.get(item.id)
      const { frames, options, rate, time } = read(item)
      let { frame, canvas, motion } = old || {}
      if (!old) {
        frame = document.createElement('div')
        canvas = document.createElement('canvas')
        frame.append(canvas)
      }
      if (image) {
        canvas.width = image.width
        canvas.height = image.height
        canvas.getContext('2d').drawImage(image, 0, 0)
      }
      if (old?.key !== key) {
        motion?.cancel()
        const [x, t, w, h] = item.box,
          [cx, cy, cw, ch] = item.clip
        const size = (el, l, t, w, h) =>
          Object.assign(el.style, { left: l + 'px', top: t + 'px', width: w + 'px', height: h + 'px' })
        size(frame, cx, cy, cw, ch)
        size(canvas, x - cx, t - cy, w, h)
        canvas.style.transformOrigin = item.origin.map(n => n + 'px').join(' ')
        motion = canvas.animate(frames, options)
        motion.playbackRate = rate
        motion.currentTime = time
      } else if (Math.abs(motion.currentTime - time) > DRIFT * Math.abs(rate)) motion.currentTime = time
      // The order is the one on the page.
      this.root.append(frame)
      before.delete(item.id)
      this.shown.set(item.id, { key, frame, canvas, motion })
    }
    for (const { frame, canvas, motion } of before.values()) {
      motion.cancel()
      frame.remove()
      canvas.width = canvas.height = 0
    }
  }
}
