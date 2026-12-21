// SPDX-License-Identifier: MPL-2.0
// The snapshot is already in the canvas colour space. Applying a second
// profile conversion can change even lossless pixels on a wide-gamut Mac.
export const decode = blob => createImageBitmap(blob, { colorSpaceConversion: 'none' })

// Exercise the actual decoder and colour path once. The sample is a 1×1
// lossless JPEG XL pixel with RGB (253, 230, 3).
const jxl = (async () => {
  try {
    const bytes = Uint8Array.from(atob('/woAEBAJCAABADQASxiLFcJJDuYB9hhzeg=='), c => c.charCodeAt(0))
    const ctx = new OffscreenCanvas(1, 1).getContext('2d')
    const image = await decode(new Blob([bytes]))
    ctx.drawImage(image, 0, 0)
    image.close()
    const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data
    return r === 253 && g === 230 && b === 3
  } catch {
    return false
  }
})()

const view = crypto.randomUUID()
const decoder = new TextDecoder()
window.addEventListener('pagehide', e => {
  if (!e.persisted) {
    navigator.sendBeacon('/close', new Blob([JSON.stringify({ view })], { type: 'application/json' }))
  }
})
export const simulatedRTT = 120
const delay = () => new Promise(resolve => setTimeout(resolve, simulatedRTT / 2))
// The host can process one command while sending the previous reply. Keep
// extra requests here so clicks can go ahead of speculative renders.
const actions = [],
  prefetch = []
let busy = 0,
  interaction = 0
async function request(q, valid, before) {
  if (busy >= 2) await new Promise(resolve => (q.op === 'strip' ? prefetch : actions).push(resolve))
  else busy++
  try {
    if (!valid()) return
    // A queued strip may outlive the gesture that requested it. Never drag
    // Firefox back to an old position after the next interaction.
    if (before !== interaction) delete q.follow
    const res = await fetch('/call', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...q, view }),
      signal: AbortSignal.timeout(45000),
    })
    if (!res.ok) throw Error('connection')
    return await res.arrayBuffer()
  } finally {
    const next = actions.shift() || prefetch.shift()
    if (next) next()
    else busy--
  }
}
export async function exchange(q, lag, valid) {
  const started = performance.now()
  if (['point', 'drag', 'wheel', 'key'].includes(q.op)) interaction++
  const before = interaction
  if (lag) await delay()
  if (q.op === 'go' || q.op === 'sample') q.jxl = await jxl
  const raw = await request(q, valid, before)
  if (!raw) return
  if (lag) await delay()
  if (!valid()) return
  const size = new DataView(raw).getUint32(0)
  const r = JSON.parse(decoder.decode(new Uint8Array(raw, 4, size)))
  if (r.refused) throw Error(r.refused)
  let pos = 4 + size
  const strip = r.strip && (r.top !== undefined || !r.base) ? [] : null
  if (strip && r.shift) strip.push({ shift: r.shift })
  const patches = r.patches || []
  const parts = patches.concat(r.under || []).map(([x, y, n, w, h], i) => {
    const blob = new Blob([new Uint8Array(raw, pos, n)])
    pos += n
    if (strip && i < patches.length) strip.push({ x, y, w, h, blob })
    return decode(blob)
  })
  const images = await Promise.all(parts)
  if (!valid()) {
    for (const img of images) img.close()
    return
  }
  return { r, images, strip, bytes: raw.byteLength, ms: performance.now() - started }
}
