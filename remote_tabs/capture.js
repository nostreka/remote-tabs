// SPDX-License-Identifier: MPL-2.0
// Executed in the parent process, never in the inspected page.
const [revision, path, width, height, top, scale, viewport, done] = arguments
const browser = w.gBrowser.selectedBrowser
const global = browser.browsingContext.currentWindowGlobal

async function save(pixels) {
  const { NetUtil } = ChromeUtils.importESModule('resource://gre/modules/NetUtil.sys.mjs')
  const file = Cc['@mozilla.org/file/local;1'].createInstance(Ci.nsIFile)
  file.initWithPath(path)
  const src = Cc['@mozilla.org/io/arraybuffer-input-stream;1'].createInstance(
    Ci.nsIArrayBufferInputStream
  )
  src.setData(pixels.buffer, 0, pixels.byteLength)
  const out = Cc['@mozilla.org/network/file-output-stream;1'].createInstance(Ci.nsIFileOutputStream)
  // Overwrite from offset zero without discarding the tmpfs pages on every paint.
  out.init(file, 0x02 | 0x08, 0o600, 0)
  const status = await new Promise(resolve => NetUtil.asyncCopy(src, out, resolve))
  if (!Components.isSuccessCode(status)) throw Error('cannot export pixels')
}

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
    await save(data)
    return browser.browsingContext.currentWindowGlobal === global ? 'ok' : 'changed'
  } finally {
    frame?.close()
    snapshot.close()
  }
}
capture().then(done, () => done('capture'))
