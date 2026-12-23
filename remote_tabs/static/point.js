// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { $, D, W, H } from './surface.js'
import { exchange, picked, updates } from './transport.js'

// Crop only the verified viewport, never a predicted strip or extra context.
function thumbnail([x, v, w, h]) {
  const scale = Math.min(D, 480 / w, 320 / h)
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(w * scale))
  canvas.height = Math.max(1, Math.round(h * scale))
  canvas.getContext('2d').drawImage($('live'), x * D, v * D, w * D, h * D, 0, 0, canvas.width, canvas.height)
  return canvas.toDataURL('image/png')
}

export function picker(surface, report, prepare) {
  let cancel
  updates.addEventListener('pick', ({ detail: token }) => {
    cancel?.()
    if (!token) return
    prepare()
    const layer = document.createElement('div')
    layer.id = 'picker'
    layer.tabIndex = 0
    $('stage').append(layer)
    layer.focus({ preventScroll: true })
    let start, next, busy, shown, finishing, retry
    cancel = item => {
      retry?.disconnect()
      report('')
      layer.remove()
      cancel = null
      picked(token, item)
    }
    layer.onkeydown = e => {
      if (e.key === 'Escape') cancel()
    }
    layer.onpointercancel = () => cancel()
    layer.onpointerdown = e => {
      if (e.button || finishing) return
      layer.setPointerCapture(e.pointerId)
      start = { ...surface.location(e), frame: surface.frame }
    }
    layer.onpointermove = e => {
      if (finishing) return
      next = surface.location(e)
      update()
    }
    layer.onpointerup = e => {
      if (!start || e.button || finishing) return
      finishing = true
      next = surface.location(e)
      update()
    }

    // Coalesce pointer moves. Always hit-test again on release and compare
    // with the highlighted node, not just its position in the document.
    async function update() {
      if (busy) return
      busy = true
      while (next && layer.isConnected) {
        retry?.disconnect()
        const end = next, done = finishing
        next = null
        const { x, v } = start || end
        const drag = Math.hypot(end.x - x, end.v - v) > 4
        const { rev, frame, y, scene } = surface
        const current = () => layer.isConnected && surface.rev === rev && surface.frame === frame && surface.y === y
        try {
          if (!frame || scene.y !== y || surface.holding || (start && start.frame !== frame))
            throw Error('changed')
          const q = {
            op: 'range', describe: true, x, v, y, rev, frame,
            endX: drag ? end.x : x, endY: drag ? end.v : v,
          }
          const reply = await exchange(q, false, current)
          reply?.release()
          if (!layer.isConnected) return
          const item = reply?.r.description
          if (!item || !current()) throw Error('changed')
          if (done) {
            if (shown && (shown.id !== item.id || shown.frame !== frame || (!drag && shown.text !== item.text)))
              throw Error('changed')
            cancel({
              ...item, url: scene.url, x, y: v, scroll: y, width: W, height: H, selection: drag,
              thumbnail: item.redacted ? null : thumbnail(item.box),
            })
            return
          }
          shown = { ...item, frame }
          layer.replaceChildren(...reply.r.rects.map(([x, v, w, h]) => {
            const box = document.createElement('span')
            Object.assign(box.style, {
              left: 100 * x / W + '%', top: 100 * v / H + '%',
              width: 100 * w / W + '%', height: 100 * h / H + '%',
            })
            return box
          }))
          report('')
        } catch (error) {
          if (!layer.isConnected) return
          layer.replaceChildren()
          shown = null
          if (done) {
            finishing = false
            start = null
          }
          // A refresh can overtake a hover. Retry that preview once on the
          // new pixels, never a click or a drag.
          if (error.message === 'changed' && !done && !start && !next && !end.retried) {
            retry = new MutationObserver(() => {
              retry.disconnect()
              if (start || !layer.isConnected) return
              next = { ...end, retried: true }
              update()
            })
            retry.observe($('live'), { attributeFilter: ['data-frame'] })
            prepare()
            continue
          }
          if (error.message === 'protected') return cancel()
          prepare()
          report(t('The view changed. Point again.', 'Widok się zmienił. Wskaż ponownie.'), true)
        }
      }
      busy = false
    }
  })
}
