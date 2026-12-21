// SPDX-License-Identifier: MPL-2.0
// Executed in the parent process, never in the inspected page.
const [revision, path, width, height, top, scale, viewport, capacity, done] = arguments
const browser = w.gBrowser.selectedBrowser
const global = browser.browsingContext.currentWindowGlobal

const capture = async () => {
  if (global.innerWindowId !== revision) return 'changed'
  // ESR 153 takes a boolean resetScrollPosition here. It accepts an
  // options object but treats every non-null rect as document coordinates.
  // A null rect always captures the visible view. Use it until Gecko
  // actually reads drawView, then request narrow bands directly.
  const session = this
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
    // IOUtils releases its native copy after the write. Stream wrappers can
    // retain a full frame per call until the next JavaScript collection.
    if ((await IOUtils.write(path, data)) !== size) return 'capture'
    // Only the first capture can be taller than a viewport.
    if (size > capacity) this.bytes = new w.Uint8Array(data.buffer.transfer(capacity))
    return browser.browsingContext.currentWindowGlobal === global ? 'ok' : 'changed'
  } finally {
    frame?.close()
    snapshot.close()
  }
}
capture().then(done, () => done('capture'))
