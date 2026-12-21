// SPDX-License-Identifier: MPL-2.0
// Executed in the parent process, never in the inspected page.
const [revision, path, width, height, top, scale, viewport, capacity, done] = arguments
const browser = w.gBrowser.selectedBrowser
const global = browser.browsingContext.currentWindowGlobal

const capture = async () => {
  if (global.innerWindowId !== revision) return 'changed'
  const rect = new w.DOMRect(0, top, width, height)
  const snapshot = await global.drawSnapshot(rect, scale, 'white', {
    drawView: viewport,
    resetScrollPosition: !viewport,
  })
  let frame
  try {
    frame = new w.VideoFrame(snapshot, { timestamp: 0 })
    const size = frame.allocationSize()
    if (frame.format !== 'BGRA' || size !== width * height * 4 * scale ** 2) return 'format'
    if (!this.bytes || this.bytes.length < size) this.bytes = new w.Uint8Array(size)
    const data = this.bytes.subarray(0, size)
    const [plane] = await frame.copyTo(data)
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
