// SPDX-License-Identifier: MPL-2.0
// Resolve the initiating frame when Firefox adds the download. It may have
// disappeared by the time the transfer finishes, or another tab may be active.
const [directory, done] = arguments
const { Downloads } = ChromeUtils.importESModule("resource://gre/modules/Downloads.sys.mjs")
const tabs = new WeakMap()
const limit = 1024 ** 3
Downloads.getList(Downloads.ALL).then(async list => {
  async function discard(d) {
    await list.remove(d)
    await d.finalize(true)
    if (PathUtils.parent(d.target.path) === directory)
      await IOUtils.remove(d.target.path, { ignoreAbsent: true })
  }
  await list.addView({
    onDownloadAdded(d) {
      if (PathUtils.parent(d.target.path) !== directory) return
      const browser = BrowsingContext.get(d.source.browsingContextId)?.top.embedderElement
      if (!browser?.permanentKey) {
        discard(d).catch(() => {})
        return
      }
      const key = browser.permanentKey
      if (!tabs.has(key)) tabs.set(key, [])
      const entries = tabs.get(key)
      entries.push({ id: w.crypto.randomUUID(), download: d })
      if (entries.length > 20) discard(entries.shift().download).catch(() => {})
    },
    onDownloadChanged(d) {
      if ((d.currentBytes > limit || d.totalBytes > limit) && PathUtils.parent(d.target.path) === directory)
        discard(d).catch(() => {})
    },
  })
  w.gBrowser.tabContainer.addEventListener("TabClose", event => {
    const key = event.target.linkedBrowser?.permanentKey
    for (const { download } of tabs.get(key) || []) discard(download).catch(() => {})
    tabs.delete(key)
  })
  w.remoteTabDownloads = (browser, since) => {
    const records = tabs.get(browser.permanentKey) || []
    return records.flatMap(({ id, download: d }) => {
      if (!d.succeeded || !d.target.exists || d.target.size > limit || d.startTime.getTime() <= since)
        return []
      const source = w.URL.parse(d.source.url)
      return [{
        id, path: d.target.path, sizeBytes: d.target.size,
        url: source?.origin?.startsWith("https://") ? source.origin : "",
        completedAt: new Date(d.endTime || d.startTime).toISOString(),
      }]
    })
  }
  // Files still on their way, or ready for remoteTabDownloads to list.
  w.remoteTabTransfers = (browser, since) => (tabs.get(browser.permanentKey) || [])
    .filter(({ download: d }) => !d.stopped || d.succeeded && d.target.exists && d.startTime.getTime() > since)
    .map(({ id }) => id)
  done(true)
}).catch(() => done(false))
