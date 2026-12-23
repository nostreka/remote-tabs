// SPDX-License-Identifier: MPL-2.0
// Hold a page's request for a passkey or a security key for whoever controls
// its tab. No key is ever on this machine. The person's own device signs, and
// only its answer comes back. A marker file exists while a request may be
// open, so other commands need no driver call.
const [path] = arguments
const marker = Cc['@mozilla.org/file/local;1'].createInstance(Ci.nsIFile)
marker.initWithPath(path)
const waiting = new Map()
let serial = 0

// Runs in every content process and reaches cross-site frames too. It takes
// the place of the page's functions before any of its scripts can run.
function hook() {
  const pending = new Map()
  let last = 0
  // Bytes travel as unpadded base64url, like the credential's own JSON.
  function plain(value) {
    if (value === null || typeof value !== 'object') return value
    if (value instanceof ArrayBuffer || ArrayBuffer.isView(value))
      return ChromeUtils.base64URLEncode(value, { pad: false })
    if (Array.isArray(value)) return value.map(plain)
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, plain(item)]))
  }
  const allowed = (win, name) =>
    win === win.top || win.document.featurePolicy.allowsFeature('publickey-credentials-' + name)

  // Build the answer from the page's own classes, so its checks still hold.
  function credential(win, answer) {
    const page = Cu.waiveXrays(win)
    const bytes = text => Cu.cloneInto(ChromeUtils.base64URLDecode(text, { padding: 'ignore' }), win)
    const copy = value => Cu.cloneInto(value, win)
    const make = (type, values, methods) => {
      const object = page.Object.create(page[type].prototype)
      const define = (key, value) =>
        page.Object.defineProperty(object, key, copy({ enumerable: true, configurable: true, writable: true })) &&
        (object[key] = value)
      for (const [key, value] of Object.entries(values)) define(key, value)
      for (const [key, method] of Object.entries(methods)) define(key, Cu.exportFunction(method, win))
      return object
    }
    const { response } = answer
    const created = 'attestationObject' in response
    const names = created
      ? ['clientDataJSON', 'attestationObject']
      : ['clientDataJSON', 'authenticatorData', 'signature', 'userHandle']
    const values = Object.fromEntries(names.map(name => [name, response[name] ? bytes(response[name]) : null]))
    const inner = make(
      created ? 'AuthenticatorAttestationResponse' : 'AuthenticatorAssertionResponse',
      values,
      created
        ? {
            getTransports: () => copy(response.transports ?? []),
            getAuthenticatorData: () => bytes(response.authenticatorData),
            getPublicKey: () => (response.publicKey ? bytes(response.publicKey) : null),
            getPublicKeyAlgorithm: () => response.publicKeyAlgorithm,
          }
        : {}
    )
    const extensions = structuredClone(answer.clientExtensionResults ?? {})
    for (const [holder, key] of [
      [extensions.prf?.results, 'first'],
      [extensions.prf?.results, 'second'],
      [extensions.largeBlob, 'blob'],
    ])
      if (typeof holder?.[key] === 'string')
        holder[key] = ChromeUtils.base64URLDecode(holder[key], { padding: 'ignore' })
    return make(
      'PublicKeyCredential',
      {
        id: answer.id,
        type: answer.type,
        rawId: bytes(answer.rawId),
        response: inner,
        authenticatorAttachment: answer.authenticatorAttachment ?? null,
      },
      { getClientExtensionResults: () => copy(extensions), toJSON: () => copy(answer) }
    )
  }

  function ask(win, name, options, ok, fail) {
    const id = ++last
    const refuse = (type, text) => fail(new win.DOMException(text, type))
    const signal = options.signal
    const reason = () => fail(Cu.waiveXrays(signal).reason)
    if (signal?.aborted) return reason()
    pending.set(id, { win, ok, refuse })
    signal?.addEventListener('abort', () => {
      if (!pending.delete(id)) return
      Services.cpmm.sendAsyncMessage('RemoteTabs:PasskeyEnd', { id })
      reason()
    })
    const conditional = options.mediation === 'conditional'
    Services.cpmm.sendAsyncMessage('RemoteTabs:Passkey', {
      id,
      type: name,
      context: win.browsingContext.id,
      inner: win.windowGlobalChild.innerWindowId,
      conditional,
      // One click counts for one request. A page that tries again by itself
      // must not look like a person who asked again.
      clicked: !conditional && win.document.consumeTransientUserGestureActivation(),
      options: options.text,
    })
  }

  function install(win) {
    if (!win.isSecureContext || !/^https?:$/.test(win.location.protocol)) return
    const page = Cu.waiveXrays(win)
    for (const name of ['create', 'get']) {
      const container = page.CredentialsContainer.prototype
      const native = container[name]
      Cu.exportFunction(
        function (options) {
          let request
          try {
            const { publicKey, mediation, signal } = Cu.waiveXrays(options)
            if (publicKey && allowed(win, name))
              request = {
                mediation,
                signal: signal && Cu.unwaiveXrays(signal),
                text: JSON.stringify(plain(Cu.cloneInto(publicKey, {}))),
              }
          } catch {
            // Firefox explains a malformed request better.
          }
          // Its own function also serves passwords and federated sign-in.
          if (!request) return native.call(this, options)
          return new win.Promise(
            Cu.exportFunction((ok, fail) => ask(win, name, request, ok, fail), win)
          )
        },
        container,
        { defineAs: name }
      )
    }
    // Sites offer a passkey only if this holds. The person's device decides.
    Cu.exportFunction(() => win.Promise.resolve(true), page.PublicKeyCredential, {
      defineAs: 'isUserVerifyingPlatformAuthenticatorAvailable',
    })
  }

  Services.cpmm.addMessageListener('RemoteTabs:PasskeyAnswer', ({ data }) => {
    const request = pending.get(data.id)
    pending.delete(data.id)
    if (!request || Cu.isDeadWrapper(request.win)) return
    try {
      if (data.credential) return request.ok(credential(request.win, data.credential))
    } catch {
      data.error = 'UnknownError'
    }
    request.refuse(data.error, 'The operation either timed out or was not allowed.')
  })
  Services.obs.addObserver(win => {
    try {
      install(win)
    } catch {
      // A document without these classes keeps Firefox's own behaviour.
    }
  }, 'content-document-global-created')
}

function owner(context) {
  const browser = context?.top.embedderElement
  return w.gBrowser.browsers.includes(browser) && browser.browsingContext === context.top ? browser : null
}
// A page that navigated away or closed no longer waits.
function live({ context, inner }) {
  return owner(context) && !context.isDiscarded && context.currentWindowGlobal?.innerWindowId === inner
}
function settle(id, answer) {
  const request = waiting.get(id)
  waiting.delete(id)
  w.clearTimeout(request?.timer)
  if (!waiting.size && marker.exists()) marker.remove(false)
  if (!request || !live(request)) return false
  w.remoteTabChanged(owner(request.context))
  if (answer) request.process.sendAsyncMessage('RemoteTabs:PasskeyAnswer', { id: request.id, ...answer })
  return true
}

Services.ppmm.addMessageListener('RemoteTabs:Passkey', ({ data, target }) => {
  const { id, type, inner, conditional, clicked } = data
  const context = BrowsingContext.get(data.context)
  const global = context?.currentWindowGlobal
  // A page process speaks only for its own documents.
  if (global?.innerWindowId !== inner || global.osPid !== target.osPid || !owner(context)) return
  const answer = error => target.sendAsyncMessage('RemoteTabs:PasskeyAnswer', { id, error })
  if (data.options.length > 64 * 1024) return answer('NotAllowedError')
  const options = JSON.parse(data.options)
  // Like Firefox, let a new request replace the previous one of the tab.
  for (const [other, request] of waiting)
    if (owner(request.context) === owner(context) && (!conditional || request.conditional))
      settle(other, { error: 'NotAllowedError' })
  const url = global.documentURI
  const own = ++serial
  // Nobody may ever answer, for example an older application. Like Firefox,
  // give up in the end. A conditional request only waits in the background.
  const limit = Math.min(Math.max(Number(options.timeout) || 300000, 60000), 600000)
  const timer = conditional ? 0 : w.setTimeout(() => settle(own, { error: 'NotAllowedError' }), limit)
  waiting.set(own, {
    id,
    type,
    inner,
    conditional,
    clicked,
    timer,
    context,
    process: target,
    options,
    url: url.prePath + url.filePath,
  })
  if (!marker.exists()) marker.create(Ci.nsIFile.NORMAL_FILE_TYPE, 0o600)
  w.remoteTabChanged(owner(context))
})
Services.ppmm.addMessageListener('RemoteTabs:PasskeyEnd', ({ data, target }) => {
  for (const [id, request] of waiting)
    if (request.id === data.id && request.process === target) settle(id, null)
})

function current(browser) {
  let found = null
  for (const [id, request] of waiting) {
    if (!live(request)) settle(id, null)
    else if (owner(request.context) === browser && (!found || found.conditional))
      found = { ...request, id }
  }
  if (!found) return null
  const { id, type, conditional, clicked, url, options } = found
  return { id, type, conditional, clicked, url, options }
}
w.remoteTabPasskeys = {
  current,
  answer: (browser, id, answer) => current(browser)?.id === id && settle(id, answer),
}
Services.ppmm.loadProcessScript('data:application/javascript,' + encodeURIComponent(`(${hook})()`), true)
return true
