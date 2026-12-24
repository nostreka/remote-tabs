// SPDX-License-Identifier: MPL-2.0
// Follow a navigation from the parent process. Asking the page would wait for
// a busy document, and selecting its tab would take Firefox from the others.
const { EventDispatcher } = ChromeUtils.importESModule(
  "chrome://remote/content/marionette/actors/MarionetteEventsParent.sys.mjs")
const loads = new Map()
let serial = 0
// The page says when a login that the service typed needs its next step.
Services.ppmm.addMessageListener("RemoteTabs:Filled", ({ data, target }) => {
  for (const load of loads.values()) {
    const page = load.browser.browsingContext?.currentWindowGlobal
    if (load.filling && page?.innerWindowId === data.rev && page.osPid === target.osPid) load.state = "ready"
  }
})
const errorPage = uri => /^about:(certerror|[^?]*error\?)/.test(uri)

EventDispatcher.on("page-load", (_, e) => {
  for (const load of loads.values()) {
    if (e.browsingContext !== load.browser.browsingContext) continue
    if (!load.filling && (e.type === "hashchange" || e.type === "popstate")) load.state = "ready"
    // The previous document can still finish loading after the navigation starts.
    if (!["DOMContentLoaded", "pageshow"].includes(e.type) || e.windowId === load.before) continue
    // A new content process starts with a temporary about:blank.
    if (e.readyState === "complete" ? e.isUncommittedInitialDocument : e.documentURI === "about:blank") continue
    load.state = errorPage(e.documentURI) ? "failed" : "ready"
  }
})

w.gBrowser.tabContainer.addEventListener("TabClose", ({ target }) => {
  for (const [id, load] of loads) if (load.browser === target.linkedBrowser) loads.delete(id)
})

w.remoteTabLoads = {
  start(filling) {
    const browser = w.gBrowser.selectedBrowser
    for (const [id, load] of loads) if (load.browser === browser) loads.delete(id)
    const before = browser.browsingContext.currentWindowGlobal?.innerWindowId
    loads.set(++serial, { browser, before, state: "loading", idle: 0, filling })
    return serial
  },
  state(id) {
    const load = loads.get(id)
    if (!load?.browser.isConnected) return "ready"
    if (load.state !== "loading") return load.state
    const { browser } = load
    // A question stops the document until somebody answers it.
    if (w.remoteTabDialogs?.waiting(browser)) return "ready"
    const [dialog] = browser.tabDialogBox?.getContentDialogManager().dialogs || []
    if (dialog?.frameContentWindow?.Dialog?.args.inPermitUnload === false) return "ready"
    if (browser.webProgress.isLoadingDocument) {
      load.idle = 0
      return "loading"
    }
    const page = browser.browsingContext.currentWindowGlobal
    if (page && page.innerWindowId !== load.before && !page.isInitialDocument)
      return errorPage(page.documentURI.spec) ? "failed" : "ready"
    if (load.filling) return "loading"
    // A download or an empty response keeps the old document. Firefox can also
    // take a moment to start, so do not conclude that from a single look.
    load.idle ||= Date.now()
    return Date.now() - load.idle > 500 ? "ready" : "loading"
  },
}

// Each tab has its own size and density. The window draws at density 2, so the
// page zoom supplies the rest. Firefox forgets the zoom of a tab with every new
// document. Restore it before the first script of the page can read it.
const sizes = new WeakMap()
const zoom = context => {
  const browser = context?.top === context && context.embedderElement
  const wanted = browser && sizes.get(browser.permanentKey)
  if (wanted && context.fullZoom !== wanted) context.fullZoom = wanted
}
w.FullZoom.onLocationChange = () => {}
Services.obs.addObserver(zoom, "browsing-context-did-set-embedder")

w.remoteTabSizes = {
  set(browser, width, height, density) {
    const scale = density / 2
    sizes.set(browser.permanentKey, scale)
    for (const [name, value] of [["width", width], ["height", height]])
      for (const limit of ["", "min-", "max-"])
        browser.style.setProperty(limit + name, value * scale + "px", "important")
    zoom(browser.browsingContext)
  },
}
