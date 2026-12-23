// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { $, view, H } from './surface.js'
import { exchange } from './transport.js'

// Paths live in the same CSS coordinate space as the document strips.
function mark(id, rects, offset = 0) {
  $(id).setAttribute(
    'd',
    rects
      .map(([x, y, w, h]) => 'M' + x + ' ' + (y + offset) + 'h' + w + 'v' + h + 'h-' + w + 'Z')
      .join(' ')
  )
}

export function paintSelection(rects = [], origin = 0) {
  mark('drag', rects, origin)
}

export async function previewSelection(surface, start, end, valid) {
  start.to = end
  if (start.pending) return
  start.pending = true
  try {
    while (valid() && start.to) {
      const next = start.to
      start.to = null
      const q = {
        op: 'range',
        rev: surface.rev,
        x: start.x,
        v: start.v,
        y: start.y,
        endX: next.x,
        endY: next.v,
      }
      const reply = await exchange(q, $('delay').checked, valid)
      if (reply) paintSelection(reply.r.rects, start.y)
    }
  } catch {
    // The final gesture is checked separately, including document and scroll.
  } finally {
    start.pending = false
  }
}

// Keep the in-flight selection separate from local focus. The user can
// request Copy and move to a new field before the selection arrives.
export class PageSelection {
  constructor(editor, report) {
    Object.assign(this, { editor, report })
    // Firefox may dispatch Copy to a previously selected toolbar node.
    document.addEventListener('copy', e => this.copy(e))
    document.addEventListener('cut', () => this.cancelCopy())
    document.addEventListener('paste', e => this.paste(e), true)
    window.addEventListener('blur', () => this.cancelCopy())
  }
  clear() {
    this.current = null
    paintSelection()
  }
  reset() {
    this.cancelCopy()
    this.clear()
  }
  start() {
    this.current = {}
    return this.current
  }
  // Firefox itself paints what a page selects during its own drag.
  finish(gesture, result, origin, painted = false) {
    gesture.text = result?.selection || ''
    if (this.pending?.source === gesture) this.pending.resolve(gesture.text)
    if (gesture !== this.current || !result || painted) return
    paintSelection(result.rects, origin)
    this.report(gesture.text ? t('Text selected · ⌘C or Ctrl+C', 'Zaznaczono tekst · ⌘C lub Ctrl+C') : '')
  }
  cancelCopy() {
    clearTimeout(this.timeout)
    this.pending?.resolve('')
    this.pending = null
  }
  async copy(e) {
    if (e.isTrusted) this.cancelCopy()
    const source = this.current
    if (!source || document.activeElement !== view) return
    if (source.text) {
      e.preventDefault()
      e.clipboardData.setData('text/plain', source.text)
      this.report(t('Selection copied', 'Skopiowano zaznaczenie'))
      return
    }
    if (!e.isTrusted || source.text === '') return
    e.preventDefault()
    const copy = { source, ...Promise.withResolvers() }
    this.pending = copy
    this.timeout = setTimeout(() => this.cancelCopy(), 2000)
    // Start the write within the user's Copy gesture. A new copy,
    // a navigation or leaving this window invalidates a delayed reply.
    try {
      if (!navigator.clipboard?.write || !window.ClipboardItem) throw Error()
      const content = copy.promise.then(text => {
        if (!text || this.pending !== copy || !document.hasFocus()) throw Error()
        return new Blob([text], { type: 'text/plain' })
      })
      await navigator.clipboard.write([new ClipboardItem({ 'text/plain': content })])
      if (this.pending !== copy) return
      this.cancelCopy()
      this.report(t('Selection copied', 'Skopiowano zaznaczenie'))
    } catch {
      if (this.pending === copy) this.report(t('Copy again after the text is selected.', 'Skopiuj ponownie po zaznaczeniu tekstu.'), true)
    }
  }
  async paste(e) {
    const copy = this.pending,
      el = document.activeElement
    if (!copy || !e.isTrusted || !el.matches('input,textarea')) return
    // A very fast Paste still carries the old system clipboard. Never send
    // that value to the site. Wait for the text the user just requested.
    e.preventDefault()
    e.stopPropagation()
    const { value, selectionStart, selectionEnd } = el
    const text = await copy.promise
    if (!text || this.pending !== copy || el !== document.activeElement || !document.hasFocus()) return
    if (el.value !== value || el.selectionStart !== selectionStart || el.selectionEnd !== selectionEnd) {
      this.report(t('The field changed. Paste again.', 'Pole się zmieniło. Wklej tekst ponownie.'), true)
      return
    }
    if (el === this.editor.el) this.editor.paste(el, text)
    else if (el === $('query') || el === $('url')) document.execCommand('insertText', false, text)
  }
}

export class Finder {
  constructor(surface, send, report, activity) {
    Object.assign(this, { surface, send, report, activity })
    this.generation = 0
    this.box = $('find')
    this.input = $('query')
    this.reset()
    $('lookup').onclick = () => (this.box.hidden ? this.open() : this.close())
    $('dismiss').onclick = () => this.close()
    $('next').onclick = () => this.go(1)
    $('prev').onclick = () => this.go(-1)
    this.input.oninput = e => {
      if (!e.isComposing) this.search()
    }
    this.input.oncompositionend = () => this.search()
    document.addEventListener('keydown', e => {
      if (e.isComposing || $('lookup').disabled) return
      if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === 'f') {
        e.preventDefault()
        this.open()
      } else if (!this.box.hidden && e.key === 'Escape') {
        e.preventDefault()
        this.close()
      } else if (e.key === 'Enter' && e.target === this.input) {
        e.preventDefault()
        if (this.timer) this.run()
        else this.go(e.shiftKey ? -1 : 1)
      }
    })
  }
  open() {
    this.activity()
    this.box.hidden = false
    $('lookup').setAttribute('aria-expanded', 'true')
    this.input.focus({ preventScroll: true })
    this.input.select()
  }
  close() {
    this.reset()
    view.focus({ preventScroll: true })
  }
  reset() {
    this.box.hidden = true
    $('lookup').setAttribute('aria-expanded', 'false')
    this.input.value = ''
    this.clear()
  }
  clear() {
    this.generation++
    clearTimeout(this.timer)
    this.timer = null
    this.results = []
    this.index = -1
    this.render()
  }
  render() {
    const n = this.results.length
    $('next').disabled = $('prev').disabled = n === 0
    $('count').textContent = n
      ? this.index + 1 + '/' + n + (this.limited ? '+' : '')
      : this.input.value
        ? '0/0'
        : ''
    mark('matches', this.results.flat())
    mark('found', this.results[this.index] || [])
  }
  search() {
    this.activity()
    this.clear()
    if (this.input.value.trim()) {
      $('count').textContent = '…'
      this.timer = setTimeout(() => this.run(), 140)
    }
  }
  async run(keep = false) {
    clearTimeout(this.timer)
    this.timer = null
    const text = this.input.value.trim(),
      rev = this.surface.rev,
      gen = ++this.generation
    const valid = () => gen === this.generation && rev === this.surface.rev && !this.box.hidden
    if (!text || !rev) return
    try {
      const response = await exchange({ op: 'find', rev, text }, $('delay').checked, valid)
      if (!response) return
      this.results = response.r.matches
      this.limited = response.r.limited
      if (keep) {
        this.index = Math.min(this.index, this.results.length - 1)
        this.render()
      } else {
        this.index = this.results.findIndex(boxes => boxes[0][1] >= this.surface.y)
        this.go(0)
      }
    } catch {
      if (valid()) {
        this.clear()
        this.report(t('Couldn’t search the page.', 'Nie udało się przeszukać strony.'), true)
      }
    }
  }
  go(step) {
    this.activity()
    const n = this.results.length
    if (n) {
      this.index = (Math.max(0, this.index) + step + n) % n
      const [, y, , height] = this.results[this.index][0]
      const v = y - this.surface.y
      if (v < 100 || v + height > H - 25) {
        const top = Math.max(0, Math.min(this.surface.height - H, Math.round(y - H * 0.4)))
        if (Math.abs(this.surface.y - top) > 1)
          this.send({ op: 'sync', scroll: true, force: true, y: top })
      }
    }
    this.render()
  }
  reflow() {
    if (!this.results.length || this.box.hidden) return
    clearTimeout(this.timer)
    this.timer = setTimeout(() => this.run(true), 240)
  }
}
