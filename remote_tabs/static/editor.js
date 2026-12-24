// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { RichEditor } from './rich.js'
import { $, place, view } from './surface.js'

const tooLong = t('That text is too long for this field.', 'Wpisany tekst przekracza limit pola.')

// One bullet per code point. A Backspace in the masked field must never
// leave half a surrogate pair in Firefox, even after reconnecting.
function mask(el, length, start, end = start) {
  el.masked = length
  el.value = '•'.repeat(length)
  el.setSelectionRange(start, end)
}

function loginEdit(el, text, start, end, paste) {
  const length = el.masked
  const added = [...text].length
  const size = length - (end - start) + added
  if (size > 16000 || (size > el.maxLength && !(paste && el.field.login === 'otp'))) return null
  mask(el, size, start + added)
  if (!paste && el.field.login === 'otp' && el.maxLength === 1 && /^\d$/.test(text)) el.digits = ''
  return { op: 'insert', id: el.remoteId, length, start, end, text, paste }
}

// The OS handles IME, shortcuts and selection in a real local form control.
// Only send text once Gecko has acknowledged the intended, editable field.
export class Editor {
  constructor(surface, send, report, settle) {
    Object.assign(this, { surface, send, report, settle })
  }
  // A word that the system still composes. It counts as it stands now.
  flush() {
    const editor = this.el?.rich || this.el
    if (!editor?.composing) return
    editor.composing = false
    editor.changed()
  }
  close() {
    if (this.el?.digits) this.settle.lose()
    this.el?.rich?.close()
    if (this.el?.field.login) {
      this.el.value = ''
      this.el.digits = null
    }
    this.el?.remove()
    this.el = null
  }
  start(f) {
    this.close()
    if (f.rich) {
      this.el = new RichEditor(f, this.surface.y, this.send, this.report).el
      this.el.focus({ preventScroll: true })
      return this.el
    }
    const el = document.createElement(f.multi ? 'textarea' : 'input')
    el.id = 'edit'
    el.setAttribute('aria-label', t('Remote text field', 'Tekst w zdalnym polu'))
    if (f.login) {
      el.type = 'password'
      el.setAttribute('aria-label', f.login === 'otp' ? t('One-time code', 'Kod jednorazowy') : t('Password', 'Hasło'))
      if (f.login === 'otp') el.inputMode = 'numeric'
      el.masked = 0
      el.changes = []
      el.onbeforeinput = () => {
        if (!el.composing) el.range = [el.selectionStart, el.selectionEnd]
      }
    }
    el.autocomplete = 'off'
    el.spellcheck = false
    el.remoteId = f.id
    el.confirmed = false
    const changed = () => {
      el.dirty = true
      if (!f.login) {
        if (el.confirmed) this.send(this.edit(el))
        return
      }
      // Include deletes that started with a collapsed selection. A committed
      // IME composition is one change, not a series of intermediate drafts.
      const [from, to] = el.range || [0, el.masked]
      const start = Math.min(from, el.selectionStart)
      const tail = Math.min(el.masked - to, el.value.length - el.selectionEnd)
      const text = el.value.slice(start, el.value.length - tail)
      el.range = null
      this.login(el, text, start, el.masked - tail, false)
    }
    el.changed = changed
    el.oninput = e => {
      if (!e.isComposing && !el.composing) changed()
    }
    // Chrome sends no input event after a composition. A masked field would
    // read its own bullets in the one that Firefox adds, so leave it out.
    if (!f.login) {
      el.addEventListener('compositionstart', () => (el.composing = true))
      el.addEventListener('compositionend', () => {
        el.composing = false
        changed()
      })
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
      // A one-character box would swallow fast keystrokes while its input
      // handler moves focus. Wait for Firefox to identify the next box.
      if (el.digits != null && el.selectionStart === 1) {
        if (/^\d$/.test(e.key) || (el.digits && e.key === 'Backspace')) {
          e.preventDefault()
          el.digits = e.key === 'Backspace' ? el.digits.slice(0, -1) : el.digits + e.key
          return
        }
        if (e.key === 'Enter') {
          e.preventDefault()
          el.submit = true
          return
        }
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
    if (el.rich) return el.rich.paste(text)
    if (!text) return
    const insert = el.field.multi ? text.replace(/\r\n?/g, '\n') : text.replace(/[\n\r]/g, '')
    if (!insert) return
    const available = el.maxLength - el.value.length + el.selectionEnd - el.selectionStart
    if (insert.length > available && el.field.login !== 'otp') {
      this.report(t('Characters left in this field: ', 'Pozostałe znaki w tym polu: ') + available, true)
      return
    }
    if (el.field.login) return this.login(el, insert, el.selectionStart, el.selectionEnd, true)
    const value = el.value,
      start = el.selectionStart,
      end = el.selectionEnd
    el.setRangeText(insert, start, end, 'end')
    el.dirty = true
    const action = { op: 'paste', id: el.remoteId, value, start, end, text: insert }
    if (el.confirmed) this.send(action)
    else (el.pastes ??= []).push(action)
  }
  login(el, text, start, end, paste) {
    const action = loginEdit(el, text, start, end, paste)
    if (!action) {
      mask(el, el.masked, start, end)
      this.report(tooLong, true)
    } else if (el.confirmed) this.send(action)
    else el.changes.push(action)
  }
  open(f) {
    this.confirm(this.start(f), f)
  }
  advance(id, reply) {
    const el = this.el
    if (el?.remoteId !== id || el.digits == null) return
    // The application takes the focus away while it waits for the last input.
    if (document.activeElement !== el && !this.settle.asked) return
    const { digits, submit } = el
    el.digits = null
    if (reply.focus?.login === 'otp' && reply.focus.limit === 1 && !reply.focus.length) {
      this.open(reply.focus)
      if (digits) {
        this.login(this.el, digits[0], 0, 0, false)
        this.el.digits = digits.slice(1)
        this.el.submit = submit
        return
      }
    } else if (reply.changed || digits) {
      if (digits) this.settle.lose()
      return
    }
    if (submit) this.send(this.key(this.el, 'Enter', false))
  }
  // The next field can already own focus. Finish this specific draft even
  // if its local element was removed before Firefox answered the click.
  confirm(el, f) {
    const commands = []
    const typed = el.value,
      anchor = el.selectionStart,
      caret = el.selectionEnd
    const start = el.replaceAll ? 0 : f.start
    const end = el.replaceAll ? (f.login ? f.length : f.value.length) : f.end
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
    if (f.login) {
      mask(el, f.length, start, end)
      // Input can arrive before the click reply, even Tab or another click.
      // Replay the local offsets against the acknowledged selection exactly
      // once, keeping a native paste distinct from subsequent keystrokes.
      for (const change of el.changes) {
        if (el.digits != null && !change.paste && /^\d$/.test(change.text) && change.start > 0) {
          el.digits += change.text
          continue
        }
        const to = commands.length ? start + change.end : end
        const action = loginEdit(el, change.text, start + change.start, to, change.paste)
        if (!action) {
          this.report(tooLong, true)
          this.settle.lose()
          break
        }
        commands.push(action)
      }
      el.changes = null
      if (el !== this.el) el.value = ''
      else if (commands.length) el.setSelectionRange(start + anchor, start + caret)
      if (el.pending) commands.push(el.pending)
      return commands
    }
    el.value = f.value
    el.setSelectionRange(start, end)
    if (el.dirty) {
      if (f.value.length - (end - start) + typed.length > el.maxLength) {
        this.report(tooLong, true)
        this.settle.lose()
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
    if (
      !el?.confirmed ||
      el.remoteId !== id ||
      el.composing ||
      el.field.login ||
      el.value === result.value
    )
      return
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
    this.report(t('The page changed the pasted text.', 'Strona zmieniła wklejony tekst.'))
  }
  position() {
    if (!this.el) return
    if (this.el.rich) return this.el.rich.position()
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
