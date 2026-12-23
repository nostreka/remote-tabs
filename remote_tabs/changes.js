// SPDX-License-Identifier: MPL-2.0
// Count what each tab paints and wake Python through a pipe. Nobody has to ask
// a quiet page, and a busy one is shown as soon as it changes.
const [path] = arguments
const { ctypes: C } = ChromeUtils.importESModule('resource://gre/modules/ctypes.sys.mjs')
const libc = C.open('libc.so.6')
// O_WRONLY | O_NONBLOCK. A full pipe already says everything there is to say.
const fd = libc.declare('open', C.default_abi, C.int, C.char.ptr, C.int)(path, 1 | 2048)
const write = libc.declare('write', C.default_abi, C.ssize_t, C.int, C.uint8_t.ptr, C.size_t)
const byte = new w.Uint8Array(1)
const counts = new WeakMap()
w.remoteTabChanged = browser => {
  counts.set(browser, (counts.get(browser) ?? 0) + 1)
  write(fd, byte, 1)
}
w.messageManager.addMessageListener('RemoteTabs:Painted', ({ target }) => w.remoteTabChanged(target))
const script = "addEventListener('MozAfterPaint', () => sendAsyncMessage('RemoteTabs:Painted'), true)"
w.messageManager.loadFrameScript('data:application/javascript,' + encodeURIComponent(script), true)
w.remoteTabPaints = () =>
  Object.fromEntries(w.gBrowser.browsers.map(b => [b.browserId, counts.get(b) ?? 0]))
return fd >= 0
