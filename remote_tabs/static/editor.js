// SPDX-License-Identifier: MPL-2.0
import { $, place, view } from './surface.js'

// The OS handles IME, shortcuts and selection in a real local form control.
// Only send text once Gecko has acknowledged the intended, editable field.
export class Editor {
  constructor(surface, send, report) {
    Object.assign(this, { surface, send, report })
  }
  close() {
    this.el?.remove()
    this.el = null
  }
  start(target) {
    this.close()
    this.open(
      { id: target.id, multi: target.multi, box: [target.x, target.y, target.w, target.h] },
      true
    )
  }
  open(f, optimistic = false) {
    const prior = this.el
    const reuse = prior && f.id === prior.remoteId
    const early = reuse && prior.dirty
    const compatible = reuse && !!f.multi === (prior.tagName === 'TEXTAREA')
    if (!compatible) {
      this.close()
      const el = document.createElement(f.multi ? 'textarea' : 'input')
      el.id = 'edit'
      el.setAttribute('aria-label', 'Tekst w zdalnym polu')
      el.autocomplete = 'off'
      el.spellcheck = false
      el.remoteId = f.id
      el.confirmed = false
      el.oninput = e => {
        el.dirty = true
        if (!e.isComposing && el.confirmed) this.commit()
      }
      el.oncompositionend = () => {
        if (el.confirmed) this.commit()
      }
      el.onpaste = e => {
        e.preventDefault()
        const text = e.clipboardData.getData('text/plain')
        if (!text) return
        const insert = f.multi ? text.replace(/\r\n?/g, '\n') : text.replace(/[\n\r]/g, '')
        const available = el.maxLength - el.value.length + el.selectionEnd - el.selectionStart
        if (insert.length > available) {
          this.report('W tym polu zmieści się jeszcze ' + available + ' znaków.', true)
          return
        }
        const value = el.value,
          start = el.selectionStart,
          end = el.selectionEnd
        el.setRangeText(insert, start, end, 'end')
        el.dirty = true
        const action = { op: 'paste', id: el.remoteId, value, start, end, text: insert }
        if (el.confirmed) this.send(action)
        else (el.pastes ??= []).push(action)
      }
      el.onkeydown = e => {
        if (e.isComposing || e.altKey) return
        if (e.ctrlKey || e.metaKey) {
          if (e.key.toLowerCase() === 'a' && !el.confirmed) el.replaceAll = true
          return
        }
        if (
          ['Escape', 'Tab'].includes(e.key) ||
          (!f.multi && ['Enter', 'ArrowDown', 'ArrowUp'].includes(e.key))
        ) {
          e.preventDefault()
          if (el.confirmed) this.key(e.key)
          else el.pending = e.key
        }
      }
      $('paper').append(el)
      this.el = el
    }
    const el = this.el
    el.maxLength = f.limit ?? 16000
    el.confirmed = !optimistic
    el.field = f
    el.classList.toggle('confirmed', el.confirmed)
    if (el.confirmed) {
      el.style.backgroundColor = f.background || 'white'
      el.style.color = f.color
      el.style.textAlign = f.align
      el.style.direction = f.direction
      el.style.lineHeight = f.line ? Math.min(f.line, 64) + 'px' : 'normal'
      el.style.borderRadius = Math.min(f.radius || 0, 40) + 'px'
    }
    this.position()
    el.focus({ preventScroll: true })
    if (optimistic) return
    const start = prior?.replaceAll ? 0 : f.start
    const end = prior?.replaceAll ? f.value.length : f.end
    const typed = early ? prior.value : ''
    const pastes = early ? prior.pastes || [] : []
    el.value = f.value
    el.setSelectionRange(start, end)
    if (early) {
      el.setRangeText(typed, start, end, 'end')
      if (el.value.length > el.maxLength) {
        el.value = f.value
        this.report('Wpisany tekst przekracza limit pola.', true)
      } else {
        let remote = f.value
        // A paste may beat the focus acknowledgement. Translate provisional
        // offsets into the original selection, preserving the native paste event.
        const prefix = f.value.slice(0, start),
          suffix = f.value.slice(end)
        for (const paste of pastes) {
          const original = paste === pastes[0] && !paste.value
          const value = original ? f.value : prefix + paste.value + suffix
          const from = original ? start : start + paste.start
          const to = original ? end : start + paste.end
          if (remote !== value) this.send({ op: 'edit', id: f.id, value, start: from, end: to })
          this.send({ ...paste, id: f.id, value, start: from, end: to })
          remote = value.slice(0, from) + paste.text + value.slice(to)
        }
        if (remote !== el.value) this.commit()
        el.pastes = []
      }
    }
    if (reuse && prior.pending) this.key(prior.pending)
  }
  pasted(q, r) {
    // A site may cancel a paste or transform its text. Respect its editor result.
    const expected = q.value.slice(0, q.start) + q.text + q.value.slice(q.end)
    if (this.el?.remoteId === q.id && this.el.value === expected && r.value !== expected) {
      this.el.value = r.value
      this.el.setSelectionRange(r.start, r.end)
      this.report('Strona zmieniła wklejony tekst.')
    }
  }
  position() {
    if (!this.el) return
    const el = this.el,
      f = el.field
    const [x, y, w, h] = f.box
    const s = this.surface
    const box = s.scene?.boxes.find(b => b[0] === f.id)
    const panel = box && s.scene.panels[box[6]]
    const top = panel ? s.pinAt(panel, s.y) + box[2] - panel[1] + s.y : y + (el.origin ??= s.y)
    const [t, r, b, l] = f.insets || [0, 0, 0, 0]
    place(el, x + l, top + t, Math.max(w - l - r, 1), Math.max(h - t - b, 1))
    el.style.fontSize = Math.max(11, Math.min(f.font || 15, 40)) + 'px'
    const pad = f.padding || [0, 6, 0, 6]
    el.style.padding = pad
      .map((n, i) => Math.min(i === 3 ? (f.pad ?? n) : n, (i % 2 ? w : h) / 2) + 'px')
      .join(' ')
  }
  commit() {
    const el = this.el
    if (!el?.confirmed) return
    this.send({
      op: 'edit',
      id: el.remoteId,
      value: el.value,
      start: el.selectionStart,
      end: el.selectionEnd,
    })
  }
  key(key) {
    const id = this.el.remoteId
    if (['Escape', 'Tab', 'Enter'].includes(key)) {
      this.close()
      view.focus({ preventScroll: true })
    }
    this.send({ op: 'key', id, key })
  }
}
