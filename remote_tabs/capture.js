// SPDX-License-Identifier: MPL-2.0
// Executed in the parent process, never in the inspected page.
const [revision, path, width, height, top, scale, viewport, capacity, done] = arguments
const browser = w.gBrowser.selectedBrowser
const global = browser.browsingContext.currentWindowGlobal

async function save(data) {
  const file = Cc['@mozilla.org/file/local;1'].createInstance(Ci.nsIFile)
  file.initWithPath(path)
  const out = Cc['@mozilla.org/network/file-output-stream;1'].createInstance(Ci.nsIFileOutputStream)
  // Reuse the tmpfs pages on every full-size paint. Truncate only when
  // switching from two screens to one, or down to an animation band.
  const truncate = file.exists() && file.fileSize > data.byteLength
  const src = Cc['@mozilla.org/io/arraybuffer-input-stream;1'].createInstance(
    Ci.nsIArrayBufferInputStream
  )
  const copy = Cc['@mozilla.org/network/async-stream-copier;1'].createInstance(
    Ci.nsIAsyncStreamCopier2
  )
  // PR_WRONLY | PR_CREATE_FILE, optionally PR_TRUNCATE.
  out.init(file, 0x02 | 0x08 | (truncate ? 0x20 : 0), 0o600, 0)
  try {
    src.setData(data.buffer, 0, data.byteLength)
    copy.init(src, out, null, 256 * 1024, true, false)
    const status = await new Promise(resolve => {
      copy.QueryInterface(Ci.nsIAsyncStreamCopier).asyncCopy({
        onStartRequest() {},
        onStopRequest(_, status) { resolve(status) },
      }, null)
    })
    if (!Components.isSuccessCode(status)) throw Error('cannot export pixels')
  } finally {
    out.close()
    // Drop the stream's native copy immediately, even if GC is far away.
    src.setData(data.buffer, 0, 0)
  }
}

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
    await save(data)
    // Only the first capture can be taller than a viewport.
    if (size > capacity) this.bytes = new w.Uint8Array(data.buffer.transfer(capacity))
    return browser.browsingContext.currentWindowGlobal === global ? 'ok' : 'changed'
  } finally {
    frame?.close()
    snapshot.close()
  }
}
capture().then(done, () => done('capture'))
