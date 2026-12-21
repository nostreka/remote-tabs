// SPDX-License-Identifier: MPL-2.0
const view = crypto.randomUUID()
const decoder = new TextDecoder()
window.addEventListener('pagehide', e => {
  if (!e.persisted) {
    navigator.sendBeacon('/close', new Blob([JSON.stringify({ view })], { type: 'application/json' }))
  }
})
const delay = () => new Promise(resolve => setTimeout(resolve, 60))
export async function exchange(q, lag, valid) {
  const started = performance.now()
  if (lag) await delay()
  if (!valid()) return
  const res = await fetch('/call', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...q, view }),
    signal: AbortSignal.timeout(45000),
  })
  if (!res.ok) throw Error('connection')
  const raw = await res.arrayBuffer()
  if (lag) await delay()
  if (!valid()) return
  const size = new DataView(raw).getUint32(0)
  const r = JSON.parse(decoder.decode(new Uint8Array(raw, 4, size)))
  if (r.refused) throw Error(r.refused)
  let pos = 4 + size
  const strip = r.strip && (r.top !== undefined || !r.base) ? [] : null
  if (strip && r.shift) strip.push({ shift: r.shift })
  const patches = r.patches || []
  const parts = patches.concat(r.under || []).map(([x, y, n], i) => {
    const blob = new Blob([new Uint8Array(raw, pos, n)], { type: 'image/png' })
    pos += n
    if (strip && i < patches.length) strip.push({ x, y, blob })
    return createImageBitmap(blob)
  })
  const images = await Promise.all(parts)
  if (!valid()) {
    for (const img of images) img.close()
    return
  }
  return { r, images, strip, bytes: raw.byteLength, ms: performance.now() - started }
}
