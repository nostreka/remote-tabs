// SPDX-License-Identifier: MPL-2.0
// Follow a navigation from the parent process. Asking the page would wait for
// a busy document, and selecting its tab would take Firefox from the others.
const { EventDispatcher } = ChromeUtils.importESModule(
  "chrome://remote/content/marionette/actors/MarionetteEventsParent.sys.mjs")
const loads = new Map()
let serial = 0

// Only the broker's listener, for this tab and container. Other requests
// keep Firefox's public HTTPS proxy, including requests from other tabs.
const devServers = new Map()
const local = uri => ["http", "ws"].includes(uri.scheme) &&
  /^nostreka-[0-9a-f-]{36}\.localhost$/.test(uri.asciiHost)
function routeFor(channel) {
  const uri = channel.URI
  if (!local(uri)) return
  const route = devServers.get(uri.hostPort)
  const info = channel.loadInfo
  if (route?.browser.isConnected &&
      info.targetBrowsingContext?.top === route.browser.browsingContext &&
      info.originAttributes.userContextId === route.container) return route
}
const proxies = Cc["@mozilla.org/network/protocol-proxy-service;1"].getService(Ci.nsIProtocolProxyService)
proxies.registerChannelFilter({
  applyFilter(channel, proxy, callback) {
    let result = proxy
    try { if (routeFor(channel)) result = null }
    finally { callback.onProxyFilterResult(result) }
  },
}, 0)
Services.obs.addObserver(channel => {
  if (!(channel instanceof Ci.nsIHttpChannel) || !local(channel.URI)) return
  const route = routeFor(channel)
  if (!route) return channel.cancel(Cr.NS_ERROR_ABORT)
  channel.loadFlags |= Ci.nsIRequest.LOAD_BYPASS_CACHE | Ci.nsIRequest.INHIBIT_CACHING
  channel.setRequestHeader("x-nostreka-preview", route.proof, false)
}, "http-on-modify-request")
w.remoteTabDevServers = {
  remove(origin) { devServers.delete(new URL(origin).host) },
  set(browser, origin, proof) {
    const host = new URL(origin).host
    const container = browser.browsingContext.originAttributes.userContextId
    if (!container || devServers.has(host)) throw Error("Invalid development tab")
    devServers.set(host, { browser, container, proof })
  },
}
w.gBrowser.addTabsProgressListener({
  onLocationChange(browser, progress, request, uri) {
    if (!progress.isTopLevel || !uri || uri.spec === "about:blank") return
    for (const [host, route] of devServers)
      if (route.browser === browser && (!local(uri) || uri.hostPort !== host)) devServers.delete(host)
  },
})

// Logins that the service typed, by tab: the document, the origin it may send
// the login to, and what became of it. "sent" can be the word of the page. "out"
// is what Firefox itself saw.
const fills = new Map()
const current = browser => browser?.browsingContext?.currentWindowGlobal
function ready(browser) {
  for (const load of loads.values()) if (load.filling && load.browser === browser) load.state = "ready"
}
// The page says when it needs the next step, and when the login went out.
Services.ppmm.addMessageListener("RemoteTabs:Filled", ({ data, target }) => {
  for (const load of [...loads.values()]) {
    const page = current(load.browser)
    if (page?.innerWindowId !== data.rev || page.osPid !== target.osPid) continue
    const fill = fills.get(load.browser)
    if (fill?.rev === data.rev) for (const key of ["pressed", "sent"]) fill[key] ||= !!data[key]
    if (data.ready) ready(load.browser)
  }
})
// Every form passes here after all scripts of its page, also one that a script
// sends, and before anything leaves this computer. A redirect passes again.
Services.obs.addObserver(channel => {
  if (!fills.size || !(channel instanceof Ci.nsIHttpChannel)) return
  const { isFormSubmission, redirectChain, triggeringWindowId, innerWindowID } = channel.loadInfo
  const post = channel.requestMethod === "POST"
  for (const [browser, fill] of fills) {
    // Many pages send the login from a script.
    if (!isFormSubmission && post && innerWindowID === fill.rev && fill.pressed) fill.out = true
    if (!isFormSubmission || triggeringWindowId !== fill.rev) continue
    const again = redirectChain.length > 0
    const refused = again ? (post && !channel.URI.schemeIs("https") ? "unfinished" : null)
      // The address of a page is shown to others and kept.
      : !post ? "address" : new URL(channel.URI.spec).origin !== fill.target ? "changed" : null
    if (!refused) {
      if (!again) Object.assign(fill, { sent: true, out: true, refused: null })
      return
    }
    channel.cancel(Cr.NS_BINDING_ABORTED)
    // Before the login goes out, or after it, another form says nothing about it.
    if (!again && (fill.out || !(fill.pressed || fill.sent))) return
    fill.refused = refused
    return ready(browser)
  }
}, "http-on-modify-request")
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
  for (const [host, route] of devServers)
    if (route.browser === target.linkedBrowser) devServers.delete(host)
  for (const [id, load] of loads) if (load.browser === target.linkedBrowser) loads.delete(id)
  fills.delete(target.linkedBrowser)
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

w.remoteTabFills = {
  begin(browser, rev, target) {
    fills.set(browser, { rev, target, pressed: false, sent: false, out: false, refused: null })
  },
  state(browser) {
    const { pressed, sent, out, refused } = fills.get(browser) ?? {}
    return { went: !!(pressed || sent), sent: !!sent, out: !!out, refused: refused ?? null }
  },
  end: browser => fills.delete(browser),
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
