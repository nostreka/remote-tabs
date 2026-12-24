// SPDX-License-Identifier: MPL-2.0
// Describe the sign-in fields in view, never their values. The person's device
// shows the same fields under the site's address, where a password manager
// recognizes them. Private control asks for this, and the service does before a
// broker may fill in a login.
const accountName = /user|login|e-?mail|phone|account|identifier/i
const hint = el => (el.getAttribute('autocomplete') || '').toLowerCase()
const named = el => /\b(username|webauthn)\b/.test(hint(el))

function signInFields(inputs) {
  const all = inputs
    .filter(el => editable(el) && !cardField(el) && el.type !== 'search' && exposed(el))
    .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1))
  // Two forms are two ways to sign in. Offer one, first of all a password.
  const main = all.find(el => loginKind(el) === 'password') ?? all.find(loginKind)
  const usable = main ? all.filter(el => el.form === main.form) : all
  const secret = usable.filter(loginKind)
  const texts = usable.filter(el => !loginKind(el) && ['text', 'email', 'tel'].includes(el.type))
  let account = texts.find(named)
  if (!account && secret.length) {
    // The name stands right before the first password, usually in its form.
    const before = texts.filter(
      el => el.compareDocumentPosition(secret[0]) & Node.DOCUMENT_POSITION_FOLLOWING
    )
    account = loginKind(secret[0]) === 'password' ? before.at(-1) : null
  } else if (!account && texts.length < 3) {
    account = texts.find(el => /\bemail\b/.test(hint(el)) || accountName.test(el.name + ' ' + el.id))
  }
  const fields = []
  // A resize or a scroll can move a field out of view while the person fills
  // in the form on their device. Its ID stays good for as long as it exists.
  store.login ??= new Map()
  for (const el of usable) {
    const kind = loginKind(el) || (el === account ? 'username' : null)
    if (!kind) continue
    const boxes = store.login.get(fields.at(-1)?.id)
    // A code split over several boxes is one field for a person.
    if (kind === 'otp' && el.maxLength === 1 && boxes?.[0].maxLength === 1) {
      boxes.push(el)
      continue
    }
    if (fields.length === 6) break
    const id = identity(el)
    store.login.set(id, [el])
    const label = Array.from(el.labels ?? [], node => node.innerText).join(' ')
    fields.push({
      id,
      kind,
      type: el.type,
      name: el.name.slice(0, 64),
      htmlId: el.id.slice(0, 64),
      autocomplete: hint(el).slice(0, 64),
      label: maskCardNumbers(el.getAttribute('aria-label') || label || el.placeholder || '')
        .trim()
        .replace(/\s+/g, ' ')
        .slice(0, 80)
        .toWellFormed(),
    })
  }
  if (!fields.length) return null
  return {
    url: location.origin + location.pathname,
    // An address field alone is often a newsletter. Offer it, never insist.
    sure: secret.length > 0 || !!(account && named(account)),
    fields,
  }
}

async function login(q) {
  if (!privateInput) return { refused: 'protected' }
  const targets = q.values.map(({ id, text }) => ({ text, boxes: store.login?.get(id) }))
  const ready = el => el.isConnected && editable(el) && exposed(el)
  if (!targets.every(({ boxes }) => boxes?.every(ready))) return { refused: 'changed' }
  const write = (el, text) => {
    el.focus()
    if (activeElement() !== el) return false
    el.select()
    document.execCommand(text ? 'insertText' : 'delete', false, text)
    return true
  }
  for (const { text, boxes } of targets) {
    const [first] = boxes
    if (boxes.length === 1) {
      if (!write(first, text) || (text && !first.value)) return { refused: 'focus' }
    } else {
      // Most sites spread a pasted code over the boxes. Type it into the rest.
      if (!write(first, '')) return { refused: 'focus' }
      pasteText(first.editor, text)
      await settled()
      if (boxes.map(el => el.value).join('') !== text) {
        for (const [i, el] of boxes.entries()) {
          if (q.over?.() || !ready(el) || !write(el, text[i] ?? '')) return { refused: 'focus' }
          await nextTask()
        }
      }
    }
    // A form often enables its button only after its own handlers ran.
    await settled()
  }
  // What a person does after the last field. Firefox submits the form.
  if (q.submit) dispatchKey('Enter')
  return { filled: true }
}

// A form that names no address, or a script, stays with its own page.
function destination(form, button) {
  const named = button?.hasAttribute('formaction') ? button.getAttribute('formaction') : form?.getAttribute('action')
  if (!named?.trim()) return location.origin
  const url = window.URL.parse(named, document.baseURI)
  if (url?.protocol === 'javascript:') return location.origin
  return url?.protocol === 'https:' ? url.origin : null
}

// A form in view that surely signs in. A broker may fill this one in while no
// person looks, so the rules are stricter than above. Only the service asks for
// it. A tab on a person's own desktop runs the same scripts and never does.
function signInForm() {
  if (desktop || location.protocol !== 'https:') return null
  const shown = Array.from(utils.nodesFromRect(0, 0, 0, innerWidth, innerHeight, 0, false, true, false))
    .filter(node => node.localName === 'input')
  const trees = new Set(shown.map(el => el.getRootNode()))
  const inputs = [...trees].flatMap(tree => Array.from(tree.querySelectorAll('input')))
  // Most pages with fields end here.
  if (!inputs.some(el => loginKind(el) || named(el))) return null
  // A form in view counts as a whole. Without one only the fields in view do.
  const forms = new Set(shown.map(el => el.form))
  const near = el => (el.form ? forms.has(el.form) : shown.includes(el) || store.fill?.filled.has(el))
  // Sites hide traps for robots, and the fields of a later step, beside the page.
  const placed = inputs.filter(el => {
    if (!near(el)) return false
    const r = el.getBoundingClientRect()
    return r.width > 1 && r.height > 1 && r.right + scrollX > 0 && r.bottom + scrollY > 0
  })
  const found = placed.length ? signInFields(placed) : null
  if (!found?.sure) return null
  const { form } = store.login.get(found.fields[0].id)[0]
  if (inputs.some(el => el.form === form && (cardField(el) || /new-password/.test(hint(el))))) return null
  if (found.fields.filter(field => field.kind === 'password').length > 1) return null
  // The button that Enter presses.
  const button = form && Array.from(form.getRootNode().querySelectorAll(':default'))
    .find(el => el.form === form && /^(submit|image)$/.test(el.type))
  const target = destination(form, button)
  if (!target) return null
  const kinds = [...new Set(found.fields.map(field => field.kind))]
  return { origin: location.origin, target, fields: kinds, described: found.fields, button }
}
const reported = form => form && { rev: revision(), origin: form.origin, target: form.target, fields: form.fields }

// How often a filled form is looked at, how long a page may take to load before
// the typing, and how long it has to stay without a form. A password often
// follows a name only after a moment.
const LOOK = 50, LOADED = 2000, GONE = 500, NEXT = 3000

// What to do with the page now, or null while it is still at work.
function due(now) {
  if (now.refused) return 'end'
  if (now.stage === 'loading')
    return document.readyState === 'complete' || Date.now() - now.since > LOADED ? 'type' : null
  const form = signInForm()
  const same = form && String(form.fields) === String(now.fields)
  // A form at work often disables its fields.
  const busy = !form && [...now.filled.keys()].some(el => el.isConnected && exposed(el))
  if (now.stage === 'typed') {
    if (busy) return null
    if (same && !now.sent) {
      if (form.target !== now.target) now.refused = 'changed'
      return now.refused ? 'end' : form.button?.matches(':disabled') ? null : 'press'
    }
    // The site went on by itself, as many do after the last digit of a code.
    now.stage = 'sent'
  }
  if (form && !(same && form.target === now.target)) return 'end'
  if (form || busy || document.readyState !== 'complete') now.gone = 0
  else now.gone ||= Date.now()
  return now.gone && Date.now() - now.gone > (now.secret ? GONE : NEXT) ? 'end' : null
}

function rest(now) {
  now.timer?.cancel()
  now.timer = null
}
// Tell the parent process when it is time for the next step. The page may be
// busy until then, and Firefox has to serve other tabs.
function watch(now) {
  now.timer = Cc['@mozilla.org/timer;1'].createInstance(Ci.nsITimer)
  now.timer.initWithCallback(() => {
    privateInput = true
    try {
      if (!due(now)) return
    } finally {
      privateInput = false
    }
    rest(now)
    Services.cpmm.sendAsyncMessage('RemoteTabs:Filled', { rev: revision() })
  }, LOOK, Ci.nsITimer.TYPE_REPEATING_SLACK)
}

// Empty what was typed, also where the page has put it since. The page hears of
// it, because a script that remembers the value would bring it back. It can also
// stop everything with a question, so all fields are empty by then.
function emptyFields(now, name = true) {
  const emptied = []
  for (const el of new Set([...now.filled.keys(), ...everywhere('input,textarea')])) {
    const kind = now.filled.get(el) ?? Object.keys(now.values).find(key => el.value === now.values[key] ||
      (key === 'otp' && loginKind(el) === 'otp' && now.values.otp.includes(el.value)))
    if (!kind || !el.value || (kind === 'username' && !name)) continue
    el.value = ''
    el.editor?.clearUndoRedo()
    emptied.push(el)
  }
  for (const el of emptied) el.dispatchEvent(new window.Event('input', { bubbles: true, composed: true }))
}

// Runs after all handlers of the page, before Firefox sends the form.
function submitted(now, event) {
  const { target: form, submitter } = event
  if (![...now.filled.keys()].some(el => el.form === form)) return
  if (!event.defaultPrevented) {
    const method = submitter?.getAttribute('formmethod') ?? form.getAttribute('method')
    // Anything else goes into the address, which others see and the worker keeps.
    if (!/^(post|dialog)$/i.test(method)) now.refused = 'address'
    else if (destination(form, submitter) !== now.target) now.refused = 'changed'
    if (now.refused) return event.preventDefault()
  }
  now.sent = true
}

function forget(now) {
  window.removeEventListener('pagehide', now.leave, { mozSystemGroup: true })
  now.values = {}
  now.filled.clear()
  if (store.fill === now) store.fill = null
}

async function typeLogin(now, q) {
  Object.assign(now.values, q.values)
  now.target = q.target
  now.secret = !!(q.values.password || q.values.otp)
  const fits = () => {
    const form = store.fill === now && q.rev === revision() ? signInForm() : null
    return form?.origin === q.origin && form.target === q.target ? form : null
  }
  now.fields = fits()?.fields ?? []
  const kinds = now.fields.filter(kind => q.values[kind])
  if (!kinds.length) return { refused: 'changed' }
  for (const kind of kinds) {
    // The page had time to change since the last field.
    const { id } = fits()?.described.find(field => field.kind === kind) ?? {}
    if (!id) return { refused: 'changed' }
    for (const el of store.login.get(id)) now.filled.set(el, kind)
    now.last = store.login.get(id).at(-1)
    // The event stays inside a shadow root.
    now.last.getRootNode().addEventListener('submit', now.submitted, { capture: true, mozSystemGroup: true })
    const typed = await login({ values: [{ id, text: q.values[kind] }], over: () => store.fill !== now })
    if (typed.refused) return typed
  }
  now.stage = 'typed'
  return {}
}

// The steps of a fill. The service asks for each one, after it has checked who
// controls the tab.
async function fill(q) {
  if (q.step === 'look') return { form: reported(signInForm()) }
  let now = store.fill
  if (q.step === 'end') {
    if (!now) return { form: reported(signInForm()) }
    rest(now)
    const sent = now.stage === 'sent' && !now.refused
    const more = () => sent && q.more && signInForm()
    // The site sends the name along with the password that it asks for now.
    const kept = !!(now.values.username && more())
    emptyFields(now, !kept)
    await nextTask()
    emptyFields(now, !kept)
    if (kept) now.values = { username: now.values.username }
    else forget(now)
    return { form: reported(more() || null), kept, sent, refused: now.refused }
  }
  if (!now) {
    // A document that was there before the typing, or one that came after it.
    now = store.fill = { since: Date.now(), values: {}, filled: new Map(), secret: q.secret, stage: q.typed ? 'sent' : 'loading' }
    now.submitted = event => submitted(now, event)
    // Firefox can keep this document for a way back.
    now.leave = () => {
      rest(now)
      emptyFields(now)
      forget(now)
    }
    window.addEventListener('pagehide', now.leave, { mozSystemGroup: true })
  } else if (!q.typed && now.stage === 'sent') Object.assign(now, { stage: 'loading', since: Date.now(), sent: false, gone: 0 })
  rest(now)
  if (q.step === 'type') {
    const typed = await typeLogin(now, q)
    if (typed.refused) return typed
  }
  const next = due(now)
  if (next === 'press') {
    now.last.focus()
    if (activeElement() !== now.last) return { refused: 'focus' }
    now.stage = 'sent'
    dispatchKey('Enter')
  } else if (next) return { [next]: true }
  if (store.fill === now) watch(now)
  return {}
}
