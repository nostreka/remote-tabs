// SPDX-License-Identifier: MPL-2.0
// The page stands still until somebody answers its alert, confirm, prompt or
// leave question. Watchers see the same card without the buttons.
import { t } from './lang.js'
import { $, view } from './surface.js'
import { interactive } from './transport.js'

const card = $('question'),
  text = $('answer')
let current, send

export function showQuestion(question, reply) {
  send = reply
  if (question?.id === current?.id) return
  const focused = card.contains(document.activeElement)
  current = question
  card.hidden = !question
  view.inert = !interactive || !!question
  if (!question) {
    if (focused) view.focus({ preventScroll: true })
    return
  }
  const { type, origin, message, value } = question
  const leaving = type === 'beforeunload'
  const host = origin && new URL(origin).host
  const kind = type === 'alert' ? t('Message', 'Wiadomość') : t('Question', 'Pytanie')
  const from = host ? t(' from ', ' z ') + host : t(' from this page', ' ze strony')
  $('asker').textContent = leaving ? t('Leave this page?', 'Opuścić tę stronę?') : kind + from
  $('asked').textContent = leaving ? t('Unsaved changes may be lost.', 'Niezapisane zmiany mogą zniknąć.') : message
  text.hidden = type !== 'prompt' || !interactive
  text.value = value || ''
  $('decline').textContent = leaving ? t('Stay', 'Zostań') : t('Cancel', 'Anuluj')
  $('decline').hidden = type === 'alert'
  $('accept').textContent = leaving ? t('Leave page', 'Opuść stronę') : 'OK'
  $('replies').hidden = !interactive
  $('waits').hidden = interactive
  if (interactive && document.hasFocus()) {
    const target = type === 'prompt' ? text : $('accept')
    target.focus({ preventScroll: true })
    if (type === 'prompt') text.select()
  }
}

function answer(accept) {
  if (!current || !interactive) return
  const { id, type } = current
  const reply = { op: 'dialog', id, accept, ...(type === 'prompt' && accept && { text: text.value }) }
  const deliver = send
  showQuestion(undefined, send)
  deliver(reply, accept && type === 'beforeunload')
}
$('accept').onclick = () => answer(true)
$('decline').onclick = () => answer(false)
card.onkeydown = e => {
  if (e.isComposing) return
  if (e.key === 'Escape') answer(false)
  else if (e.key === 'Enter' && e.target === text) answer(true)
  else return
  e.preventDefault()
}

// The page wanted to open a window by itself. It stays closed unless the
// person asks for it. Hiding the note lasts until the page tries again.
const note = $('blocked')
let refused = 0
export function showBlocked(count = 0, allow) {
  if (count === refused) return
  note.hidden = !interactive || count <= refused
  refused = count
  $('allow').onclick = () => {
    note.hidden = true
    allow()
  }
}
$('ignore').onclick = () => {
  note.hidden = true
}

// A restart of Browser brought the page back without everything it held.
const lost = $('lost')
let missing
export function showLost(what) {
  if (!what || what.since === missing) return
  missing = what.since
  const gone = {
    text: t('The text typed here is gone.', 'Wpisany tu tekst przepadł.'),
    private: t('Start the sign-in again.', 'Zacznij logowanie od nowa.'),
    page: t('Something open on it may be gone.', 'Coś, co było na niej otwarte, mogło przepaść.')
  }
  lost.querySelector('p').textContent =
    t('Browser was updated and this page loaded again. ', 'Przeglądarka się zaktualizowała i strona wczytała się od nowa. ') +
    (gone[what.what] ?? gone.page)
  $('noted').textContent = 'OK'
  lost.hidden = false
}
$('noted').onclick = () => {
  lost.hidden = true
}
