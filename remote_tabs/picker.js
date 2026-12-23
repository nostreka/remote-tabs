// SPDX-License-Identifier: MPL-2.0
// Hold a page's request for files for whoever controls its tab. Firefox would
// open a window that no viewer sees. The answer goes back through Gecko, so
// the page gets its usual input and change events, or cancel. A marker file
// exists while a request may be open, so other commands need no driver call.
const [path] = arguments
const marker = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile)
marker.initWithPath(path)
const { modeOpen, modeOpenMultiple, returnOK, returnCancel } = Ci.nsIFilePicker
const waiting = new Map()
let serial = 0

function owner(context) {
  const browser = context?.top.embedderElement
  return w.gBrowser.browsers.includes(browser) && browser.browsingContext === context.top ? browser : null
}
// A page that navigated away or closed no longer waits.
function live(request) {
  const { context, inner } = request
  return owner(context) && !context.isDiscarded && context.currentWindowGlobal?.innerWindowId === inner
}
function settle(id, files) {
  const request = waiting.get(id)
  waiting.delete(id)
  if (!waiting.size && marker.exists()) marker.remove(false)
  if (!request || !live(request)) return false
  w.remoteTabChanged(owner(request.context))
  request.files = files
  request.callback.done(files.length ? returnOK : returnCancel)
  return true
}
function current(browser) {
  let found = null
  for (const [id, request] of waiting) {
    if (!live(request)) settle(id, [])
    else if (owner(request.context) === browser) found = { id, request }
  }
  if (!found) return null
  const { mode, accept } = found.request
  return { id: found.id, multiple: mode === modeOpenMultiple, accept: [...accept].join(",").slice(0, 1024) }
}

function create(iid) {
  const request = { files: [], accept: new Set() }
  const picker = {
    init(context, title, mode) {
      Object.assign(request, { context, mode, inner: context?.currentWindowGlobal?.innerWindowId })
    },
    // The page's own accept tokens. The others are lists made from them.
    appendRawFilter(filter) { request.accept.add(filter) },
    appendFilter() {},
    appendFilters() {},
    open(callback) {
      request.callback = callback
      // Only a page's request for files has somebody to answer it. A folder,
      // a save dialog or Firefox's own window must not wait unseen.
      const browser = [modeOpen, modeOpenMultiple].includes(request.mode) && owner(request.context)
      if (!browser) return Services.tm.dispatchToMainThread(() => callback.done(returnCancel))
      for (const [id, other] of waiting) if (owner(other.context) === browser) settle(id, [])
      waiting.set(++serial, request)
      if (!marker.exists()) marker.create(Ci.nsIFile.NORMAL_FILE_TYPE, 0o600)
      w.remoteTabChanged(browser)
    },
    close() {},
    isModeSupported: async () => true,
    get mode() { return request.mode },
    get file() { return request.files[0] ?? null },
    get fileURL() { return request.files.length ? Services.io.newFileURI(request.files[0]) : null },
    get files() { return request.files.values() },
    domFileOrDirectory: null, domFileOrDirectoryEnumerator: null,
    defaultString: "", defaultExtension: "", filterIndex: 0, capture: 0, okButtonLabel: "",
    displayDirectory: null, displaySpecialDirectory: "", addToRecentDocs: false,
    QueryInterface: ChromeUtils.generateQI(["nsIFilePicker"]),
  }
  return picker.QueryInterface(iid)
}
Components.manager.QueryInterface(Ci.nsIComponentRegistrar).registerFactory(
  Components.ID("{6e1b1a7c-4b0e-4f57-9d0e-0c3c0a1f7b52}"), "Remote Tabs file picker",
  "@mozilla.org/filepicker;1", { createInstance: create },
)
w.remoteTabPicker = {
  current,
  answer(browser, id, paths) {
    if (current(browser)?.id !== id) return false
    return settle(id, paths.map(path => {
      const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile)
      file.initWithPath(path)
      return file
    }))
  },
}
