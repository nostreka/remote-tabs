// SPDX-License-Identifier: MPL-2.0
// The field an agent needs help with. The application names it by its opaque
// ID, Firefox finds it and scrolls there, and this view outlines it until the
// person gets to work.
import { t } from './lang.js'
import { $, H, place, view } from './surface.js'
import { revealed, updates } from './transport.js'

// Scripts often add a form a moment after the page loads. A page can load again
// and again, or never, so every request also has a limit of its own.
const PATIENCE = 3000,
  LOADING = 10000,
  LIMIT = 15000,
  AGAIN = 500

export class KeptField {
  // The state is 'ready', 'empty' for a tab without a page, 'held' while the
  // person holds the button down, or 'busy'.
  constructor(surface, state, send, report) {
    Object.assign(this, { surface, state, send, report, wanted: null, asked: null, box: null })
    const el = (this.el = document.createElement('div'))
    el.id = 'kept'
    el.hidden = true
    $('hint').before(el)
    updates.addEventListener('reveal', ({ detail }) => {
      // A newer request ends the one before it, which needs no answer then.
      this.clear()
      clearInterval(this.clock)
      this.wanted = { ...detail, left: LIMIT }
      let last = performance.now()
      this.clock = setInterval(() => {
        const passed = performance.now() - last
        last += passed
        this.tick(passed)
      }, AGAIN)
      this.seek()
    })
    // A finger that starts a scroll here ends with pointercancel, not with a
    // tap. The click of a tap comes late and can claim to be a mouse's.
    view.addEventListener('pointerdown', e => (this.pressed = this.under(e)), true)
    view.addEventListener('pointercancel', () => (this.pressed = false), true)
    view.addEventListener('pointerup', e => this.pressed && this.under(e) && this.clear(), true)
    view.addEventListener('input', () => this.clear(), true)
    view.addEventListener('keydown', e => {
      if (e.key?.length === 1 && !e.ctrlKey && !e.metaKey) this.clear()
    }, true)
    view.addEventListener('scroll', () => this.position(), { passive: true })
  }

  // One search at a time. It always ends, and the application hears how.
  end(found) {
    clearTimeout(this.timer)
    clearInterval(this.clock)
    revealed(this.wanted, found)
    this.wanted = null
  }
  // The page must not jump away under a drag, so the search waits for its end.
  // That time doesn't count.
  tick(passed) {
    const { wanted } = this
    if (this.state() === 'held') {
      if (wanted.since != null) wanted.since += passed
    } else if ((wanted.left -= passed) <= 0) this.end(false)
  }
  // Whoever drags the field has found it.
  dragged() {
    if (this.pressed) this.clear()
  }
  // The page or the connection is gone, and with it every queued command.
  stop() {
    this.clear()
    this.asked = null
  }
  restart() {
    this.stop()
    if (this.wanted) this.wanted.since = null
    this.seek()
  }
  seek() {
    clearTimeout(this.timer)
    if (!this.wanted || this.asked) return
    const state = this.state()
    if (state === 'ready' || state === 'empty') this.wanted.since ??= performance.now()
    if (state === 'ready') {
      this.asked = { wanted: this.wanted }
      this.send({ op: 'reveal', kept: this.wanted.kept, search: this.asked })
    } else this.later()
  }
  later() {
    const { since } = this.wanted
    const patience = this.surface.scene?.loading ? LOADING : PATIENCE
    if (this.state() !== 'held' && since != null && performance.now() - since > patience) this.end(false)
    else this.timer = setTimeout(() => this.seek(), AGAIN)
  }
  answer(search, r) {
    if (search !== this.asked) return
    this.asked = null
    // The application has asked again, or given up, in the meantime.
    if (search.wanted !== this.wanted) return this.seek()
    if (!r?.found) return this.later()
    this.end(true)
    this.clear()
    this.id = r.target
    this.box = r.box
    this.y = r.y
    // A protected field has no target in a shared view. It belongs to a fixed
    // or sticky part of the page if it lies on one.
    const [x, v, w, h] = r.box
    const on = ([l, top, width, height]) =>
      x >= l - 1 && v >= top - 1 && x + w <= l + width + 1 && v + h <= top + height + 1
    this.panel = r.panels?.findLast(on) ?? null
    this.follow('reveal')
    this.report(t('The field to fill in is outlined.', 'Pole do wypełnienia ma obwódkę.'))
  }

  clear() {
    this.box = this.anchor = this.panel = null
    this.el.hidden = true
  }
  // The page can move while the person reads. Follow the target in every new
  // picture, or else the part of the page the field belongs to.
  follow(op) {
    if (!this.box) return
    const { boxes, panels, y, reset } = this.surface.scene
    const target = boxes.find(entry => entry[0] === this.id)
    if (target) {
      const now = target.slice(1, 5)
      this.panel = panels[target.at(-1)] ?? null
      if (this.anchor) this.box = this.box.map((n, i) => n + now[i] - this.anchor[i])
      else if (!this.panel) this.box[1] += this.y - y
      this.anchor = now
    } else if (!this.anchor && ((reset && op !== 'reveal') || op === 'wheel')) return this.clear()
    else {
      const panel = this.panel && panels.find(entry => entry[5] === this.panel[5])
      if (this.panel && !panel) return this.clear()
      const moved = panel ? panel[1] - this.panel[1] : this.y - y
      this.box = this.box.map((n, i) => (i === 1 ? n + moved : n))
      if (this.anchor) this.anchor = this.anchor.map((n, i) => (i === 1 ? n + moved : n))
      this.panel = panel
    }
    this.y = y
    this.el.hidden = !target && !!this.anchor
    this.position()
  }
  // Where the field is in the view now, also while Firefox catches up.
  get top() {
    const { surface, panel, y } = this
    return this.box[1] + (panel ? surface.pinAt(panel, surface.y) - panel[1] : y - surface.y)
  }
  position() {
    if (!this.box) return
    const [x, , w, h] = this.box
    if (this.top >= H || this.top + h <= 0) return this.clear()
    place(this.el, x, this.top + this.surface.y, w, h)
  }
  under(e) {
    if (!this.box) return false
    const { x, v } = this.surface.location(e)
    const [l, , w, h] = this.box
    return x >= l && x < l + w && v >= this.top && v < this.top + h
  }
}
