// SPDX-License-Identifier: MPL-2.0
import { $, place } from './surface.js'
import { exchange } from './transport.js'

// A resting pointer says this often that the button is still down. The page
// lets go by itself after three seconds without a word.
const BEAT = 1000
// Grab commands on their way at once across all drags. Nostreka's clients
// allow ten commands per view, and up to four of them wait for pictures.
const FLYING = 4
// The worker takes this many points besides the newest one.
const TRAIL = 32
let flying = 0,
  active = null

// One drag in the page. Moves leave with every display frame and never wait
// for the answer to the press or for a picture.
export class Grab {
  constructor(rev, start, end, show, lost) {
    // The page may be gone from the screen by the time this ends.
    Object.assign(this, { rev, show, lost, at: end, path: [] })
    active = this
    this.id = 1 + crypto.getRandomValues(new Uint32Array(1))[0]
    const { x, v, y } = start
    this.answer = this.send('start', { x, v, y, endX: end.x, endY: end.v })
    this.answer.catch(() => this.stop())
    this.beat = setInterval(() => {
      if (performance.now() - this.sent >= BEAT && flying < FLYING) this.flush()
    }, 200)
  }
  async send(step, more) {
    this.sent = performance.now()
    const q = { op: 'grab', step, hold: this.id, rev: this.rev, ...more }
    flying++
    try {
      return (await exchange(q, $('delay').checked, () => true)).r
    } finally {
      flying--
      if (flying < FLYING && active?.path.length && !active.over) active.flush()
    }
  }
  move(point) {
    if (point.x === this.at.x && point.v === this.at.v) return
    this.at = point
    this.frame ??= requestAnimationFrame(() => {
      this.frame = null
      this.path.push(this.at)
      if (flying < FLYING) this.flush()
    })
  }
  // A page that draws a line needs the points between two moves as well.
  take() {
    const path = this.path.splice(0).map(({ x, v }) => [x, v])
    if (String(path.at(-1)) === String([this.at.x, this.at.v])) path.pop()
    return { ...this.at, path: path.slice(-TRAIL) }
  }
  flush() {
    // Whoever refuses a move no longer holds the button for this window. If the
    // press failed already, that answer says what to do.
    const refused = () => this.answer.then(() => {
      if (this.over) return
      this.cancel()
      this.lost()
    }, () => {})
    this.send('move', this.take()).then(this.show, refused)
  }
  stop() {
    this.over = true
    if (active === this) active = null
    clearInterval(this.beat)
    cancelAnimationFrame(this.frame)
  }
  end(point) {
    this.at = point
    this.stop()
    return this.send('end', this.take())
  }
  cancel() {
    if (this.over) return
    this.stop()
    this.send('cancel').catch(() => {})
  }
}

// A touch screen decides before the finger moves whether it scrolls. Let it
// leave the drags alone that the page takes itself.
let shown = ''
export function touchAreas({ y = 0, drags = [] }) {
  const actions = ['', 'pan-y', 'pan-x', 'none']
  const areas = JSON.stringify([y, drags])
  if (areas !== shown) {
    shown = areas
    $('fingers').replaceChildren(...drags.map(([x, v, w, h, ways]) => {
      const area = document.createElement('i')
      place(area, x, y + v, w, h)
      area.style.touchAction = actions[ways]
      return area
    }))
  }
  // The small buttons for assistive tools lie above, also in the middle of a slider.
  for (const button of $('projection').querySelectorAll('button')) {
    const [x, v] = [parseFloat(button.style.left), parseFloat(button.style.top) - y]
    const area = drags.findLast(([l, t, w, h]) => x >= l && x < l + w && v >= t && v < t + h)
    button.style.touchAction = actions[area?.[4] ?? 0]
  }
}
