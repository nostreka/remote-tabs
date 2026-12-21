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
  start(f) {
    this.close()
    const el = document.createElement(f.multi ? 'textarea' : 'input')
    el.id = 'edit'
    el.setAttribute('aria-label', 'Tekst w zdalnym polu')
    el.autocomplete = 'off'
    el.spellcheck = false
    el.remoteId = f.id
    el.confirmed = false
    el.oncompositionstart = () => {
      el.composing = true
    }
    el.oninput = e => {
      el.dirty = true
      if (!e.isComposing && el.confirmed) this.send(this.edit(el))
    }
    el.oncompositionend = () => {
      el.composing = false
      if (el.confirmed) this.send(this.edit(el))
    }
    el.onpaste = e => {
      e.preventDefault()
      this.paste(el, e.clipboardData.getData('text/plain'))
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
        const action = this.key(el, e.key, e.shiftKey)
        if (el.confirmed) this.send(action)
        else el.pending = action
      }
    }
    $('paper').append(el)
    this.el = el

    el.field = f.box ? f : { ...f, box: [f.x, f.y, f.w, f.h] }
    el.maxLength = 16000
    this.position()
    el.focus({ preventScroll: true })
    return el
  }
  paste(el, text) {
    if (!text) return
    const insert = el.field.multi ? text.replace(/\r\n?/g, '\n') : text.replace(/[\n\r]/g, '')
    if (!insert) return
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
  open(f) {
    this.confirm(this.start(f), f)
  }
  // The next field can already own focus. Finish this specific draft even
  // if its local element was removed before Firefox answered the click.
  confirm(el, f) {
    const commands = []
    const typed = el.value,
      anchor = el.selectionStart,
      caret = el.selectionEnd
    const start = el.replaceAll ? 0 : f.start
    const end = el.replaceAll ? f.value.length : f.end
    el.maxLength = f.limit
    el.confirmed = true
    el.field = f
    if (el === this.el) {
      el.classList.add('confirmed')
      el.style.backgroundColor = f.background || 'white'
      el.style.color = f.color
      el.style.textAlign = f.align
      el.style.direction = f.direction
      el.style.lineHeight = f.line ? Math.min(f.line, 64) + 'px' : 'normal'
      el.style.borderRadius = Math.min(f.radius || 0, 40) + 'px'
      this.position()
    }
    el.value = f.value
    el.setSelectionRange(start, end)
    if (el.dirty) {
      if (f.value.length - (end - start) + typed.length > el.maxLength) {
        this.report('Wpisany tekst przekracza limit pola.', true)
      } else {
        el.setRangeText(typed, start, end, 'end')
        el.setSelectionRange(start + anchor, start + caret)
        let remote = f.value
        // Translate provisional offsets into the original selection, keeping
        // the native paste event separate from ordinary typing.
        const prefix = f.value.slice(0, start),
          suffix = f.value.slice(end)
        for (const paste of el.pastes || []) {
          const original = paste === el.pastes[0] && !paste.value
          const value = original ? f.value : prefix + paste.value + suffix
          const from = original ? start : start + paste.start
          const to = original ? end : start + paste.end
          if (remote !== value) commands.push({ op: 'edit', id: f.id, value, start: from, end: to })
          commands.push({ ...paste, id: f.id, value, start: from, end: to })
          remote = value.slice(0, from) + paste.text + value.slice(to)
        }
        if (remote !== el.value) commands.push(this.edit(el))
        el.pastes = null
      }
    }
    if (el.pending) commands.push(el.pending)
    return commands
  }
  update(id, result) {
    const el = this.el
    if (!el?.confirmed || el.remoteId !== id || el.composing || el.value === result.value) return
    el.value = result.value
    el.setSelectionRange(result.start, result.end)
  }
  pasted(q, r, queue) {
    // A site may cancel a paste or transform its text. A queued edit is a
    // full value, so blindly sending it would restore the rejected text.
    const left = q.value.slice(0, q.start) + q.text
    const right = q.value.slice(q.end)
    if (r.value === left + right) return
    let result = r
    const next = queue[0]
    if (next?.op === 'edit' && next.id === q.id) {
      // Preserve typing at the paste caret, now relative to the site's value.
      if (
        next.value.startsWith(left) &&
        next.value.endsWith(right) &&
        next.value.length >= left.length + right.length
      ) {
        const extra = next.value.slice(left.length, next.value.length - right.length)
        next.value = r.value.slice(0, r.start) + extra + r.value.slice(r.end)
        next.start = next.end = r.start + extra.length
        result = next
      } else queue.shift()
    }
    this.update(q.id, result)
    this.report('Strona zmieniła wklejony tekst.')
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
  edit(el) {
    return {
      op: 'edit',
      id: el.remoteId,
      value: el.value,
      start: el.selectionStart,
      end: el.selectionEnd,
    }
  }
  key(el, key, shift) {
    if (el === this.el && ['Escape', 'Tab', 'Enter'].includes(key)) {
      this.close()
      view.focus({ preventScroll: true })
    }
    return { op: 'key', id: el.remoteId, key, shift }
  }
}
