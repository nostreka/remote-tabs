// SPDX-License-Identifier: MPL-2.0
// The field an agent needs help with. The application names it by its opaque
// ID, Firefox finds it and scrolls there, and this view outlines it until the
// person gets to work.
import { t } from './lang.js'
import { $, H, place, view } from './surface.js'
import { revealed, updates } from './transport.js'

// Scripts often add a form a moment after the page loads.
const PATIENCE = 3000,
  LOADING = 10000,
  AGAIN = 500

export class KeptField {
  constructor(surface, ready, send, report) {
    Object.assign(this, { surface, ready, send, report, wanted: null, asked: false, box: null })
    const el = (this.el = document.createElement('div'))
    el.id = 'kept'
    el.hidden = true
    $('hint').before(el)
    updates.addEventListener('reveal', ({ detail }) => {
      this.clear()
      this.wanted = { id: detail }
      this.seek()
    })
    // A finger that starts a scroll here ends with pointercancel, not with a
    // tap. The click of a tap comes late and can claim to be a mouse's.
    let pressed = false
    view.addEventListener('pointerdown', e => (pressed = this.under(e)), true)
    view.addEventListener('pointercancel', () => (pressed = false), true)
    view.addEventListener('pointerup', e => pressed && this.under(e) && this.clear(), true)
    view.addEventListener('input', () => this.clear(), true)
    view.addEventListener('keydown', e => {
      if (e.key?.length === 1 && !e.ctrlKey && !e.metaKey) this.clear()
    }, true)
    view.addEventListener('scroll', () => this.leave(), { passive: true })
  }
  under(e) {
    if (!this.box) return false
    const { x, v } = this.surface.location(e)
    const [l, top, w, h] = this.box
    const y = v + this.surface.y
    return x >= l && x < l + w && y >= top && y < top + h
  }
  clear() {
    this.box = this.anchor = null
    this.el.hidden = true
  }
  leave() {
    const y = this.surface.y
    if (this.box && (this.box[1] >= y + H || this.box[1] + this.box[3] <= y)) this.clear()
  }
  // A new document has nothing to outline yet, and an earlier search is over.
  restart() {
    this.clear()
    this.asked = false
    if (this.wanted) this.wanted.since = null
    this.seek()
  }
  seek() {
    clearTimeout(this.timer)
    if (!this.wanted || this.asked) return
    if (!this.ready()) return this.later()
    this.asked = true
    this.wanted.since ??= performance.now()
    this.send({ op: 'reveal', kept: this.wanted.id })
  }
  later() {
    this.timer = setTimeout(() => this.seek(), AGAIN)
  }
  answer(id, r) {
    if (id !== this.wanted?.id) return this.restart()
    this.asked = false
    const waited = performance.now() - this.wanted.since
    if (!r?.found && waited < (this.surface.scene?.loading ? LOADING : PATIENCE)) return this.later()
    this.wanted = null
    revealed(id, !!r?.found)
    if (!r?.found) return
    this.clear()
    const [x, v, w, h] = r.box
    this.id = r.target
    this.box = [x, v + r.y, w, h]
    this.follow('reveal')
    this.report(t('The field to fill in is outlined.', 'Pole do wypełnienia ma obwódkę.'))
  }
  // The page can move while the person reads. A protected field has no target
  // in a shared view, so its outline stays where Firefox found it.
  follow(op) {
    if (!this.box) return
    const { boxes, y, reset } = this.surface.scene
    const target = boxes.find(entry => entry[0] === this.id)
    if (target) {
      const [, x, v, w, h] = target
      const now = [x, v + y, w, h]
      if (this.anchor) this.box = this.box.map((n, i) => n + now[i] - this.anchor[i])
      this.anchor = now
    } else if (!this.anchor && ((reset && op !== 'reveal') || op === 'wheel')) return this.clear()
    this.el.hidden = !target && !!this.anchor
    place(this.el, ...this.box)
  }
}
