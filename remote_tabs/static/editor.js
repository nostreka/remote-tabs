// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { RichEditor } from './rich.js'
import { $, place, view } from './surface.js'
import { settles } from './transport.js'

const tooLong = t('That text is too long for this field.', 'Wpisany tekst przekracza limit pola.')
const again = t('That didn’t reach the field. Enter it again.', 'To nie trafiło do pola. Wpisz to jeszcze raz.')
const BULLET = '•'

// One bullet per code point. A Backspace in the masked field must never
// leave half a surrogate pair in Firefox, even after reconnecting.
function mask(el, length, start, end = start) {
  el.masked = length
  el.at = [start, end]
  el.value = BULLET.repeat(length)
  el.setSelectionRange(start, end)
}

// A masked field shows what Firefox has as bullets. So everything else in it is
// new, and the missing bullets are what it replaced. That holds for typing,
// deleting, autocorrect, composed text and a value filled in at once, whatever
// events a browser reports and wherever the cursor is.
function difference(el) {
  const after = [...el.value],
    { masked } = el
  if (after.every(c => c === BULLET)) {
    // Only the cursor tells which ones are gone.
    const added = after.length - masked,
      at = el.selectionStart
    if (added < 0) return { start: at, end: at - added, text: '' }
    const start = Math.max(0, at - added)
    return added ? { start, end: start, text: BULLET.repeat(added) } : null
  }
  let start = 0,
    kept = 0
  while (start < masked && after[start] === BULLET) start++
  while (kept < masked - start && after.at(-1 - kept) === BULLET) kept++
  return { start, end: masked - kept, text: after.slice(start, after.length - kept).join('') }
}

// Put a change into the local field and return the command for Firefox. It is
// null if nothing has to leave yet, and false if the change doesn't fit.
function put(el, { start, end, text, paste = false }) {
  const boxes = el.field.login === 'otp' && el.limit === 1
  if (boxes && (!paste || el.waiting)) {
    const digits = text.replace(/[\s-]/g, '')
    if (/^\d*$/.test(digits)) return putCode(el, start, end, digits)
  }
  // Bullets between new characters could be old ones or not. A paste is exact.
  if (!paste && text.includes(BULLET) && /[^•]/.test(text)) return false
  const length = el.masked,
    added = [...text].length
  const size = length - (end - start) + added
  if (size > 16000 || (size > el.limit && !(paste && el.field.login === 'otp'))) return false
  mask(el, size, start + added)
  return { op: 'insert', id: el.remoteId, length, start, end, text, paste }
}

// The first of several boxes holds the whole code here. Firefox gets its first
// digit, and the others follow once it has found the next box.
function putCode(el, start, end, digits) {
  const before = el.code ?? (el.masked ? '?' : '') // Some digit that was there already.
  const code = before.slice(0, start) + digits + before.slice(end)
  const same = code[0] === before[0]
  if (code.includes('?', 1) || (code.length > 1 && same && !el.waiting)) return false
  el.code = code
  mask(el, code.length, start + digits.length)
  if (same) return null
  el.waiting = !!code
  const length = before ? 1 : 0
  return { op: 'insert', id: el.remoteId, length, start: 0, end: length, text: code[0] ?? '', paste: false }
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
    this.settled(editor)
  }
  // Firefox confirmed this field in the middle of a word.
  settled(el) {
    const { ready } = el
    el.ready = null
    if (ready) for (const action of this.confirm(el, ready)) this.send(action)
  }
  // What is still held back here will never leave.
  forfeit(el = this.el) {
    if (!el || !(el.code?.length > 1 || el.submit || (el.rich || el).composing)) return
    if (el.code) this.filled(el)
    el.submit = el.waiting = (el.rich || el).composing = false
    this.report(again, true)
    this.settle.lose()
  }
  // Firefox has the first digit. Nobody needs it here any more.
  filled(el) {
    el.code = null
    mask(el, 1, 1)
  }
  // Every way out of a field ends here, also if Firefox confirms it only later.
  leave(el) {
    this.forfeit(el)
    if (!el.field.login) return
    el.value = ''
    el.code = null
  }
  close() {
    if (!this.el) return
    this.leave(this.el)
    this.el.rich?.close()
    this.el.remove()
    this.el = null
  }
  start(f) {
    this.flush()
    this.close()
    if (f.rich) {
      this.el = new RichEditor(f, this.surface.y, this.send, this.report, this.settle).el
      this.keep(this.el, {})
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
    }
    el.autocomplete = 'off'
    el.spellcheck = false
    el.remoteId = f.id
    el.confirmed = false
    const changed = () => {
      // A browser can end a composition after the field is gone.
      if (el !== this.el && (f.login || el.confirmed)) return
      el.dirty = true
      if (!f.login) {
        if (el.confirmed && el.value !== el.sent) this.send(this.edit(el))
        return
      }
      const change = difference(el)
      if (change) this.login(el, change)
    }
    el.changed = changed
    el.oninput = e => {
      if (!e.isComposing && !el.composing) changed()
    }
    // Firefox adds an input event after a composition, and Chrome does not.
    // Send the text at once in both.
    el.addEventListener('compositionstart', () => (el.composing = true))
    el.addEventListener('compositionend', () => {
      const { composing } = el
      el.composing = false
      // A masked field that was flushed meanwhile has sent this already.
      if (f.login && !composing) mask(el, el.masked, ...el.at)
      else changed()
      this.settled(el)
    })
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
      // Enter belongs behind the whole code, not into its first box.
      if (el.waiting && e.key === 'Enter') {
        e.preventDefault()
        el.submit = true
        return
      }
      if (
        ['Escape', 'Tab'].includes(e.key) ||
        (!f.multi && ['Enter', 'ArrowDown', 'ArrowUp'].includes(e.key))
      ) {
        e.preventDefault()
        const action = this.key(el, e.key, e.shiftKey)
        if (e.key === 'Escape') this.last = null
        if (el.confirmed) this.send(action)
        else el.pending = action
      }
    }
    $('paper').append(el)
    this.el = el

    el.field = f.box ? f : { ...f, box: [f.x, f.y, f.w, f.h] }
    // No browser may cut a masked text before the difference is known.
    el.maxLength = el.limit = 16000
    this.position()
    el.focus({ preventScroll: true })
    return el
  }
  paste(el, text) {
    if (el.rich) return el.rich.paste(text)
    if (!text) return
    const insert = el.field.multi ? text.replace(/\r\n?/g, '\n') : text.replace(/[\n\r]/g, '')
    if (!insert) return
    const available = el.limit - el.value.length + el.selectionEnd - el.selectionStart
    if (insert.length > available && el.field.login !== 'otp') {
      this.report(t('Characters left in this field: ', 'Pozostałe znaki w tym polu: ') + available, true)
      this.settle.lose()
      return
    }
    if (el.field.login)
      return this.login(el, { start: el.selectionStart, end: el.selectionEnd, text: insert, paste: true })
    const value = el.value,
      start = el.selectionStart,
      end = el.selectionEnd
    el.setRangeText(insert, start, end, 'end')
    el.dirty = true
    el.sent = el.value
    el.from = undefined
    const action = { op: 'paste', id: el.remoteId, value, start, end, text: insert }
    if (el.confirmed) this.send(action)
    else (el.pastes ??= []).push(action)
  }
  login(el, change) {
    const action = put(el, change)
    if (action === false) {
      mask(el, el.masked, change.start)
      this.refuse(change)
    } else if (!el.confirmed) el.changes.push(change)
    else if (action) this.send(action)
  }
  // Nobody misses one more key in a full field, as in any browser.
  refuse({ text, paste }) {
    this.report(!paste && text.includes(BULLET) ? again : tooLong, true)
    if (paste || [...text].length > 1) this.settle.lose()
  }
  open(f) {
    this.confirm(this.start(f), f)
  }
  // The last field the person typed in, and what Firefox has there.
  keep(el, known) {
    this.last = { el, rev: this.surface.rev, known }
  }
  heard(q, r) {
    const { last } = this
    if (!last || last.el.remoteId !== q.id) return
    if (!r || r.refused) {
      const { known } = last
      // Unless Browser never got to it, the field may be another one by now.
      if (!known || !['busy', 'dialog', 'updating'].includes(r?.refused)) last.known = null
      // Commands are merged, so only the lost one says where the person was.
      else if (q.op === 'insert' && known.length === q.length) last.known = { ...known, start: q.start, end: q.end }
      else if (q.op === 'edit') {
        const at = q.start - q.value.length + known.value.length
        if (at >= 0 && at <= known.value.length) last.known = { ...known, start: at, end: at }
      }
    } else if (r.focus?.id === q.id) last.known = r.focus
    else if (q.op === 'edit') last.known = { value: q.value, start: q.start, end: q.end }
    else if (q.op === 'paste') last.known = { value: r.value, start: r.start, end: r.end }
    else if (q.op === 'insert' && q.length !== undefined) {
      const added = [...q.text].length,
        at = q.start + added
      last.known = r.changed ? null : { length: q.length - (q.end - q.start) + added, start: at, end: at }
    }
  }
  // Go on in that field if Firefox still has its focus there. This sends nothing.
  resume({ rev, field, rich }) {
    if (!this.last) return
    const { el, known } = this.last
    const there = rev === this.last.rev && (el.rich ? rich : field)?.id === el.remoteId
    if (this.el && this.el !== el) return
    if (!there || !known) return this.close()
    if (this.el) el.focus({ preventScroll: true })
    else if (el.rich) this.start({ ...rich, rich: true }).rich.confirm(rich)
    else {
      this.open({ ...el.field, ...known, ...field })
      // The page can have changed it since. Firefox compares before the first edit.
      if (!el.field.login) this.el.from = known.value
    }
  }
  advance(id, reply) {
    const el = this.el
    if (el?.remoteId !== id || !el.waiting) return
    // The application takes the focus away while it waits for the last input.
    const inert = settles && document.activeElement === document.body
    if (document.activeElement !== el && !this.settle.asked && !inert) return
    this.flush()
    const { submit } = el,
      rest = el.code.slice(1)
    this.filled(el)
    el.waiting = el.submit = false
    if (reply.focus?.login === 'otp' && reply.focus.limit === 1 && !reply.focus.length) {
      this.open(reply.focus)
      if (rest) {
        this.login(this.el, { start: 0, end: 0, text: rest })
        this.el.submit = submit
        return
      }
    } else if (reply.changed || rest) {
      // Without a focused field the page takes neither digits nor Enter.
      if (rest || submit) this.settle.lose()
      return
    }
    if (submit) this.send(this.key(this.el, 'Enter', false))
  }
  // The next field can already own focus. Finish this specific draft even
  // if its local element was removed before Firefox answered the click.
  confirm(el, f) {
    // The bullets would break up the word, and the keyboard could send it again.
    if (f.login && el.composing) {
      el.ready = f
      return []
    }
    const commands = []
    const typed = el.value,
      anchor = el.selectionStart,
      caret = el.selectionEnd
    const start = el.replaceAll ? 0 : f.start
    const end = el.replaceAll ? (f.login ? f.length : f.value.length) : f.end
    el.limit = f.limit
    if (!f.login) el.maxLength = f.limit
    el.sent = f.value
    el.confirmed = true
    el.field = f
    if (el === this.el) {
      this.keep(el, f)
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
      for (const [i, change] of el.changes.entries()) {
        const at = { start: start + change.start, end: i ? start + change.end : end }
        const action = put(el, { ...change, ...at })
        if (action === false) {
          this.refuse(change)
          this.settle.lose()
          break
        }
        if (action) commands.push(action)
      }
      el.changes = null
      if (el !== this.el) this.leave(el)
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
        el.sent = el.value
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
    el.value = el.sent = result.value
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
      } else this.settle.dropped(queue.shift())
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
    const { from } = el
    el.from = undefined
    el.sent = el.value
    return {
      op: 'edit',
      id: el.remoteId,
      value: el.value,
      start: el.selectionStart,
      end: el.selectionEnd,
      ...(from !== undefined && { from }),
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
