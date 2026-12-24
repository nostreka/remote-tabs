// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { $, view } from './surface.js'

const mac = /Mac|iP(hone|ad)/.test(navigator.platform)
const KEYS = 'ArrowLeft ArrowRight ArrowUp ArrowDown Home End PageUp PageDown Backspace Delete Enter Escape Tab'
const NAMED = KEYS.split(' ')

// Translate a key for the page in Firefox on Linux, using the shortcuts of
// this computer. Null leaves the key to the local browser.
export function pageKey(e) {
  if (e.isComposing || e.keyCode === 229 || e.getModifierState('AltGraph')) return null
  const { key, shiftKey: shift, ctrlKey, metaKey, altKey } = e
  if (NAMED.includes(key)) {
    if (!mac) {
      const local = altKey || metaKey || (ctrlKey && /^(Tab|Page|Escape)/.test(key))
      return local ? null : { key, shift, ctrl: ctrlKey }
    }
    if (ctrlKey || (altKey && metaKey)) return null
    if (!metaKey) return { key, shift, ctrl: altKey && /^(Arrow|Backspace|Delete)/.test(key) }
    const line = { ArrowLeft: 'Home', ArrowRight: 'End' }[key]
    if (line) return { key: line, shift, ctrl: false }
    const ends = { ArrowUp: 'Home', ArrowDown: 'End', Enter: 'Enter' }[key]
    return ends ? { key: ends, shift, ctrl: true } : null
  }
  if (altKey || (mac ? ctrlKey || !metaKey : metaKey || !ctrlKey)) return null
  const letter = key.toLowerCase()
  // Lists in most editors use Shift with a digit, which types another character.
  const digit = shift && /^Digit[789]$/.test(e.code) && e.code.at(-1)
  if (digit) return { key: digit, shift, ctrl: true }
  if (letter.length !== 1) return null
  const page = shift ? 'z' : mac ? 'abikuz' : 'abikuyz'
  return page.includes(letter) ? { key: letter, shift, ctrl: true } : null
}

const split = text => Array.from(new Intl.Segmenter().segment(text), part => part.segment)
// Phones report a deletion only if there is something to delete.
const SEED = '\u200b'.repeat(4)

// A rich text editor cannot be mirrored. This empty local editor sits at the
// remote caret, so the OS can compose text, correct a word and offer paste.
// It sends each change in order, and the result arrives as pixels.
export class RichEditor {
  constructor({ id, x = 0, y = 0 }, origin, send, report, settle) {
    Object.assign(this, { send, report, settle, held: [] })
    const el = (this.el = document.createElement('textarea'))
    Object.assign(el, { id: 'edit', className: 'rich', rich: this, remoteId: id, confirmed: false })
    el.field = { id }
    el.setAttribute('aria-label', t('Remote text editor', 'Tekst w zdalnym edytorze'))
    this.preview = document.createElement('span')
    this.preview.id = 'composing'
    this.reseed()
    el.oninput = e => {
      if (!e.isComposing && !this.composing) this.changed()
    }
    // These events have no on… property. Firefox adds an input event after the
    // last one and Chrome does not. The second comparison finds nothing new.
    el.addEventListener('compositionstart', () => (this.composing = true))
    el.addEventListener('compositionupdate', e => (this.preview.textContent = e.data))
    el.addEventListener('compositionend', () => {
      this.composing = false
      this.changed()
    })
    el.onkeydown = e => this.key(e)
    el.onpaste = e => {
      e.preventDefault()
      this.paste(e.clipboardData.getData('text/plain'))
    }
    el.oncopy = e => this.copy(e)
    el.oncut = e => {
      if (this.copy(e)) this.put({ op: 'key', key: 'Delete' })
    }
    $('paper').append(el, this.preview)
    this.box = [x, y, 0, 20]
    this.position(origin)
  }
  reseed() {
    this.el.value = this.sent = SEED
    this.el.setSelectionRange(SEED.length, SEED.length)
  }
  put(q) {
    this.selection = null
    const command = { ...q, id: this.el.remoteId }
    if (this.el.confirmed) this.send(command)
    else this.held.push(command)
  }
  // Compare with what was sent. The OS may replace the end of a word, for
  // example with an accent, a suggestion or the result of a composition.
  changed() {
    const { value } = this.el
    const before = split(this.sent),
      after = split(value)
    let same = 0
    while (same < before.length && before[same] === after[same]) same++
    // One deletion is enough for any part of the seed.
    const kept = Math.max(same, SEED.length)
    const count = before.length - kept || (same < SEED.length ? 1 : 0)
    if (count) this.put({ op: 'key', key: 'Backspace', count: Math.min(count, 100) })
    const lines = after.slice(same).join('').replaceAll('\u200b', '').split('\n')
    lines.forEach((text, i) => {
      if (i) this.put({ op: 'key', key: 'Enter' })
      if (text) this.put({ op: 'insert', text })
    })
    this.sent = value
    if (same < SEED.length || lines.length > 1 || after.length > 200) this.reseed()
  }
  key(e) {
    // Remove a whole line on macOS, where Firefox on Linux needs two keys.
    if (mac && e.metaKey && e.key === 'Backspace') {
      this.put({ op: 'key', key: 'Home', shift: true })
      this.put({ op: 'key', key: 'Backspace' })
    } else {
      const key = pageKey(e)
      if (!key) return
      this.put({ op: 'key', ...key, count: 1 })
    }
    e.preventDefault()
    e.stopPropagation()
    this.reseed()
  }
  paste(text) {
    text = text.replace(/\r\n?/g, '\n')
    if (!text) return
    if (text.length > 16000) {
      this.settle.lose()
      return this.report(t('Paste at most 16,000 characters at once.', 'Wklej naraz najwyżej 16 000 znaków.'), true)
    }
    this.put({ op: 'insert', text, paste: true })
    this.reseed()
  }
  copy(e) {
    e.preventDefault()
    if (this.selection) e.clipboardData.setData('text/plain', this.selection)
    else this.report(t('Copy again after the text is selected.', 'Skopiuj ponownie po zaznaczeniu tekstu.'), true)
    return !!this.selection
  }
  // Input can start before Firefox confirms the click.
  confirm(rich) {
    this.el.confirmed = true
    this.el.remoteId = this.el.field.id = rich.id
    this.update(rich, !this.held.length)
    return this.held.splice(0).map(q => ({ ...q, id: rich.id }))
  }
  // Follow the caret. A selection is current only when no input is waiting.
  update(rich, current, origin) {
    this.box = rich.box
    this.selection = (current && rich.selection) || null
    this.el.style.setProperty('--caret', rich.selection ? 'transparent' : rich.color)
    if (!this.composing) this.preview.textContent = ''
    this.position(origin)
  }
  position(origin = this.origin) {
    this.origin = origin
    const [x, y, , h] = this.box
    for (const { style } of [this.el, this.preview]) {
      style.left = x + 'px'
      style.top = y + origin + 'px'
      style.height = style.lineHeight = h + 'px'
      style.fontSize = h * 0.8 + 'px'
    }
  }
  close() {
    const focused = document.activeElement === this.el
    this.el.remove()
    this.preview.remove()
    if (focused) view.focus({ preventScroll: true })
  }
}
