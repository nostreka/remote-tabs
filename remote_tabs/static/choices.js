// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { view } from './surface.js'

const GAP = 4,
  EDGE = 8
const clamp = (n, l, h) => Math.max(l, Math.min(n, h))

// Firefox reports a list it was about to open. Draw it here at the size of
// this screen, and only send back the ID of the option that was chosen.
export class Choices {
  constructor(surface, choose, closed) {
    Object.assign(this, { surface, choose, closed })
    view.addEventListener('pointerdown', e => (this.touch = e.pointerType === 'touch'), true)
    window.addEventListener('resize', () => this.position())
  }
  open(list) {
    this.close()
    this.list = list
    this.typed = ''
    // A backdrop takes the click that dismisses the list, like a native popup.
    const backdrop = (this.backdrop = document.createElement('div'))
    backdrop.id = 'choices'
    backdrop.classList.toggle('touch', !!this.touch)
    backdrop.onclick = e => {
      if (e.target === backdrop) this.dismiss()
    }
    const box = (this.box = document.createElement('div'))
    box.tabIndex = -1
    box.className = 'list' + (list.run ? ' menu' : '')
    box.setAttribute('role', list.run ? 'menu' : 'listbox')
    box.setAttribute('aria-label', list.name || t('List', 'Lista'))
    this.options = []
    for (const { label, options } of list.groups) {
      let parent = box
      if (list.run && this.options.length) box.append(document.createElement('hr'))
      if (label !== null) {
        parent = document.createElement('div')
        parent.setAttribute('role', 'group')
        parent.setAttribute('aria-label', label)
        const heading = document.createElement('div')
        heading.className = 'heading'
        heading.setAttribute('aria-hidden', 'true')
        heading.textContent = label
        parent.append(heading)
        box.append(parent)
      }
      for (const option of options) {
        const el = document.createElement('div')
        el.id = 'choice-' + this.options.length
        el.remoteId = option.id
        el.className = 'choice'
        el.setAttribute('role', list.run ? 'menuitem' : 'option')
        if (!list.run) el.setAttribute('aria-selected', option.selected)
        if (option.disabled) el.setAttribute('aria-disabled', 'true')
        else {
          el.onclick = () => this.pick(el)
          el.onpointermove = () => this.activate(el, false)
        }
        // An empty label still needs a full row.
        el.textContent = option.label || '\u00a0'
        parent.append(el)
        this.options.push(el)
      }
    }
    this.enabled = this.options.filter(el => !el.ariaDisabled)
    this.current = this.options.find(el => el.ariaSelected === 'true')
    box.onkeydown = e => this.key(e)
    backdrop.append(box)
    document.body.append(backdrop)
    this.position()
    box.focus({ preventScroll: true })
    this.activate(this.enabled.includes(this.current) ? this.current : this.enabled[0])
  }
  // The page can move the control while the list is open.
  get anchor() {
    const { surface, list } = this
    return surface.scene?.boxes.find(b => b[0] === list.id)?.slice(1, 5) || list.box
  }
  position() {
    if (!this.box) return
    const { box, surface } = this
    const [x, y, w, h] = this.anchor
    const r = view.getBoundingClientRect(),
      s = surface.scale
    const top = clamp(r.top + y * s, r.top, r.bottom),
      bottom = clamp(r.top + (y + h) * s, r.top, r.bottom)
    const { innerWidth, innerHeight } = window
    box.style.minWidth = Math.min(w * s, innerWidth - 2 * EDGE) + 'px'
    // Measure without lifting the limit, which would lose the scroll position.
    const wanted = box.scrollHeight
    const below = innerHeight - bottom - GAP - EDGE,
      above = top - GAP - EDGE
    const down = below >= Math.min(wanted, 240) || below >= above
    // A short window can leave no room on either side. Cover the control then.
    const height = Math.min(wanted, Math.max(down ? below : above, 160), innerHeight - 2 * EDGE)
    box.style.maxHeight = height + 'px'
    const edge = down ? bottom + GAP : top - GAP - height
    box.style.top = clamp(edge, EDGE, innerHeight - EDGE - height) + 'px'
    box.style.left = clamp(r.left + x * s, EDGE, innerWidth - EDGE - box.offsetWidth) + 'px'
  }
  activate(el, scroll = true) {
    if (!el || el === this.active) return
    this.active?.classList.remove('active')
    this.active = el
    el.classList.add('active')
    this.box.setAttribute('aria-activedescendant', el.id)
    if (scroll) {
      // Keep the group heading in view with its first option.
      const heading = el.previousElementSibling
      if (heading?.className === 'heading') heading.scrollIntoView({ block: 'nearest' })
      el.scrollIntoView({ block: 'nearest' })
    }
  }
  key(e) {
    if (e.metaKey || e.ctrlKey || e.isComposing) return
    const { enabled } = this
    const i = enabled.indexOf(this.active)
    const page = Math.max(1, Math.floor(this.box.clientHeight / (this.active?.offsetHeight || 30)) - 1)
    const target = {
      ArrowDown: i + 1,
      ArrowUp: i - 1,
      PageDown: i + page,
      PageUp: i - page,
      Home: 0,
      End: enabled.length - 1,
    }[e.key]
    if (target !== undefined) this.activate(enabled[clamp(target, 0, enabled.length - 1)])
    else if (e.key === 'Escape') this.dismiss()
    // Holding the key that opened the list must not choose from it.
    else if (e.key === 'Enter' || (e.key === ' ' && !this.typed)) {
      if (!e.repeat) this.pick(this.active)
    } else if (e.key === 'Tab') this.pick(this.active, { shift: e.shiftKey })
    else if ([...e.key].length === 1) this.find(e.key)
    else return
    e.preventDefault()
    e.stopPropagation()
  }
  // Look for the typed prefix. One letter moves on from the current option,
  // and repeating it goes through all options that start with it.
  find(key) {
    clearTimeout(this.pause)
    this.pause = setTimeout(() => (this.typed = ''), 1000)
    this.typed += key.toLocaleLowerCase()
    const { typed, enabled } = this
    const search = (text, skip) => {
      const from = enabled.indexOf(this.active) + skip
      const order = [...enabled.slice(from), ...enabled.slice(0, from)]
      return order.find(el => el.textContent.trim().toLocaleLowerCase().startsWith(text))
    }
    const again = typed === typed[0].repeat(typed.length)
    this.activate((typed.length > 1 && search(typed, 0)) || (again && search(typed[0], 1)))
  }
  pick(el, tab) {
    const { current, list } = this
    const [l, t, w, h] = this.anchor
    this.dismiss()
    // A menu of this viewer runs its own items.
    if (list.run) return el && !tab && list.run(el.remoteId)
    if (el && el !== current) {
      let { id, x, v, y } = list
      // Firefox checks that this point still hits the same control.
      if (x < l || x >= l + w || v < t || v >= t + h) {
        x = Math.floor(l + w / 2)
        v = Math.floor(t + h / 2)
      }
      this.choose({ op: 'select', id, x, v, y, option: el.remoteId })
    }
    if (tab) this.choose({ op: 'key', key: 'Tab', ...tab })
  }
  dismiss() {
    const { list } = this
    this.close()
    if (!list.run) this.closed(list)
  }
  close() {
    if (!this.box) return
    clearTimeout(this.pause)
    const focused = this.backdrop.contains(document.activeElement) || document.activeElement === document.body
    this.backdrop.remove()
    this.backdrop = this.box = this.active = this.list = null
    if (focused) view.focus({ preventScroll: true })
  }
}
