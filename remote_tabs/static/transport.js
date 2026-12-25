// SPDX-License-Identifier: MPL-2.0
// The snapshot is already in the canvas colour space. Applying a second
// profile conversion can change even lossless pixels on a wide-gamut Mac.
export const decode = blob => createImageBitmap(blob, { colorSpaceConversion: 'none' })

// Exercise the actual decoder and colour path once. The sample is a 1×1
// lossless JPEG XL pixel with RGB (253, 230, 3).
const jxlWorks = (async () => {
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

// Draw the visible part of an original photo. The host has done the same and
// built the rest of the picture on it, so a single other pixel is an error.
// Canvases on the processor give the same pixels on every computer.
async function original(blob, w, h, [x, y, dw, dh, smaller, sum]) {
  const bitmap = await createImageBitmap(blob, {
    colorSpaceConversion: 'none',
    ...(smaller && { resizeWidth: dw, resizeHeight: dh, resizeQuality: 'high' }),
  })
  const canvas = new OffscreenCanvas(w, h)
  const group = canvas.getContext('2d', { alpha: false, willReadFrequently: true })
  group.drawImage(bitmap, x, y, dw, dh)
  bitmap.close()
  let found = 0
  for (const pixel of new Uint32Array(group.getImageData(0, 0, w, h).data.buffer))
    found = Math.imul(found ^ pixel, 16777619)
  if (found >>> 0 !== sum) throw Error('photo')
  return canvas.transferToImageBitmap()
}
export const decodePart = ({ blob, w, h, photo }) => (photo ? original(blob, w, h, photo) : decode(blob))

// Other engines scale photos differently. Try both ways on a small JPEG.
const SAMPLE =
  '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5a' +
  'YVpQYEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAAR' +
  'CAAYABgDASIAAhEBAxEB/8QAGQABAAMBAQAAAAAAAAAAAAAAAAIEBQEG/8QAIRAAAQUAAgIDAQAAAAAAAAAAAQACAwQRBRIiMQYTUSH/xAAY' +
  'AQACAwAAAAAAAAAAAAAAAAADBQEEBv/EACIRAAEEAQMFAQAAAAAAAAAAAAIAAQMEEhEhMQUTFCNBUf/aAAwDAQACEQMRAD8AxoH2JLDAYXAE' +
  '+8XvI4oq3HdnSAEt9Klav0ajfFsZJWfjuThkkE3UMGgahyE7m7cSfqkbnlUtOWH4o8flmeUk5hRUuBc6xPLG89Opzf1EvmrZG7u2qr3qR2Jn' +
  'kAtnXeZ+MS1XsJsOcN/Vap0nVogA84R/URaJvZXyLl0HuEUhE6jJF9R2PxJ94iIlU1yWM8RfZKoOq2oRwAtl/9k='
// The visible size, the place and size of the whole photo, whether the
// decoder scales it, and the sum of the pixels in Firefox.
export const SCALED = [
  [40, 30, -1, -3, 43, 41, false, 2923321968],
  [15, 13, 0, -2, 15, 17, true, 877071270],
]
let photos = (async () => {
  try {
    const blob = new Blob([Uint8Array.from(atob(SAMPLE), c => c.charCodeAt(0))])
    for (const [w, h, ...photo] of SCALED) await original(blob, w, h, photo)
    return true
  } catch {
    return false
  }
})()

// An original came out differently here. From then on the host sends pixels.
let mismatched = false

const decoder = new TextDecoder()
export const embedded = window.parent !== window
export let interactive = !embedded
// Whether everything between here and Firefox can carry files.
export let receives = false
export const updates = new EventTarget()
// Tells an application that can sign in on this device what the page asks for.
export let signIn = null
// Opens a link or saves a file on this computer.
export let handOver = null
export let picked
// Says whether the field that the application asked for is on the page.
export let revealed = () => {}
// Says whether everything the person did has reached the page.
export let settled = () => {}
// Whether the application asks for that.
export let settles = false
// What the host said to each command, also if nobody waits for it any more.
export const replies = new WeakMap()
// The commands that have left this view.
export const left = new WeakSet()
// Every resize of the page gets a new number. The host refuses a position
// that was read from another shape.
let shape
export const setShape = value => (shape = value)

// An embedded document belongs to a single grant. The application replaces
// the iframe (and closes the old port) when the controller changes.
function channel() {
  const pending = new Map()
  let sequence = 0
  return new Promise(resolve => {
    function bind(event) {
      if (event.source !== parent || event.data?.type !== 'remote-tabs' || event.ports.length !== 1)
        return
      window.removeEventListener('message', bind)
      const port = event.ports[0]
      interactive = event.data.interactive === true
      receives = event.data.uploads === true
      if (event.data.menu) handOver = (item, bytes) => port.postMessage({ ...item, bytes }, bytes ? [bytes] : [])
      if (event.data.signIn) signIn = asked => port.postMessage({ type: 'signIn', ...asked })
      document.body.toggleAttribute('data-watch', !interactive)
      for (const el of document.querySelectorAll('nav, #view, #find, #pages')) el.inert = !interactive
      if (interactive && event.data.describe) port.postMessage({ type: 'pickerReady' })
      picked = (token, item) => port.postMessage({ type: 'picked', token, item })
      if (interactive && event.data.reveal) port.postMessage({ type: 'revealReady' })
      // The application numbers its requests, so it can tell a late answer apart.
      revealed = ({ kept, attempt }, found) =>
        port.postMessage({ type: 'revealed', kept, found, ...(attempt === undefined ? {} : { attempt }) })
      settles = interactive && event.data.settle === true
      if (settles) port.postMessage({ type: 'settleReady' })
      settled = (attempt, ok) => port.postMessage({ type: 'settled', attempt, ok })
      port.onmessage = ({ data }) => {
        if (settles && data?.type === 'settle') {
          updates.dispatchEvent(new CustomEvent('settle', { detail: data.attempt }))
          return
        }
        if (interactive && data?.type === 'reveal') {
          updates.dispatchEvent(new CustomEvent('reveal', { detail: { kept: data.kept, attempt: data.attempt } }))
          return
        }
        if (interactive && data?.type === 'pick') {
          updates.dispatchEvent(new CustomEvent('pick', { detail: data.token }))
          return
        }
        if (data?.type === 'refresh') updates.dispatchEvent(new Event('refresh'))
        else pending.get(data?.id)?.(data)
      }
      resolve((command, bytes) => new Promise((accept, reject) => {
        if (!interactive && command.op !== 'attach' && !(command.op === 'sync' && !command.scroll)) {
          reject(Error('refused'))
          return
        }
        const id = ++sequence
        const timeout = setTimeout(() => {
          pending.delete(id)
          reject(Error('connection'))
        }, 45000)
        pending.set(id, ({ raw, error }) => {
          clearTimeout(timeout)
          pending.delete(id)
          if (raw instanceof ArrayBuffer) accept(raw)
          else reject(Error(error || 'connection'))
        })
        port.postMessage({ id, command, bytes }, bytes ? [bytes] : [])
      }))
    }
    window.addEventListener('message', bind)
  })
}

function local() {
  const view = crypto.randomUUID()
  const closeBody = new Blob([JSON.stringify({ view })], { type: 'application/json' })
  if (document.body.hasAttribute('data-thread')) {
    setInterval(() => {
      fetch('/alive', { method: 'POST', body: closeBody, signal: AbortSignal.timeout(10000) }).catch(() => {})
    }, 120000)
  }
  window.addEventListener('pagehide', e => {
    if (!e.persisted) navigator.sendBeacon('/close', closeBody)
  })
  return async q => {
    const res = await fetch('/call', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...q, view }),
      signal: AbortSignal.timeout(45000),
    })
    if (!res.ok) throw Error('connection')
    return res.arrayBuffer()
  }
}

if (embedded) {
  document.body.dataset.thread = ''
  document.body.dataset.resume = ''
}
const transport = embedded ? channel() : local()
export const simulatedRTT = 120
export let fastLink = false
const delay = () => new Promise(resolve => setTimeout(resolve, simulatedRTT / 2))
// The host can process one command while sending the previous reply. Keep
// extra requests here so clicks can go ahead of speculative renders.
const actions = [],
  prefetch = []
let busy = 0,
  interaction = 0,
  drawn = Promise.resolve()
async function request(q, valid, before) {
  // The host sets a waiting request aside. It takes no turn from the others.
  // A held button cannot wait for them.
  if (q.wait || q.op === 'grab') return send(q)
  // Nor does a click, or the question before it, unless an earlier scroll or
  // input still waits. The view waits for each answer before it sends another.
  if (['point', 'hover'].includes(q.op) && !actions.length) return valid('send') ? send(q) : undefined
  // Nothing else limits a leave, and the next click makes it void. So it waits
  // where it holds up no click.
  if (busy >= 2) await new Promise(resolve => (['strip', 'leave'].includes(q.op) ? prefetch : actions).push(resolve))
  else busy++
  try {
    if (!valid('send')) return
    // A queued strip may outlive the gesture that requested it. Never drag
    // Firefox back to an old position after the next interaction.
    if (before !== interaction) delete q.follow
    return await send(q)
  } finally {
    const next = actions.shift() || prefetch.shift()
    if (next) next()
    else busy--
  }
}
async function send(q) {
  const sent = performance.now()
  left.add(q)
  const raw = await (await transport)(q)
  return { raw, elapsed: performance.now() - sent }
}
// File contents have their own small window in uploads.js. They never take
// a place that an input or an image is waiting for.
export async function upload(q, bytes) {
  const raw = await (await transport)(q, bytes)
  const r = JSON.parse(decoder.decode(new Uint8Array(raw, 4, new DataView(raw).getUint32(0))))
  if (r.refused) throw Error(r.refused)
  return r
}
export async function exchange(q, lag, valid) {
  const started = performance.now()
  if (['point', 'drag', 'wheel', 'key', 'insert'].includes(q.op) || q.step === 'start') interaction++
  const before = interaction
  if (lag) await delay()
  if (q.op === 'go' || q.op === 'sample' || q.op === 'attach') {
    q.jxl = await jxlWorks
    q.animations = true
    q.photos = await photos
  }
  if (mismatched && ['sync', 'strip'].includes(q.op)) q.photos = false
  q.shape ??= shape
  // Both ends must agree on the units used by the masked editor.
  if (embedded) q.loginEditor = 'codepoints'
  const transfer = await request(q, valid, before)
  if (!transfer) return
  const { raw, elapsed } = transfer
  const size = new DataView(raw).getUint32(0)
  const r = JSON.parse(decoder.decode(new Uint8Array(raw, 4, size)))
  replies.set(q, r)
  if (lag) await delay()
  if (!valid()) return
  if (r.refused) throw Error(r.refused)
  // Use real transfers, excluding our queue, simulated RTT and host render.
  // A 2 MB strip needs about 170 ms at 12 MB/s. Leave headroom before
  // switching back to avoid oscillating on consecutive photo updates.
  if (!r.reset && raw.byteLength >= 256 * 1024) {
    const rate = raw.byteLength / Math.max(1, elapsed - r.ms)
    fastLink = rate > (fastLink ? 8000 : 12000)
  }
  if (r.image) return { r, file: raw.slice(4 + size) }
  let pos = 4 + size
  const parts = r.shift ? [{ shift: r.shift }] : []
  const patches = r.patches || []
  const animSizes = []
  for (const a of r.anims || []) {
    animSizes.push(a.layer)
    if (a.cover) animSizes.push(a.cover[4])
  }
  const decoding = patches
    .concat(r.under || [])
    .map(([x, y, n, w, h, photo], i) => {
      const part = { x, y, w, h, photo, blob: new Blob([new Uint8Array(raw, pos, n)]) }
      pos += n
      if (i < patches.length) parts.push(part)
      return decodePart(part)
    })
    .concat(
      animSizes.map(n => {
        const blob = new Blob([new Uint8Array(raw, pos, n)])
        pos += n
        return decode(blob)
      })
    )
  // Each frame builds on the one before it. A small one can decode first but
  // must wait until its predecessor is on the screen.
  let release = () => {}
  const turn = r.frame && drawn
  if (turn) drawn = new Promise(resolve => (release = resolve))
  let images = []
  try {
    images = await Promise.all(decoding)
    await turn
  } catch (error) {
    release()
    if (error.message !== 'photo') throw error
    photos = false
    mismatched = true
    // The view asks for a strip again by itself.
    if (!r.frame) throw Error('changed')
    const again = await exchange({ op: 'sync', rev: r.rev, frame: 0, y: r.y, scroll: false, force: true }, lag, valid)
    // What the first answer said about the page still holds, but not its pixels.
    const rest = { strip: undefined, under: undefined, anims: undefined, followed: undefined }
    return again && { ...again, r: { ...r, ...rest, ...again.r } }
  }
  if (!valid()) {
    for (const img of images) img.close()
    release()
    return
  }
  const delivery = Math.max(0, (elapsed - (r.ms || 0)) / 2)
  return { r, images, parts, release, bytes: raw.byteLength, ms: performance.now() - started, delivery }
}
