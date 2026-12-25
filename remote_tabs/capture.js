// SPDX-License-Identifier: MPL-2.0
// Executed in the parent process, never in the inspected page.
const [revision, path, width, height, top, scale, viewport, room] = arguments
const browser = tab
const global = browser.browsingContext.currentWindowGlobal
const session = this
// A newer capture replaces one that nobody collected. The old one must not
// write into the shared pixels when its page answers at last.
const turn = (this.turn = (this.turn ?? 0) + 1)

// Python maps the same file. Copying into it takes a few milliseconds. A
// stream would push every frame through the kernel in small pieces.
function share(data, offset = 0) {
  if (!this.shared) {
    const { ctypes: C } = ChromeUtils.importESModule('resource://gre/modules/ctypes.sys.mjs')
    const libc = C.open('libc.so.6')
    const call = (name, ...types) => libc.declare(name, C.default_abi, ...types)
    const fd = call('open', C.int, C.char.ptr, C.int)(path, 2) // O_RDWR
    if (fd < 0) throw Error('cannot open pixels')
    const map = call('mmap', C.voidptr_t, C.voidptr_t, C.size_t, C.int, C.int, C.int, C.off_t)
    // PROT_READ | PROT_WRITE, MAP_SHARED. The mapping outlives the descriptor.
    const address = map(null, room, 3, 1, fd, 0)
    call('close', C.int, C.int)(fd)
    if (C.cast(address, C.intptr_t).value.toString() === '-1') throw Error('cannot map pixels')
    const copy = call('memcpy', C.voidptr_t, C.voidptr_t, C.uint8_t.ptr, C.size_t)
    const bytes = C.cast(address, C.uint8_t.array(room).ptr).contents
    this.shared = (pixels, offset = 0) => copy(bytes.addressOfElement(offset), pixels, pixels.byteLength)
  }
  if (offset + data.byteLength > room) throw Error('too many pixels')
  this.shared(data, offset)
}

// A page sends the files of its photos while its picture is drawn. Only the
// answer to the latest question counts.
if (!session.photos) {
  const waiting = (session.photos = { turn: 0, take: null })
  Services.ppmm.addMessageListener('RemoteTabs:Photos', ({ data, target }) => {
    const page = waiting.page
    if (data.turn !== waiting.turn || data.rev !== page?.innerWindowId || target.osPid !== page.osPid) return
    waiting.take(data.photos)
  })
}
session.photos.page = global

const capture = async () => {
  if (global.innerWindowId !== revision) return 'changed'
  // ESR 153 takes a boolean resetScrollPosition here. It accepts an
  // options object but treats every non-null rect as document coordinates.
  // A null rect always captures the visible view. Use it until Gecko
  // actually reads drawView, then request narrow bands directly.
  const wholeView = viewport && !session.viewRects
  const rect = wholeView ? null : new w.DOMRect(0, top, width, height)
  const snapshot = await global.drawSnapshot(rect, scale, 'white', {
    get drawView() {
      session.viewRects = true
      return viewport
    },
    resetScrollPosition: !viewport,
  })
  let frame
  try {
    if (session.turn !== turn) return 'capture'
    frame = new w.VideoFrame(snapshot, { timestamp: 0 })
    const region = wholeView
      ? { rect: { x: 0, y: top * scale, width: width * scale, height: height * scale } }
      : {}
    const size = frame.allocationSize(region)
    if (frame.format !== 'BGRA' || size !== width * height * 4 * scale ** 2) return 'format'
    if (!this.bytes || this.bytes.length < size) this.bytes = new w.Uint8Array(size)
    const data = this.bytes.subarray(0, size)
    const [plane] = await frame.copyTo(data, region)
    if (plane.offset !== 0 || plane.stride !== width * scale * 4) return 'format'
    if (session.turn !== turn) return 'capture'
    share.call(session, data)
    return browser.browsingContext.currentWindowGlobal === global ? 'ok' : 'changed'
  } finally {
    frame?.close()
    snapshot.close()
  }
}
this.capturing = capture().catch(() => 'capture')
return w.remoteTabFrames(tab)
