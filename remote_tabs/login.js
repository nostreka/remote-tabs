// SPDX-License-Identifier: MPL-2.0
// Describe the sign-in fields in view, never their values. The person's device
// shows the same fields under the site's address, where a password manager
// recognizes them. Only private control asks for this.
const accountName = /user|login|e-?mail|phone|account|identifier/i
const hint = el => (el.getAttribute('autocomplete') || '').toLowerCase()

function signInFields(inputs) {
  const all = inputs
    .filter(el => editable(el) && !cardField(el) && el.type !== 'search' && exposed(el))
    .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1))
  // Two forms are two ways to sign in. Offer one, first of all a password.
  const main = all.find(el => loginKind(el) === 'password') ?? all.find(loginKind)
  const usable = main ? all.filter(el => el.form === main.form) : all
  const secret = usable.filter(loginKind)
  const texts = usable.filter(el => !loginKind(el) && ['text', 'email', 'tel'].includes(el.type))
  const named = el => /\b(username|webauthn)\b/.test(hint(el))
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
          if (!ready(el) || !write(el, text[i] ?? '')) return { refused: 'focus' }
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
