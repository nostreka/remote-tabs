// SPDX-License-Identifier: MPL-2.0
// What the shared session keeps, by registrable domain. Shared tabs use
// Firefox's default container, and every thread has a container of its own.
// Firefox partitions what a page embeds from elsewhere, so an unpartitioned
// cookie or storage belongs to a site somebody opened. Cookie names, values
// and addresses never leave this script.
const shared = { userContextId: 0 }
const firstParty = { ...shared, privateBrowsingId: 0, partitionKey: "", firstPartyDomain: "" }
// A public suffix such as github.io can be a site as well, and so can an IP
// address. Neither has a registrable domain.
const registrable = host => {
  try { return Services.eTLD.getBaseDomainFromHost(host) } catch { return null }
}
const domain = host => registrable(host) ?? host
const site = uri => /^https?$/.test(uri.scheme) ? domain(uri.host) : null
const principals = origins => origins.map(o => Services.scriptSecurityManager.createContentPrincipalFromOrigin(o))
const owned = attributes => ChromeUtils.originAttributesMatchPattern(attributes, firstParty)

// Firefox clears a site with all its subdomains. Under a public suffix those
// belong to other people, so clear this one host.
function clearHost(host, flags, done) {
  Services.cookies.removeCookiesFromExactHost(host, JSON.stringify(shared))
  Services.qms.listOrigins().callback = async ({ resultCode, result }) => {
    if (resultCode !== Cr.NS_OK) return done(false)
    const own = principals(result).filter(p => p.asciiHost === host &&
      ChromeUtils.originAttributesMatchPattern(p.originAttributes, shared))
    const failed = await Promise.all([...own, ...principals(["https://" + host])].map(p => new Promise(resolve =>
      Services.clearData.deleteDataFromPrincipal(p, true, flags, { onDataDeleted: resolve }))))
    done(!failed.some(Boolean))
  }
}

w.remoteTabSignIns = {
  list(done) {
    const sites = new Set()
    for (const { rawHost, originAttributes } of Services.cookies.cookies)
      if (owned(originAttributes)) sites.add(domain(rawHost))
    Services.qms.getUsage(({ resultCode, result }) => {
      if (resultCode !== Cr.NS_OK) return done(null)
      for (const { origin, usage } of result) {
        const [principal] = principals([origin])
        if (usage > 0 && /^https?$/.test(principal.scheme) && owned(principal.originAttributes))
          sites.add(domain(principal.host))
      }
      done([...sites].sort())
    })
  },
  clear(site, done) {
    const { CLEAR_COOKIES, CLEAR_DOM_STORAGES, CLEAR_ALL_CACHES } = Ci.nsIClearDataService
    const flags = CLEAR_COOKIES | CLEAR_DOM_STORAGES | CLEAR_ALL_CACHES
    const finished = { onDataDeleted: failed => done(!failed) }
    // Clearing a container leaves its cached pages behind. The cache holds no
    // logins of its own, so empty it for every container.
    if (site === null) Services.clearData.deleteDataFromOriginAttributesPattern(shared, {
      onDataDeleted: failed => failed ? done(false) : Services.clearData.deleteData(CLEAR_ALL_CACHES, finished),
    })
    else if (registrable(site)) Services.clearData.deleteDataFromSite(site, shared, true, flags, finished)
    else clearHost(site, flags, done)
  },
  // The address and site of every open tab, by browser ID.
  pages() {
    return Object.fromEntries(w.gBrowser.browsers.map(({ browserId, currentURI: uri }) =>
      [browserId, [uri.spec, site(uri)]]))
  },
  site: url => site(Services.io.newURI(url)),
  // A sign-in form as its page describes it, with the sites it belongs to. Null
  // if this process knows another document there, or no HTTPS one.
  form(browser, { rev, origin, target, fields }) {
    const page = browser.browsingContext.currentWindowGlobal
    const owner = page?.documentPrincipal
    if (page?.innerWindowId !== rev || !page.documentURI.schemeIs("https") || owner.originNoSuffix !== origin) return null
    const [here, there] = [origin, target].map(url => registrable(new URL(url).hostname))
    return { origin, site: here, target, targetSite: there, fields }
  },
}
