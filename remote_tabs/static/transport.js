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
// Gecko can interrupt JSON or Blob construction during pagehide when
// the tab closes. Prepare the payload while the document is active.
const closeBody = new Blob([JSON.stringify({ view })], { type: 'application/json' })
if (document.body.hasAttribute('data-thread')) {
  // Keep the live form between turns without waking Gecko for a frame.
  setInterval(() => {
    fetch('/alive', { method: 'POST', body: closeBody, signal: AbortSignal.timeout(10000) }).catch(() => {})
  }, 120000)
}
window.addEventListener('pagehide', e => {
  if (!e.persisted) navigator.sendBeacon('/close', closeBody)
})
export const simulatedRTT = 120
export let fastLink = false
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
    const sent = performance.now()
    const res = await fetch('/call', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...q, view }),
      signal: AbortSignal.timeout(45000),
    })
    if (!res.ok) throw Error('connection')
    const raw = await res.arrayBuffer()
    return { raw, elapsed: performance.now() - sent }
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
  const transfer = await request(q, valid, before)
  if (!transfer) return
  const { raw, elapsed } = transfer
  if (lag) await delay()
  if (!valid()) return
  const size = new DataView(raw).getUint32(0)
  const r = JSON.parse(decoder.decode(new Uint8Array(raw, 4, size)))
  if (r.refused) throw Error(r.refused)
  // Use real transfers, excluding our queue, simulated RTT and host render.
  // A 2 MB strip needs about 170 ms at 12 MB/s. Leave headroom before
  // switching back to avoid oscillating on consecutive photo updates.
  if (!r.reset && raw.byteLength >= 256 * 1024) {
    const rate = raw.byteLength / Math.max(1, elapsed - r.ms)
    fastLink = rate > (fastLink ? 8000 : 12000)
  }
  let pos = 4 + size
  const parts = r.shift ? [{ shift: r.shift }] : []
  const patches = r.patches || []
  const decoding = patches.concat(r.under || []).map(([x, y, n, w, h], i) => {
    const blob = new Blob([new Uint8Array(raw, pos, n)])
    pos += n
    if (i < patches.length) parts.push({ x, y, w, h, blob })
    return decode(blob)
  })
  const images = await Promise.all(decoding)
  if (!valid()) {
    for (const img of images) img.close()
    return
  }
  return { r, images, parts, bytes: raw.byteLength, ms: performance.now() - started }
}
