// SPDX-License-Identifier: MPL-2.0
// Firefox opens the links and windows of a page as tabs and keeps their
// connection to it. Tell the service, which lists and shows them. One marker
// file exists while there is news, another while a page has blocked windows, so
// other commands need no driver call.
const [newsPath, blockedPath] = arguments
const { NavigableManager } = ChromeUtils.importESModule('chrome://remote/content/shared/NavigableManager.sys.mjs')
function marker(path) {
  const file = Cc['@mozilla.org/file/local;1'].createInstance(Ci.nsIFile)
  file.initWithPath(path)
  return on => {
    if (on === file.exists()) return
    if (on) file.create(Ci.nsIFile.NORMAL_FILE_TYPE, 0o600)
    else file.remove(false)
  }
}
const news = marker(newsPath), refused = marker(blockedPath)
const opened = [], closed = []
const count = browser => browser.popupAndRedirectBlocker?.getBlockedPopupCount() ?? 0

w.gBrowser.tabContainer.addEventListener('TabOpen', ({ target }) => {
  // The service opens its own tabs without one.
  const opener = target.openerTab?.linkedBrowser
  if (!opener) return
  const browser = target.linkedBrowser
  // Travelling must not change open pages, so the zone belongs to the tab.
  try {
    browser.browsingContext.timezoneOverride = opener.browsingContext.timezoneOverride
  } catch {}
  opened.push({ browser, opener: opener.browserId, at: Date.now() })
  news(true)
  w.remoteTabChanged(opener)
})
w.gBrowser.tabContainer.addEventListener('TabClose', ({ target }) => {
  closed.push(target.linkedBrowser.browserId)
  news(true)
  w.remoteTabChanged(target.linkedBrowser)
})
w.addEventListener('DOMUpdateBlockedPopups', () => {
  refused(w.gBrowser.browsers.some(count))
  w.remoteTabChanged(w.gBrowser.selectedBrowser)
})

w.remoteTabWindows = {
  take() {
    news(false)
    return {
      closed: closed.splice(0),
      opened: opened
        .splice(0)
        .filter(({ browser }) => browser.isConnected)
        .map(({ browser, opener, at }) => ({
          id: browser.browserId, opener, at, handle: NavigableManager.getIdForBrowser(browser),
        })),
    }
  },
  blocked: count,
  allow: browser => browser.popupAndRedirectBlocker.unblockAllPopups(),
}
return true
