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
  if (!named) return location.origin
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
  // Enter presses this button. Without one the only button in sight has to do.
  const buttons = form ? Array.from(form.getRootNode().querySelectorAll(':default,button,input[type=button]')) : []
  const own = type => buttons.filter(el => el.form === form && type.test(el.type))
  const submit = own(/^(submit|image)$/).find(el => el.matches(':default'))
  const plain = submit ? [] : own(/^button$/).filter(exposed)
  const target = destination(form, submit)
  if (!target) return null
  const kinds = [...new Set(found.fields.map(field => field.kind))]
  return { origin: location.origin, target, fields: kinds, described: found.fields, button: submit ?? (plain.length === 1 ? plain[0] : null) }
}
const reported = form => form && { rev: revision(), origin: form.origin, target: form.target, fields: form.fields }

// How often a filled form is looked at, how long a page may take to load before
// the typing, and how long it has to stay without a form. A password often
// follows a name only after a moment, and many pages show their form for a
// moment longer although the password was right.
const LOOK = 50, LOADED = 2000, GONE = 500, NEXT = 3000, AGAIN = 3000

// Whether this is still the form that was filled in. A page at work can lock the
// name alone.
const same = (now, form) => {
  const secrets = fields => String(fields?.filter(kind => kind !== 'username'))
  return secrets(form.fields) === secrets(now.fields)
}

// What to do with the page now, or null while it is still at work.
function due(now) {
  if (now.refused) return 'end'
  const loaded = document.readyState === 'complete'
  if (now.stage === 'loading') return loaded || Date.now() - now.since > LOADED ? 'type' : null
  const form = signInForm()
  // Or it disables all fields.
  const busy = form ? same(now, form) : [...now.filled.keys()].some(el => el.isConnected && exposed(el))
  if (now.stage === 'typed') {
    if (busy && !now.sent) {
      if (form && form.target !== now.target) now.refused = 'changed'
      return now.refused ? 'end' : form && !form.button?.matches(':disabled') ? 'press' : null
    }
    // The site went on by itself, as many do after the last digit of a code.
    now.stage = 'sent'
  }
  const again = now.kinds.includes('password') && form?.fields.includes('password')
  const shows = busy || (!loaded && (again || !form)) ? null : String(form?.fields ?? '')
  if (shows !== now.shows) Object.assign(now, { shows, since: Date.now() })
  if (shows === null) return null
  const wait = again ? AGAIN : form ? 0 : String(now.kinds) === 'username' ? NEXT : GONE
  return Date.now() - now.since >= wait ? 'end' : null
}

// Why a page that had all its time neither took the login nor asks for it again.
function failure(now, sent) {
  const next = due(now)
  if (now.refused) return now.refused
  const form = signInForm()
  if (now.stage === 'typed') return form?.button?.matches(':disabled') ? 'disabled' : 'unsent'
  if (next) return null
  if (!form || !same(now, form)) return 'unfinished'
  // Without a form element nobody can tell.
  return now.last.form && !sent ? 'unsent' : null
}

const tell = message => Services.cpmm.sendAsyncMessage('RemoteTabs:Filled', { rev: revision(), ...message })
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
    tell({ ready: true })
  }, LOOK, Ci.nsITimer.TYPE_REPEATING_SLACK)
}

// What of the login this field holds. The name can be the person's own data
// anywhere but in the field it was typed into.
function held(now, el) {
  const { password, otp } = now.values
  return now.filled.get(el) ?? (!el.value ? null
    : el.value === password ? 'password'
    : el.value === otp || (loginKind(el) === 'otp' && otp?.includes(el.value)) ? 'otp' : null)
}
// Empty what was typed, also where the page has put it since. The page hears of
// it, because a script that remembers the value would bring it back. It can also
// stop everything with a question, so all fields are empty by then.
function emptyFields(now, name = true) {
  const emptied = []
  for (const el of new Set([...now.filled.keys(), ...everywhere('input,textarea')])) {
    const kind = held(now, el)
    if (!kind || !el.value || (kind === 'username' && !name)) continue
    el.value = ''
    el.editor?.clearUndoRedo()
    emptied.push(el)
  }
  for (const el of emptied) el.dispatchEvent(new window.Event('input', { bubbles: true, composed: true }))
}

// A page often sends the login itself.
function submitted(now, event) {
  if (![...now.filled.keys()].some(el => el.form === event.target)) return
  now.sent = true
  tell({ sent: true })
}

function begin(q) {
  const now = store.fill = { filled: new Map(), values: {}, kinds: q.kinds, since: Date.now() }
  now.stage = q.typed ? 'sent' : 'loading'
  // Another document came before anything was sent.
  if (q.typed && !q.went) now.refused = 'unsent'
  now.submitted = event => submitted(now, event)
  // Firefox can keep this document for a way back.
  now.leave = () => {
    rest(now)
    emptyFields(now)
    forget(now)
  }
  window.addEventListener('pagehide', now.leave, { mozSystemGroup: true })
  return now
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
  const fits = () => {
    const form = store.fill === now && q.rev === revision() ? signInForm() : null
    return form?.origin === q.origin && form.target === q.target ? form : null
  }
  now.fields = fits()?.fields ?? []
  const kinds = now.kinds = now.fields.filter(kind => q.values[kind])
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
    if (!now) return { form: null, refused: q.late ? 'unfinished' : null }
    rest(now)
    const refused = now.refused ?? (q.late ? failure(now, q.sent) : null)
    const more = () => (refused || q.stopped ? null : signInForm())
    // The site sends the name along with the password that it asks for now.
    const kept = !!(now.values.username && more())
    emptyFields(now, !kept)
    await nextTask()
    emptyFields(now, !kept)
    if (kept) now.values = { username: now.values.username }
    else forget(now)
    return { form: reported(more()), kept, refused }
  }
  now ??= begin(q)
  // The next form in a document where the name is still in its field.
  if (!q.typed && now.stage === 'sent') Object.assign(now, { stage: 'loading', since: Date.now(), sent: false, shows: null })
  rest(now)
  if (q.step === 'type') {
    const typed = await typeLogin(now, q)
    if (typed.refused) return typed
  }
  const next = due(now)
  if (next === 'press') {
    // Enter sends nothing in a form with a plain button.
    const { button } = signInForm()
    const plain = button?.type === 'button'
    const el = plain ? button : now.last
    el.focus()
    if (activeElement() !== el) return { refused: 'focus' }
    now.stage = 'sent'
    tell({ pressed: true, sent: plain })
    dispatchKey('Enter')
  } else if (next) return { [next]: true }
  if (store.fill === now) watch(now)
  return {}
}
