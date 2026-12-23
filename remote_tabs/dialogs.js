// SPDX-License-Identifier: MPL-2.0
// Hold a page's alert, confirm, prompt or leave question for whoever controls
// its tab. Firefox would draw a window that no viewer sees, and the driver
// would dismiss it. A marker file exists while any page waits for an answer,
// so ordinary commands need no extra driver call.
const [path] = arguments
const { PromptParent } = ChromeUtils.importESModule("resource:///actors/PromptParent.sys.mjs")
const marker = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile)
marker.initWithPath(path)
const waiting = new Map()
const closing = new WeakSet()
let serial = 0

function first(browser) {
  for (const [id, question] of waiting) if (question.key === browser.permanentKey) return { id, ...question }
  return null
}

PromptParent.prototype.openPromptWithTabDialogBox = function (args) {
  const browser = this.browsingContext.top.embedderElement
  const key = browser?.permanentKey
  const type = args.inPermitUnload ? "beforeunload" : args.promptType
  const reply = (ok, value) => ({
    ...args, promptPrincipal: null, ok, buttonNumClicked: ok ? 0 : 1, ...(value != null && { value }),
  })
  // Closing a tab never waits for its page. Sign-in and other browser
  // questions have no answer here and stay dismissed.
  if (closing.has(key)) return Promise.resolve(reply(type === "beforeunload"))
  if (!key || !["alert", "confirm", "prompt", "beforeunload"].includes(type)) return Promise.resolve(reply(false))
  const { promise, resolve } = Promise.withResolvers()
  const id = ++serial
  const settle = value => {
    waiting.delete(id)
    this.unregisterPrompt(id)
    if (!waiting.size && marker.exists()) marker.remove(false)
    resolve(value)
    w.remoteTabChanged(browser)
  }
  const principal = args.promptPrincipal || this.manager.documentPrincipal
  waiting.set(id, {
    key, type,
    origin: principal.schemeIs("https") ? principal.originNoSuffix : null,
    message: (type === "beforeunload" ? "" : args.text || "").slice(0, 4000),
    value: type === "prompt" ? (args.value || "").slice(0, 4000) : null,
    answer: (ok, value) => settle(reply(ok, value)),
  })
  // A page that navigates away or crashes takes its question along.
  this.registerDialog({ abort: () => settle({ ...reply(false), promptAborted: true }) }, id)
  if (!marker.exists()) marker.create(Ci.nsIFile.NORMAL_FILE_TYPE, 0o600)
  // A click that opened the question is still inside the page. Release the
  // driver, which waits for that script in one of the tab's frames.
  for (const context of this.browsingContext.top.getAllBrowsingContextsInSubtree())
    context.currentWindowGlobal?.getExistingActor("MarionetteCommands")?.notifyDialogOpened()
  w.remoteTabChanged(browser)
  return promise
}

w.remoteTabDialogs = {
  waiting: first,
  current(browser) {
    const question = first(browser)
    if (!question) return null
    const { id, type, origin, message, value } = question
    return { id, type, origin, message, ...(value !== null && { value }) }
  },
  answer(id, ok, value) {
    waiting.get(id)?.answer(ok, value)
  },
  close() {
    const browser = w.gBrowser.selectedBrowser
    closing.add(browser.permanentKey)
    for (const question of [...waiting.values()])
      if (question.key === browser.permanentKey) question.answer(question.type === "beforeunload")
  },
}
