// SPDX-License-Identifier: MPL-2.0
import { t } from './lang.js'
import { $, view, place, Surface, H, W } from './surface.js'
import { picker } from './point.js'
import { Choices } from './choices.js'
import { Editor } from './editor.js'
import { Grab, touchAreas } from './grab.js'
import { KeptField } from './kept.js'
import { Finder, PageSelection, paintSelection, previewSelection } from './text.js'
import { showBlocked, showLost, showQuestion } from './question.js'
import { pageKey } from './rich.js'
import { isInput, Settle } from './settle.js'
import { acceptFiles, pageChanged, showPicker } from './uploads.js'
import { embedded, exchange, fastLink, handOver, interactive, left, replies, settles, signIn, simulatedRTT, updates } from './transport.js'

const sites = {
  wiki: t('https://en.wikipedia.org/wiki/Silesian_Beskids', 'https://pl.wikipedia.org/wiki/Beskid_%C5%9Al%C4%85ski'),
  onet: 'https://www.onet.pl/',
  mdn: 'https://developer.mozilla.org/en-US/docs/Web/CSS/Reference/Properties/position',
}
const addressPlaceholder = t('Enter web address', 'Wpisz adres strony')
const connecting = t('Connecting to Firefox…', 'Łączę z Firefoksem…')
const editing = t('Editing text', 'Edycja tekstu')
const errors = {
  request: t('Enter a valid public HTTPS address.', 'Podaj poprawny publiczny adres HTTPS.'),
  render: t('Firefox couldn’t show this page.', 'Firefox nie mógł pokazać tej strony.'),
  protected: t('This field isn’t available.', 'To pole jest niedostępne.'),
  privateCard: t('Turn on private sign-in to enter card details.', 'Włącz prywatne logowanie, żeby wpisać dane karty.'),
  moved: t('The target changed. Check it before clicking again.', 'Cel się zmienił. Sprawdź go przed ponownym kliknięciem.'),
  option: t('The list changed. Open it again.', 'Lista się zmieniła. Otwórz ją ponownie.'),
  focus: t('The field lost focus. Click it again.', 'Pole straciło fokus. Kliknij je ponownie.'),
  dialog: t('Answer the page’s question first.', 'Najpierw odpowiedz na pytanie strony.'),
  connection: t('Connection to the browser was lost.', 'Przerwano połączenie z przeglądarką.'),
  expired: t('The session expired. Open the page again.', 'Sesja wygasła. Otwórz stronę ponownie.'),
}
{
  const tip = (el, text) => {
    el.title = text
    el.setAttribute('aria-label', text)
  }
  document.querySelector('nav').setAttribute('aria-label', t('Remote browser', 'Zdalna przeglądarka'))
  tip($('back'), t('Back', 'Wstecz'))
  tip($('forward'), t('Forward', 'Dalej'))
  tip($('reload'), t('Reload', 'Odśwież'))
  $('url').setAttribute('aria-label', t('HTTPS address', 'Adres strony HTTPS'))
  $('url').placeholder = addressPlaceholder
  tip($('open'), t('Open', 'Otwórz'))
  $('lookup').setAttribute('aria-label', t('Find in page', 'Znajdź na stronie'))
  $('lookup').title = t('Find in page (⌘F or Ctrl+F)', 'Znajdź na stronie (⌘F lub Ctrl+F)')
  $('fit').title = t('The agent set a different page size. Fit to window', 'Agent ustawił inny rozmiar strony. Dopasuj ją do okna')
  $('fit').setAttribute('aria-label', t('Fit to window', 'Dopasuj do okna'))
  $('shortcuts').setAttribute('aria-label', t('Shortcuts', 'Skróty'))
  $('sample').textContent = t('Sample', 'Próba')
  $('sample').title = t('Test page with a list and a text field', 'Strona testowa z listą i polem tekstowym')
  $('lag').title = t('Add 60 ms each way', 'Dodaj po 60 ms w obie strony')
  view.setAttribute('aria-label', t('Remote Firefox tab', 'Zdalna karta Firefoksa'))
  $('projection').setAttribute('aria-label', t('Remote tab content', 'Treść zdalnej karty'))
  $('find').setAttribute('aria-label', t('Find in page', 'Wyszukiwanie w treści strony'))
  $('query').placeholder = t('Find in page', 'Znajdź w treści')
  $('query').setAttribute('aria-label', $('query').placeholder)
  $('prev').title = t('Previous (Shift+Enter)', 'Poprzedni (Shift+Enter)')
  $('prev').setAttribute('aria-label', t('Previous match', 'Poprzedni wynik'))
  $('next').title = t('Next (Enter)', 'Następny (Enter)')
  $('next').setAttribute('aria-label', t('Next match', 'Następny wynik'))
  $('dismiss').title = t('Close (Esc)', 'Zamknij (Esc)')
  $('dismiss').setAttribute('aria-label', t('Close find', 'Zamknij wyszukiwanie'))
  $('answer').setAttribute('aria-label', t('Answer', 'Odpowiedź'))
  $('decline').textContent = t('Cancel', 'Anuluj')
  $('waits').textContent = t('Whoever controls the tab answers this.', 'Odpowiada ten, kto steruje kartą.')
  $('blocked').querySelector('p').textContent = t('This page tried to open a new window.', 'Strona chciała sama otworzyć nowe okno.')
  $('ignore').textContent = t('Hide', 'Ukryj')
  $('allow').textContent = t('Open', 'Otwórz')
  $('upload').setAttribute('aria-label', t('Files for this page', 'Pliki dla strony'))
  $('sent').setAttribute('aria-label', t('Upload progress', 'Postęp przesyłania'))
  $('forget').textContent = t('Cancel', 'Anuluj')
  $('choose').textContent = t('Choose files', 'Wybierz pliki')
  $('message').textContent = connecting
  $('retry').textContent = t('Try again', 'Spróbuj ponownie')
  $('privacy').textContent = t('Test session · no sign-in or private data', 'Sesja testowa · bez logowania i danych prywatnych')
  $('meter').title = t('Response time and size of the last image update', 'Czas odpowiedzi i rozmiar ostatniej aktualizacji obrazu')
  tip($('up'), t('Scroll up', 'Przewiń w górę'))
  tip($('down'), t('Scroll down', 'Przewiń w dół'))
}
const surface = new Surface()
const settle = new Settle(unsettled, flush, () => editor.forfeit(), goOn)
const editor = new Editor(surface, enqueue, report, settle)
const selection = new PageSelection(editor, report)
const choices = new Choices(surface, enqueue, list => {
  // Firefox kept the focus on the control, so its keys work again at once.
  keyboard = focused = { id: list.id, space: true, list: true }
  highlight()
})
const finder = new Finder(surface, enqueue, report, activity)
// The page takes nothing else while it asks a question.
const fieldState = () =>
  down ? 'held' : empty ? 'empty' : valid() && $('question').hidden ? 'ready' : 'busy'
const kept = new KeptField(surface, fieldState, enqueue, report)
const id = $('url'),
  hint = $('hint')
const thread = document.body.hasAttribute('data-thread')
const projection = $('projection')
const now = () => performance.now()
const queue = []
const inflight = new Map()
let epoch = 0,
  working = false,
  doing = null, // The command from the queue that runs now.
  loading = false,
  background = false
let sceneURL,
  nextPage,
  keyboard = null,
  focused = null, // The page control that takes keys, highlighted or not.
  pointer = null,
  exact = null,
  down = null
let timer,
  due = Infinity,
  lastUser = now(),
  scrollStamp = 0,
  scrolled = {}, // The last scroll of the person.
  catchUpAt = 0,
  scrolling = false
let empty = false,
  needFrame = 0,
  checkAt = 0,
  idle = 0,
  hoverTimer,
  hovering = false,
  move = 0
let notice = '',
  warning = false,
  quiet = 0,
  failedStrips = new Map()
let lastWheel = null,
  reconnects = 0,
  frameErrors = 0,
  clearNotice
// A host that reports changes itself needs no polling.
let push = false,
  windows = false,
  menus = false,
  grabs = false,
  taps = false,
  listening = 0,
  hovered = null,
  resuming = false // Whether to go on in the last field.

if (embedded) picker(surface, report, () => {
  move++
  drop()
  pointer = exact = null
  hint.hidden = true
  editor.close()
  choices.close()
  selection.clear()
  askFrame()
})

// What the person did and Firefox has not answered yet. A navigation can take
// long to load. It only has to leave this view.
function unsettled() {
  const loads = doing?.leaves || ['go', 'back', 'forward', 'reload'].includes(doing?.op)
  const running = doing && isInput(doing) && !(loads && left.has(doing.command))
  return [...queue.filter(isInput), ...(running ? [doing] : []), ...(scrolling && valid() ? [scrolled] : [])]
}
function flush() {
  editor.flush()
  letGo()
}
// End a drag where the pointer is. A press alone is no click yet.
function letGo() {
  const start = down
  // Tab in the middle of a drag takes the pointer away.
  if (!start?.drag || (!start.grab && (start.touch || !pointer))) return interrupt()
  down = null
  hint.classList.remove('down')
  if (start.grab) {
    settle.during(start, finishGrab(start, pointer || start, start.grab.at))
  } else activate(start, pointer)
}
function clearQueue(reason) {
  for (const item of queue.splice(0)) settle.dropped(item, reason)
}

// The end of every gesture that does not come to its own end, whatever stops it.
function drop() {
  const start = down
  down = null
  hint.classList.remove('down')
  start?.grab?.cancel()
}

function selectText(params, target) {
  const draft = target?.rich ? editor.start(target) : null
  enqueue({ op: 'drag', ...params, gesture: selection.start(), draft })
}

function report(text = '', warn = false, duration = 3200) {
  notice = text
  warning = warn
  clearTimeout(clearNotice)
  if (text)
    clearNotice = setTimeout(() => {
      notice = ''
      status()
    }, duration)
  status()
}
function status() {
  const link = embedded && exact?.card ? errors.privateCard : exact?.url
  const show = notice && (warning || !link)
  $('status').textContent = show ? notice : link || ''
  $('status').classList.toggle('warn', !!(show && warning))
}
function activity() {
  if (now() - lastUser > 3500) schedule(0)
  lastUser = now()
}
function valid() {
  return !!surface.rev && !loading && (thread || !document.hidden)
}
// A held image belongs to a different position than the native scroller.
function canPoint() {
  return valid() && !surface.holding
}
// A snapshot ref belongs to a particular node. Keep it across idle repaints
// but disconnect it when the remote target, document or viewport changes.
let projected = ''
function project(scene) {
  if (!thread) return
  $('pages').hidden = !scene || scene.locked || scene.height <= H
  if (scene) {
    $('up').disabled = scene.y <= 0
    $('down').disabled = scene.y >= scene.height - H
  }
  const key = scene ? JSON.stringify([scene.rev, scene.y, scene.controls]) : ''
  if (key !== projected) {
    projected = key
    projection.replaceChildren()
    projection.hidden = !scene
    if (!scene) return
    projection.append(document.createElement('p'))
    for (const { id, x, v, name, link, field } of scene.controls || []) {
      const button = document.createElement('button')
      button.tabIndex = -1
      button.remoteId = id
      button.setAttribute('aria-label', field ? t('Edit: ', 'Edytuj: ') + name : name)
      if (link) button.setAttribute('role', 'link')
      button.style.left = x + 'px'
      button.style.top = scene.y + v + 'px'
      button.onclick = e => {
        if (e.detail) return // physical clicks use the surface handlers
        if (!button.isConnected || !valid() || scrolling || Math.abs(surface.y - scene.y) > 0.5)
          return
        activity()
        editor.close()
        selection.clear()
        move++
        drop()
        keyboard = focused = pointer = exact = null
        hint.hidden = true
        view.focus({ preventScroll: true })
        enqueue({ op: 'point', id, x, v, y: scene.y })
      }
      projection.append(button)
    }
  }
  if (scene && projection.firstChild.textContent !== scene.text)
    projection.firstChild.textContent = scene.text || ''
}
function displayURL(url) {
  if (sceneURL === url) return
  sceneURL = url
  if (document.activeElement !== id) id.value = sceneURL
  id.placeholder = url ? addressPlaceholder : t('Test page', 'Strona testowa')
  document.title = (url ? new URL(url).hostname : t('Sample', 'Próba')) + ' · Remote Tabs'
}
function stop(message) {
  project()
  ask()
  epoch++
  clearQueue('connection')
  if (down?.taken) settle.lose()
  kept.stop()
  surface.clear()
  editor.close()
  choices.close()
  finder.reset()
  selection.reset()
  $('lookup').disabled = true
  loading = false
  $('back').disabled = $('forward').disabled = $('reload').disabled = true
  drop()
  keyboard = focused = pointer = exact = null
  report('')
  delete document.body.dataset.ready
  $('splash').hidden = false
  $('progress').hidden = true
  $('retry').hidden = false
  $('message').textContent = message
  $('meter').textContent = ''
  $('engine').textContent = 'Firefox'
}
function navigate(q) {
  empty = false
  project()
  epoch++
  editor.close()
  choices.close()
  clearQueue('changed')
  kept.stop()
  drop()
  keyboard = focused = pointer = exact = null
  move++
  loading = true
  finder.reset()
  $('lookup').disabled = true
  selection.reset()
  hint.hidden = true
  failedStrips.clear()
  activity()
  $('retry').hidden = true
  $('progress').hidden = false
  if (!surface.rev) {
    $('splash').hidden = false
    $('message').textContent = connecting
  }
  if (q.url) id.value = q.url
  if (q.op === 'go' || q.op === 'sample' || q.op === 'attach') nextPage = q
  report(t('Opening page…', 'Otwieram stronę…'))
  id.blur()
  enqueue(q)
}

function append(list, q) {
  const previous = list.at(-1)
  // Rich text and held keys that wait for Firefox travel in one command.
  if (previous?.op === q.op && previous.id === q.id && previous.rev === q.rev) {
    if (q.op === 'insert' && q.length === undefined && !q.paste && !previous.paste) {
      if (previous.text.length + q.text.length <= 16000) {
        previous.text += q.text
        return
      }
    } else if (q.op === 'key' && q.count && previous.count && previous.key === q.key) {
      const count = previous.count + q.count
      if (!previous.shift === !q.shift && !previous.ctrl === !q.ctrl && count <= 100) {
        previous.count = count
        return
      }
    }
  }
  // Edits inside text that has not left this device can travel together.
  // Never merge across a paste, a focus change or an acknowledged edit.
  if (
    q.op === 'insert' &&
    q.length !== undefined &&
    !q.paste &&
    previous?.op === 'insert' &&
    !previous.paste &&
    previous.id === q.id &&
    previous.rev === q.rev &&
    previous.start <= q.start
  ) {
    const { start, end, length } = previous
    const points = [...previous.text]
    if (start + points.length >= q.end && length - end + start + points.length === q.length) {
      points.splice(q.start - start, q.end - q.start, q.text)
      previous.text = points.join('')
      if (!previous.text && start === end) list.pop()
      return
    }
  }
  if (['edit', 'wheel', 'sync'].includes(q.op) && previous?.op === q.op && previous.id === q.id) {
    if (previous.from !== undefined) q.from = previous.from
    list.pop()
  }
  list.push(q)
}
function enqueue(q) {
  if (!interactive && q.op !== 'attach') return
  append(queue, { ...q, rev: surface.rev, stamp: scrollStamp, shape: surface.shape })
  // It can have joined text that the person was already told about.
  if (queue.length) settle.told.delete(queue.at(-1))
  pump()
}
function cancelEdit(id) {
  if (!id) return // Tab from outside any field.
  if (editor.el?.remoteId === id && editor.el.confirmed) editor.close()
  while (queue[0]?.id === id && ['edit', 'paste', 'insert', 'key'].includes(queue[0].op))
    settle.dropped(queue.shift())
}
async function pump() {
  if (working) return
  working = true
  try {
    while (queue.length) {
      doing = queue.shift()
      const { draft, gesture, search, leaves, ...q } = doing
      if (q.op === 'sync' && q.scroll && !(await prepareJump(q))) continue
      if (search && down) {
        kept.answer(search)
        continue
      }
      if (q.op === 'point' && !q.id && !(await name(q))) continue
      const command = (doing.command = { ...q, ...surface.references, chain: push })
      const result = await perform(command, true, draft)
      settle.done(doing, command)
      editor.heard(command, replies.get(command))
      if (gesture) selection.finish(gesture, result, q.y)
      if (search) kept.answer(search, result)
    }
  } finally {
    working = false
    doing = null
    schedule(0)
  }
}
// A tap says only where it was. As for a mouse, Firefox first names what lies
// there, and the click counts only if that is still the target.
async function name(q) {
  const { x, v, y, rev, stamp, shape } = q
  const question = { op: 'hover', x, v, y, rev, stamp, shape }
  const hit = (await perform(question, true))?.hit
  if (hit && !hit.blocked) return (q.id = hit.id)
  const reply = replies.get(question)
  settle.dropped(doing, reply ? reply.refused : 'connection')
  if (hit) explain(hit)
}
// Find and keyboard jumps have a known destination. Gather the surrounding
// pixels in one network round trip, then move locally and let Gecko correct it.
async function prepareJump(q) {
  const gen = epoch
  const current = () => gen === epoch && q.stamp === scrollStamp && !queue.length
  if (!current() || !valid() || surface.scene.locked) return false
  const first = Math.floor(q.y / H) * H
  const margin = q.y - first >= H / 2 ? first + 2 * H : first - H
  const tops = [first, first + H, margin].filter(y => y >= 0 && y < surface.height)
  surface.destination = q.y
  try {
    await Promise.all(tops.filter(y => !surface.strips.has(y)).map(prefetch))
  } finally {
    surface.destination = null
  }
  if (!current()) return false
  if (tops.every(y => surface.strips.has(y))) {
    surface.jump(q.y)
    move++
    exact = lastWheel = null
    hint.hidden = true
    editor.position()
  }
  return true
}
function schedule(ms = 0) {
  const at = now() + ms
  if (due <= at) return
  clearTimeout(timer)
  due = at
  timer = setTimeout(
    () => {
      due = Infinity
      refresh()
    },
    Math.max(0, ms)
  )
}
// The host keeps these requests until the page paints. While one reply is on
// its way the other already waits for the next frame of an animation. Four
// keep a drag smooth. Without one they would only hold up what comes next.
function listen() {
  while (push && listening < (down?.taken ? 4 : 2) && valid() && surface.frame && !scrolling && !document.hidden) {
    listening++
    const q = { op: 'sync', wait: 8000, chain: true, y: surface.y, rev: surface.rev, stamp: scrollStamp }
    perform({ ...q, ...surface.references }, false).then(result => {
      listening--
      if (result === false) setTimeout(listen, 300)
      else listen()
    })
  }
}
// Show what an action changed.
function follow(ms) {
  if (push) listen()
  else askFrame(ms)
}
function askFrame(ms = 0) {
  needFrame = now() + ms
  schedule(ms)
}
function prefetch(top) {
  if (!interactive) return
  if (inflight.has(top)) return inflight.get(top)
  const q = { op: 'strip', rev: surface.rev, y: top, ...surface.stripReference(top) }
  if (
    !working &&
    scrolling &&
    surface.destination == null &&
    // On constrained links let the text arrive first. Still approach the
    // end of a feed so the site can extend it before the gesture finishes.
    (fastLink || surface.height - surface.y < 2 * H) &&
    Math.abs(surface.y - surface.scene.y) > H / 4
  ) {
    q.follow = surface.y
    q.frame = surface.frame
  }
  const request = perform(q, false).finally(() => {
    if (inflight.get(top) === request) inflight.delete(top)
    schedule()
  })
  inflight.set(top, request)
  return request
}
async function refresh() {
  if (!valid()) return
  // A background thread can receive explicit clicks and edits. Refresh the
  // result of that action without continuously polling or prefetching pages.
  if (!needFrame && !scrolling && (document.hidden || (!embedded && now() - lastUser > 45000))) return
  // Local decodes need not wait for Gecko or the current network response.
  if (scrolling) {
    for (const top of surface.wanted(true)) {
      if (surface.archive.has(top) && !inflight.has(top)) prefetch(top)
    }
  }
  const y = surface.y,
    t = now()
  let q
  const settled = scrolling && t - quiet >= 52
  // Once motion outruns the cache, ask for a complete viewport instead
  // of queuing strips the gesture will have passed before they arrive.
  // Keep updating during a long fling even if it never pauses.
  const behind = scrolling && surface.holding
  if (behind && !settled && t < catchUpAt) {
    schedule(Math.min(catchUpAt - t, 55 - (t - quiet)))
    return
  }
  if ((working || background) && (!scrolling || settled || behind)) return
  // Overlap network waits, with one extra request during a fast fling.
  // The host still processes only one capture at a time.
  const needed = !interactive || document.hidden ? [] : surface
    .wanted(scrolling)
    .filter(top => !inflight.has(top) && (failedStrips.get(top) || 0) < t)
  // A page can already be interactive while fonts and images are arriving.
  // Reserve the next capture for it before fetching a second unseen strip.
  const loadingPage = surface.scene?.loading || surface.scene?.reset
  // Repairs already have a usable image. Do not queue a second one
  // behind the first, where it could hold up the next gesture.
  const overlap = scrolling || ($('delay').checked && !loadingPage && !surface.strips.has(needed[0]))
  const slots = (scrolling && surface.speed > 3 ? 3 : overlap ? 2 : 1) - inflight.size
  if (settled || behind || (!scrolling && ((needFrame && t >= needFrame) || t >= checkAt))) {
    q = { op: 'sync', scroll: scrolling, force: !!needFrame }
    catchUpAt = t + 240
    needFrame = 0
  } else if (needed.length && slots > 0) {
    for (const top of needed.slice(0, slots)) prefetch(top)
    if (!scrolling) schedule(checkAt - t)
    return
  } else {
    schedule(scrolling ? 55 - (t - quiet) : Math.min(checkAt - t, needFrame ? needFrame - t : Infinity))
    return
  }
  background = true
  try {
    await perform({ y, rev: surface.rev, stamp: scrollStamp, chain: push && !q.force, ...surface.references, ...q }, false)
  } finally {
    background = false
    schedule(0)
  }
}

function ask(question) {
  if (question) {
    editor.close()
    choices.close()
  }
  // Leaving loads another page. Anything else continues on this one.
  showQuestion(question, (reply, leaves) => (leaves ? navigate({ ...reply, leaves }) : enqueue(reply)))
}

// The application opens the sign-in page. This view only passes on what the
// remote page shows and asks for. It never sees the values or the answer.
const wanted = { login: null, passkey: null }
let told = null
function tellSignIn(r) {
  if (r.boxes) wanted.login = r.login ? { rev: r.rev, ...r.login } : null
  else if (!told) return // Nothing is known before the first full view.
  wanted.passkey = r.passkey ?? null
  const text = JSON.stringify(wanted)
  if (text === told) return
  told = text
  signIn(wanted)
}

// The page takes the size of the view that controls it. A person who drags a
// window edge gets the old picture scaled until the window rests.
let resizing, asked
function resized() {
  const { room } = surface
  // An on-screen keyboard only covers the page.
  const keyboard = editor.el && room.width === asked?.width && room.height < asked.height &&
    matchMedia('(pointer: coarse)').matches
  $('fit').hidden = !interactive || !surface.pinned || !surface.scene || same(room, { width: W, height: H })
  if (!interactive || surface.shape === undefined || surface.pinned || keyboard || same(room, asked)) return
  clearTimeout(resizing)
  resizing = setTimeout(() => {
    // A question, a list or a file picker stays as it is until the person is done.
    const busy = !$('question').hidden || !$('upload').hidden || choices.box
    if (!valid() || down || busy) return resized()
    enqueue({ op: 'attach' })
  }, 150)
}
const same = (a, b) =>
  a.width === b?.width && a.height === b.height && (b.density === undefined || a.density === b.density)
window.addEventListener('resize', resized)
$('fit').onclick = () => enqueue({ op: 'attach', fit: true })

async function perform(q, foreground, draft) {
  const gen = epoch
  // Skip obsolete work in the queue. Keep strips already on the wire for
  // a quick reversal, even if the gesture has moved past them.
  const current = phase =>
    gen === epoch && (phase !== 'send' || q.op !== 'strip' || surface.priority().includes(q.y))
  let response
  try {
    if (q.op === 'strip' && (await surface.recall(q.y))) return
    const lag = $('delay').checked
    if (q.op === 'attach') q.room = asked = surface.room
    response = await exchange(q, lag, current)
    if (!response) return
    const { r, images, parts, ms, bytes } = response
    if (q.op === 'attach' || r.reset) reconnects = 0
    if (q.op !== 'strip') {
      ask(r.dialog)
      showPicker(r.picker)
      showBlocked(r.blocked, () => enqueue({ op: 'popups' }))
      showLost(r.lost)
      if (signIn) tellSignIn(r)
    }
    if (r.empty || r.unsized) asked = undefined
    if (embedded && r.empty) {
      loading = false
      $('progress').hidden = true
      $('message').textContent = interactive
        ? t('Enter an HTTPS address above.', 'Wpisz adres HTTPS w pasku powyżej.')
        : t('Waiting for a page to open.', 'Karta czeka na otwarcie strony.')
      report('')
      // The agent may have navigated while the empty reply was in flight.
      empty = true
      if (needFrame && !document.hidden) wake()
      return
    }
    // A resize keeps the document, the open editor and everything typed in it.
    const reshaped = r.reset && !loading && r.rev === surface.rev && r.shape !== surface.shape
    if (reshaped) {
      inflight.clear()
      failedStrips.clear()
      scrolling = false
      // Points of the old size mean something else on the new page.
      drop()
      exact = lastWheel = null
      selection.reset()
      move++
    } else if (r.shape !== surface.shape && !r.reset) {
      // Pixels from before the resize fit nothing any more.
      if (q.op === 'strip') return
      delete r.frame
    }
    if (r.reset && !reshaped) {
      if (!loading && r.frame <= surface.frame) return
      pageChanged()
      epoch++
      inflight.clear()
      clearQueue('changed')
      loading = scrolling = false
      push = r.push === true
      windows = r.windows === true
      menus = r.menus === true
      grabs = r.grabs === true
      taps = r.taps === true
      needFrame = 0
      idle = 0
      editor.close()
      choices.close()
      finder.reset()
      selection.reset()
      $('lookup').disabled = !interactive
      move++
      drop()
      keyboard = focused = pointer = exact = null
      hint.hidden = true
      view.style.cursor = 'default'
      failedStrips.clear()
      frameErrors = 0
      nextPage = thread ? { op: 'attach' } : r.url ? { op: 'go', url: r.url } : { op: 'sample' }
      displayURL(r.url)
      id.value = r.url
      id.placeholder = r.url ? addressPlaceholder : t('Test page', 'Strona testowa')
      const platform = r.platform === 'linux' ? 'Linux' : r.platform
      $('engine').textContent = 'Firefox ' + r.version + ' · ' + platform
      $('splash').hidden = true
      $('progress').hidden = true
      $('reload').disabled = false
      document.body.dataset.ready = 'true'
      if (!embedded) view.focus({ preventScroll: true })
      report('')
      activity()
    }
    if (q.op === 'reveal' && !r.found) return
    if (!r.reset && r.rev !== surface.rev) return
    // A quick reversal can land on the same frame Firefox already confirmed.
    // Finish this gesture even when the host has no pixels to send.
    if (r.unchanged && q.scroll && q.stamp === scrollStamp && q.frame === surface.frame) {
      scrolling = false
      project(surface.scene)
      if (pointer) hoverSoon(35)
    }
    if (q.op === 'strip' && !r.reset) {
      // Predict the next uncached delivery, even if Firefox had already
      // prepared this one or the user toggled the simulated delay in flight.
      if (!r.base && !scrolling) surface.delivery = ms + (r.preparedMs || 0) - (lag ? simulatedRTT : 0)
      surface.draw(q, r, images, parts)
      return
    }
    if (r.frame && (r.reset || r.frame > surface.frame)) {
      const resize = r.height !== surface.height
      if (!surface.draw(q, r, images, parts)) {
        askFrame()
        if (!draft?.rich) return
      }
      if (r.reset) resized()
      if (r.reset && !reshaped && q.op !== 'reveal') kept.restart()
      if (resize && !r.reset || reshaped) finder.reflow()
      if (!down && selection.current?.text) paintSelection()
      if (r.reset || (q.stamp === scrollStamp && (!scrolling || q.scroll || foreground))) {
        scrolling = false
        if (Math.abs(r.y - surface.y) > 0.5 || r.reset) surface.jump(r.y)
      }
      if (!r.reset) displayURL(r.url)
      if (images.length) {
        $('meter').textContent =
          Math.round(ms) +
          ' ms · ' +
          (bytes >= 1000000
            ? (bytes / 1000000).toFixed(2) + ' MB'
            : Math.max(1, Math.round(bytes / 1000)) + ' kB')
      }
      if (r.back !== undefined) {
        $('back').disabled = !r.back
        $('forward').disabled = !r.forward
      }
      if (r.field && r.field.id === editor.el?.remoteId) {
        editor.el.field = { ...editor.el.field, ...r.field }
        editor.el.origin = r.y
      }
      if (pointer && !scrolling && !down) {
        exact = r.pointer?.x === pointer.x && r.pointer?.v === pointer.v ? r.pointer : null
      }
      const rich = editor.el?.confirmed && editor.el.rich
      if (rich && r.rich?.id === editor.el.remoteId) {
        rich.update(r.rich, !queue.some(a => a.id === r.rich.id), r.y)
      } else if (rich) editor.close()
      if (resuming && (q.force || r.reset)) resume(r)
      editor.position()
      choices.position()
      kept.follow(q.op)
      frameErrors = 0
      if (!scrolling) {
        project(r)
        highlight()
        touchAreas(grabs ? r : {})
        if (q.scroll && pointer) hoverSoon(35)
      }
    }
    const canFocus =
      !editor.el &&
      document.activeElement === view &&
      !queue.some(a => a.op === 'point' || a.key === 'Tab')
    if (r.choices && canFocus) choices.open(r.choices)
    if (['point', 'key'].includes(q.op)) focused = r.tabstop || null
    const rich = draft?.rich || (r.rich && canFocus && ['point', 'drag', 'key'].includes(q.op))
    if (rich && !r.rich) {
      if (editor.el === draft) editor.close()
    } else if (rich) {
      const el = draft || editor.start({ ...r.rich, rich: true })
      const commands = []
      for (const action of el.rich.confirm(r.rich))
        append(commands, { ...action, rev: q.rev, stamp: q.stamp })
      queue.unshift(...commands)
      if (editor.el === el) report(editing)
    }
    if (q.op === 'point') {
      if (draft && !draft.rich) {
        if (
          r.focus?.id === q.id &&
          r.focus.multi === (draft.tagName === 'TEXTAREA') &&
          (r.focus.login || null) === (draft.field.login || null)
        ) {
          // Send the text before any later click can transfer remote focus.
          const commands = []
          for (const action of editor.confirm(draft, r.focus))
            append(commands, { ...action, rev: q.rev, stamp: q.stamp })
          queue.unshift(...commands)
          if (editor.el === draft) report(editing)
        } else if (editor.el === draft) {
          editor.close()
          report(errors.focus, true)
        }
      } else if (r.focus && canFocus && (!thread || r.focus.id === q.id)) {
        editor.open(r.focus)
      }
      if (!r.frame) follow(60)
    } else if (q.op === 'key' && (q.key === 'ArrowDown' || q.key === 'ArrowUp')) {
      if (r.focus?.id === q.id && !queue.some(a => a.id === q.id)) editor.update(q.id, r.focus)
      if (!r.frame) follow()
      if (r.tabstop && canFocus) {
        keyboard = r.tabstop
        highlight()
      }
    } else if (q.op === 'key' && canFocus && !r.reset) {
      if (r.exited) (q.shift ? $(thread ? 'lookup' : 'delay') : id).focus()
      else if (r.focus && q.key === 'Tab') editor.open(r.focus)
      else if (r.tabstop && q.key !== 'Enter' && q.key !== ' ') {
        keyboard = r.tabstop
        highlight()
      }
    } else if (q.op === 'insert') {
      editor.advance(q.id, r)
      if (r.changed) cancelEdit(q.id)
      if (!r.frame) follow(q.paste ? 0 : 85)
    } else if (q.op === 'edit' || q.op === 'paste') {
      if (q.op === 'paste') editor.pasted(q, r, queue)
      follow(q.op === 'paste' ? 0 : 85)
    } else if (q.op === 'drag') {
      follow()
      return r
    } else if (q.op === 'wheel' && !queue.some(it => it.op === 'wheel')) lastWheel = null
    if (push) {
      checkAt = Infinity
      listen()
    } else if (r.frame || q.op === 'sync') {
      idle = r.unchanged || !images.length ? Math.min(idle + 1, 5) : 0
      const wait = r.reset ? 65 : surface.scene?.loading ? 95 : [160, 300, 650, 1300, 2600, 4200][idle]
      checkAt = now() + Math.max(wait, now() - lastUser > 4500 ? 1400 : 0)
    }
    if (['point', 'key', 'insert'].includes(q.op)) {
      if (!push) checkAt = Math.min(checkAt, now() + 90)
      if (thread && document.hidden && !r.reset) askFrame(90)
      if (!r.reset && pointer && !editor.el) hoverSoon()
    }
    if (q.op === 'reveal' || q.op === 'hover') return r
  } catch (e) {
    if (!current()) return
    const reason = e.message
    if (['edit', 'paste', 'insert', 'key'].includes(q.op)) cancelEdit(q.id)
    const disconnected = ['expired', 'connection', 'updating'].includes(reason) || e.name === 'TimeoutError'
    if (embedded && disconnected) {
      // The interrupted command may already have run. Only read the live tab.
      nextPage = { op: 'attach' }
      stop(errors.connection)
      if (reconnects < 5) {
        $('message').textContent = t('Reconnecting to Firefox…', 'Wznawiam połączenie z Firefoksem…')
        const stopped = epoch
        setTimeout(() => {
          if (stopped === epoch) navigate(nextPage)
        }, 300 * 2 ** reconnects++)
      }
    } else if (disconnected || loading) {
      stop(errors[reason] || errors.connection)
    } else if (q.op === 'strip') {
      failedStrips.set(q.y, now() + 2500)
    } else if (
      ['changed', 'stale'].includes(reason) ||
      (reason === 'moved' && (!foreground || q.op === 'sync'))
    ) {
      if (thread && foreground && q.op === 'point') {
        project()
        if (draft && editor.el === draft) editor.close()
        report(errors.moved, true)
      }
      exact = null
      if (++frameErrors <= 4) askFrame(65)
      else {
        scrolling = false
        checkAt = now() + 1000
      }
    } else if (!foreground) {
      if (++frameErrors > 4) stop(errors[reason] || errors.render)
      else {
        // The host may already count on the frame that failed here. Only a
        // forced sync builds on the last one this view has.
        if (push) askFrame(360)
        else checkAt = now() + 360
        scrolling = false
      }
    } else {
      if (draft && editor.el === draft) editor.close()
      exact = null
      report(errors[reason] || errors.render, true)
      askFrame(20)
      if (reason === 'moved') {
        project()
        hoverSoon()
      }
    }
    return false
  } finally {
    for (const img of response?.images || []) img.close()
    response?.release()
  }
}

function aim() {
  if (!pointer || surface.holding) return null
  const predicted = surface.target(pointer.x, pointer.v)
  if (!exact) return predicted
  if (exact.blocked || !exact.active) return null
  if (exact.id === predicted?.id) return predicted
  const [x, y, w, h] = exact.box || [pointer.x - 3, pointer.v - 3, 6, 6]
  const { id, field, multi, login, rich } = exact
  return { x, y, w, h, id, field, multi, login, rich }
}
function highlight() {
  if (down?.taken) {
    view.style.cursor = down.cursor
    return
  }
  let b = aim()
  if (keyboard) {
    const box = surface.scene?.boxes.find(entry => entry[0] === keyboard.id)
    if (box && surface.scene.y === surface.y) {
      const [, x, y, w, h] = box
      b = { id: keyboard.id, x, y, w, h }
    } else keyboard = null
  }
  const cursor = b ? (b.field || b.rich ? 'text' : 'pointer') : exact?.cursor === 'text' ? 'text' : 'default'
  view.style.cursor = keyboard ? 'default' : cursor
  hint.hidden = !b || !!down?.drag || editor.el?.remoteId === b?.id
  if (!hint.hidden) place(hint, b.x, b.y + surface.y, b.w, b.h)
  status()
}
function hoverSoon(ms = 45) {
  clearTimeout(hoverTimer)
  hoverTimer = setTimeout(hover, ms)
}
async function hover() {
  if (!canPoint() || !pointer || down || scrolling) return
  if (hovering || working) {
    hoverSoon(push ? 10 : 50)
    return
  }
  const tick = move,
    gen = epoch
  const current = () => tick === move && gen === epoch && !down && !scrolling
  hovering = true
  try {
    const reply = await exchange(
      { op: 'hover', rev: surface.rev, y: surface.y, ...pointer },
      $('delay').checked,
      current
    )
    if (!reply) return
    exact = reply.r.hit
    highlight()
    if (push) return listen()
    checkAt = Math.min(checkAt, now() + 65)
    schedule(65)
  } catch (e) {
    if (current() && ['changed', 'moved', 'stale'].includes(e.message)) askFrame()
  } finally {
    hovering = false
  }
}
function track(e) {
  const next = surface.location(e)
  if (pointer && pointer.x === next.x && pointer.v === next.v) return
  move++
  keyboard = null
  pointer = next
  exact = null
  highlight()
  // Entering a control shows at once. Only movement within one can wait.
  const id = aim()?.id
  hoverSoon(push && id !== hovered ? 0 : undefined)
  hovered = id
}
// Press the button in the page once the pointer really moves. The page takes
// the drag, or it selects text as in any browser.
function startGrab(start) {
  start.drag = hint.hidden = true
  touched = false // The click after a drag is no tap.
  const holds = () => down === start && valid()
  const show = r => {
    if (r.rects && holds() && start.y === surface.y) paintSelection(r.rects, start.y)
  }
  const lost = () => {
    if (down !== start) return
    if (start.taken) settle.lose()
    interrupt()
  }
  start.grab = new Grab(surface.rev, start, pointer, show, lost)
  start.grab.answer.then(r => {
    if (!holds()) return
    if (r.taken) {
      start.taken = true
      start.cursor = { auto: 'default', grab: 'grabbing' }[r.cursor] || r.cursor
      highlight()
      listen()
    } else if (start.touch) drop()
    else {
      view.style.cursor = 'text'
      show(r)
    }
  }).catch(e => {
    // The host between this screen and the worker can be older than both.
    if (e.message === 'request') {
      grabs = false
      touchAreas({})
      if (down === start && !start.touch) {
        start.grab = null
        return previewTo(start)
      }
    }
    if (settle.missed({ op: 'grab' }, e.message)) settle.lose()
    if (e.message === 'dialog') report(errors.dialog, true)
    if (down === start) drop()
  })
}
function previewTo(start) {
  view.style.cursor = 'text'
  previewSelection(surface, start, pointer, () => start === down && start.y === surface.y && valid())
}
async function finishGrab(start, end, at) {
  const gesture = selection.start()
  const result = start.grab.end(at).catch(() => null)
  const answer = await start.grab.answer.catch(e => e)
  if (answer.message === 'request') {
    const { x, v, y } = start
    if (!start.touch) enqueue({ op: 'drag', x, v, y, endX: end.x, endY: end.v, gesture, draft: null })
    return
  }
  const r = await result
  if (!r && answer.taken) settle.lose(start)
  selection.finish(gesture, r, start.y, answer.taken)
  if (!r) return paintSelection()
  if (down || !valid()) return
  focused = r.tabstop || null
  if (!editor.el && document.activeElement === view) {
    if (r.rich) editor.start({ ...r.rich, rich: true }).rich.confirm(r.rich)
    else if (r.focus) editor.open(r.focus)
  }
  hoverSoon(0)
}
// A finger that moves the other way scrolls. It must not touch the slider on
// which it happened to start.
function begins({ x, v, touch }, to) {
  const dx = Math.abs(to.x - x),
    dv = Math.abs(to.v - v)
  if (touch === 'pan-y') return dx > 10 && dx > dv
  if (touch === 'pan-x') return dv > 10 && dv > dx
  return Math.hypot(dx, dv) > (touch ? 10 : 5)
}
// One pointer owns a gesture from its press to its end.
const mine = e => down?.by === e.pointerId
view.addEventListener('pointermove', e => {
  if (!canPoint() || e.target === editor.el || (down && !mine(e))) return
  activity()
  if (down?.grab) {
    pointer = surface.location(e)
    // The button can go up where this window does not see it.
    if (e.buttons & 1) down.grab.move(surface.location(e, true))
    else lift(e)
    return
  }
  track(e)
  if (down && begins(down, pointer)) {
    kept.dragged()
    // The local editor of a field, or the one Firefox shows, selects by itself.
    if (grabs && !down.drag && !down.target?.field && !down.target?.rich) return startGrab(down)
    down.drag = true
    hint.hidden = true
    view.style.cursor = 'text'
    if (!down.target?.field) previewTo(down)
  }
})
view.addEventListener('pointerleave', () => {
  if (down) return
  move++
  pointer = exact = null
  highlight()
  if (valid() && !working && !editor.el) {
    const tick = move
    exchange({ op: 'leave', rev: surface.rev }, $('delay').checked, () => move === tick)
      .then(() => {
        if (move === tick) {
          checkAt = now()
          schedule()
        }
      })
      .catch(() => {})
  }
})
// A middle click, or a click with the shortcut key of this computer, opens a
// link in another tab. An older worker cannot do that and would follow the link
// in this one.
const mac = /Mac/.test(navigator.platform)
const elsewhere = e => e.button === 1 || (e.button === 0 && (mac ? e.metaKey : e.ctrlKey))
view.addEventListener('pointerdown', e => {
  if (down) {
    // A second finger or a palm. Two fingers do not zoom a page yet.
    if (!mine(e) && view.hasPointerCapture(down.by)) return
    drop()
  }
  if (elsewhere(e) && canPoint() && e.pointerType !== 'touch' && e.target !== editor.el) {
    activity()
    e.preventDefault()
    track(e)
    const id = aim()?.id || exact?.id
    if (!windows) report(t('This browser can’t open links in new tabs yet.', 'Ta przeglądarka nie otwiera jeszcze linków w nowych kartach.'), true)
    else if (id) enqueue({ op: 'point', button: 'middle', x: pointer.x, v: pointer.v, y: surface.y, id })
    return
  }
  if (e.button !== 0 || !canPoint() || e.target === editor.el) return
  if (e.pointerType === 'touch') {
    // Everywhere else a finger scrolls. A tap arrives as a click.
    const touch = e.target.style.touchAction
    if (!touch) return
    track(e)
    view.setPointerCapture(e.pointerId)
    down = { ...pointer, y: surface.y, touch, by: e.pointerId }
    return
  }
  activity()
  e.preventDefault()
  editor.flush()
  editor.close()
  keyboard = focused = null
  selection.clear()
  view.focus({ preventScroll: true })
  view.setPointerCapture(e.pointerId)
  track(e)
  const target = aim()
  if (e.target.remoteId && e.target.remoteId !== target?.id) {
    report(errors.moved, true)
    askFrame()
    return
  }
  down = { ...pointer, target, id: target?.id || exact?.id, y: surface.y, by: e.pointerId }
  move++
  hint.classList.add('down')
})
function interrupt() {
  if (!down) return
  drop()
  selection.clear()
}
view.addEventListener('pointercancel', e => mine(e) && interrupt())
// After an ordinary release there is nothing left to interrupt. A finger first
// belongs to the area it touched.
// An application that settles takes the focus away before it asks.
const leave = () => (settles ? letGo() : interrupt())
view.addEventListener('lostpointercapture', e => e.target === view && mine(e) && leave())
window.addEventListener('blur', leave)
// After a failed answer the application makes this frame usable again and gives
// it the focus, but the focus inside is gone. No event says when. An inert frame
// keeps no focus, so wait until this view holds it. Then ask Firefox whether it
// still is in the person's field. After a minute they have to tap it.
function goOn(until = now() + 60000) {
  if (!settle.failed || !editor.last || now() > until) return
  const { activeElement } = document
  if (document.hasFocus() && activeElement === view) {
    settle.failed = false
    resuming = true
    if (valid()) askFrame()
    return
  }
  if (document.hasFocus() && activeElement === document.body) view.focus({ preventScroll: true })
  setTimeout(goOn, 100, until)
}
function resume(r) {
  resuming = false
  if (document.activeElement === view) editor.resume(r)
}
// Whatever the person does first wins.
document.addEventListener('keydown', () => (resuming = settle.failed = false), true)
document.addEventListener('pointerdown', e => {
  resuming = settle.failed = false
  if (e.target !== editor.el) editor.last = null
}, true)
function activate(start, end) {
  if (!canPoint() || Math.abs(start.y - surface.y) > 0.5) {
    paintSelection()
    return
  }
  const { x, v, y, id, target } = start
  if (start.drag) {
    selectText({ x, v, y, endX: end.x, endY: end.v }, target)
  } else if (id) {
    const draft = target?.field || target?.rich ? editor.start(target) : null
    enqueue({ op: 'point', x, v, y, id, draft })
  } else {
    if (exact?.blocked) explain(exact)
    hoverSoon(0)
  }
}
// Say why nobody can click here.
function explain({ card, login }) {
  if (card && embedded) return report(errors.privateCard, true)
  const signIn = t('Use private sign-in to enter a password or code.', 'Użyj prywatnego logowania, żeby wpisać hasło lub kod.')
  report(login && embedded ? signIn : errors.protected, true)
}
function lift(e) {
  const start = down
  down = null
  hint.classList.remove('down')
  if (start.grab) {
    settle.during(start, finishGrab(start, surface.location(e), surface.location(e, true)))
  } else if (!start.touch) activate(start, surface.location(e))
}
view.addEventListener('pointerup', e => {
  if (mine(e) && e.button === 0) lift(e)
})
// Whether the last press was a finger. WebKit on iOS calls the click of a tap a mouse's.
let touched = false
// The second finger of a gesture and a finger that stops a scroll tap nothing.
view.addEventListener('pointerdown', e => {
  touched = e.pointerType === 'touch' && e.isPrimary && now() - quiet > 100
}, true)
view.addEventListener('click', e => {
  if (!canPoint() || !touched || down || e.target === editor.el) return
  track(e)
  const target = aim()
  if (!target && !taps) return
  // A tap elsewhere ends the typing, like the press of a mouse. Otherwise the
  // next tap on that field would stay in this screen and never reach Firefox.
  if (!target?.field && !target?.rich) {
    editor.flush()
    editor.close()
    view.focus({ preventScroll: true })
  }
  if (target) activate({ ...pointer, target, id: target.id, y: surface.y }, pointer)
  else enqueue({ op: 'point', ...pointer, y: surface.y })
})
// Ask Firefox what is under the pointer. A page with a menu of its own shows
// that one. The menu here belongs to this screen, and so does its clipboard.
view.addEventListener('contextmenu', async e => {
  if (e.target === editor.el) return // A local field keeps the menu of this browser.
  e.preventDefault()
  if (!menus || !canPoint() || e.pointerType === 'touch') return
  activity()
  track(e)
  drop()
  const spot = { x: pointer.x, v: pointer.v, y: surface.y }
  const gen = epoch,
    tick = ++move
  const current = () => gen === epoch && tick === move && valid()
  try {
    const reply = await exchange({ op: 'menu', rev: surface.rev, ...spot }, $('delay').checked, current)
    if (!reply) return
    follow(60)
    if (reply.r.menu) openMenu(reply.r.menu, spot)
  } catch (error) {
    // The host between this screen and the worker can be older than both.
    if (error.message === 'request') menus = false
    else if (current()) report(errors[error.message] || errors.moved, true)
  }
})
function openMenu({ id, link, image }, spot) {
  const text = selection.current?.text
  const copy = (value, done) => async () => {
    try {
      await navigator.clipboard.writeText(value)
      report(done)
    } catch {
      report(t('Couldn’t copy. Try again.', 'Nie udało się skopiować. Spróbuj ponownie.'), true)
    }
  }
  const save = async () => {
    try {
      const reply = await exchange({ op: 'image', rev: surface.rev, ...spot, image: image.id }, $('delay').checked, valid)
      if (reply) handOver({ type: 'save', name: reply.r.image.name, kind: reply.r.image.type }, reply.file)
    } catch {
      report(t('Couldn’t save the image.', 'Nie udało się zapisać obrazu.'), true)
    }
  }
  const runs = []
  const item = (label, run, disabled = false) => ({ id: runs.push(run) - 1, label, disabled })
  const groups = [
    link && [
      embedded && item(t('Open in new tab', 'Otwórz w nowej karcie'), () => {
        move++ // Like any click, it makes a waiting leave void.
        enqueue({ op: 'point', button: 'middle', ...spot, id })
      }),
      handOver && item(t('Open on this computer', 'Otwórz na tym komputerze'), () => handOver({ type: 'openLink', url: link })),
      item(t('Copy link address', 'Kopiuj adres linku'), copy(link, t('Link address copied', 'Skopiowano adres linku'))),
    ],
    image && [
      handOver && item(t('Save image', 'Zapisz obraz'), save),
      image.url && item(t('Copy image address', 'Kopiuj adres obrazu'), copy(image.url, t('Image address copied', 'Skopiowano adres obrazu'))),
    ],
    text && [item(t('Copy selection', 'Kopiuj zaznaczenie'), copy(text, t('Selection copied', 'Skopiowano zaznaczenie')))],
    [
      item(t('Back', 'Wstecz'), () => navigate({ op: 'back' }), $('back').disabled),
      item(t('Forward', 'Dalej'), () => navigate({ op: 'forward' }), $('forward').disabled),
      item(t('Reload', 'Odśwież'), () => navigate({ op: 'reload' }), $('reload').disabled),
      // Video and sound only play on the person's own computer.
      handOver &&
        sceneURL?.startsWith('https://') &&
        item(t('Open this page on this computer', 'Otwórz tę stronę na tym komputerze'), () => handOver({ type: 'openLink', url: sceneURL })),
    ],
  ]
  choices.open({
    name: t('Page menu', 'Menu strony'),
    box: [spot.x, spot.v, 0, 0],
    groups: groups.map(options => ({ label: null, options: (options || []).filter(Boolean) })).filter(g => g.options.length),
    run: index => runs[index](),
  })
}
view.addEventListener('dblclick', e => {
  if (!canPoint() || e.button !== 0 || e.target === editor.el || touched) return
  const { x, v } = surface.location(e)
  const target = surface.target(x, v)
  const rich = target?.rich || exact?.rich
  if (!rich && (target || exact?.active || exact?.blocked)) return
  e.preventDefault()
  selection.clear()
  selectText({ x, v, y: surface.y, word: true }, rich && (target?.rich ? target : { ...exact, x, y: v }))
})
view.addEventListener(
  'wheel',
  e => {
    if (!canPoint() || e.ctrlKey || e.target === editor.el || !e.deltaY) return
    activity()
    const p = surface.location(e)
    const inner = surface.target(p.x, p.v, true)
    if (!inner) return
    const origin = lastWheel?.id === inner.id ? lastWheel.top : inner.top
    const delta = e.deltaY * (e.deltaMode === 1 ? 20 : e.deltaMode === 2 ? inner.h : 1 / surface.scale)
    const top = Math.max(0, Math.min(inner.max, origin + delta))
    if (top === origin) return
    e.preventDefault()
    lastWheel = { id: inner.id, top }
    enqueue({ op: 'wheel', ...lastWheel, ...p, y: surface.y })
  },
  { passive: false }
)
view.addEventListener(
  'scroll',
  () => {
    if (!interactive || !surface.moved() || !surface.rev) return
    activity()
    move++
    scrollStamp++
    scrolled = {}
    if (!scrolling) catchUpAt = now() + 240
    scrolling = true
    project()
    quiet = now()
    exact = lastWheel = null
    editor.position()
    highlight()
    schedule()
    hoverSoon(145)
  },
  { passive: true }
)
view.addEventListener('blur', () => {
  keyboard = null
  hint.hidden = true
})
view.addEventListener('keydown', e => {
  activity()
  const key = e.target === view && focused?.keys && !focused.list && valid() && pageKey(e)
  if (key && !['Tab', 'Enter', 'Escape'].includes(key.key)) {
    e.preventDefault()
    enqueue({ op: 'key', id: focused.id, ...key, count: 1 })
    return
  }
  if (e.target !== view || e.metaKey || e.ctrlKey || e.altKey || !valid()) return
  if (e.key === 'Tab') {
    // At the start of the view Shift+Tab returns to the local toolbar.
    if (e.shiftKey && !keyboard) return
    e.preventDefault()
    move++
    keyboard = focused = pointer = exact = null
    hint.hidden = true
    selection.clear()
    enqueue({ op: 'key', key: 'Tab', shift: e.shiftKey })
  } else if (focused?.list && ['Enter', ' ', 'ArrowDown', 'ArrowUp'].includes(e.key)) {
    // Space is the key that opens a list in Firefox on Linux.
    e.preventDefault()
    if (!e.repeat) enqueue({ op: 'key', key: ' ', id: focused.id })
  } else if (focused && (e.key === 'Enter' || (e.key === ' ' && focused.space))) {
    e.preventDefault()
    if (!e.repeat) enqueue({ op: 'key', key: e.key, id: focused.id })
  } else if (!e.shiftKey && ['Home', 'End'].includes(e.key)) {
    e.preventDefault()
    enqueue({ op: 'sync', scroll: true, force: true, y: e.key === 'Home' ? 0 : surface.height - H })
  }
  if (e.key === 'Escape' && finder.box.hidden) {
    keyboard = focused = null
    selection.clear()
    enqueue({ op: 'escape' })
    hint.hidden = true
  }
})
acceptFiles(
  e => (canPoint() ? { rev: surface.rev, y: surface.y, ...surface.location(e) } : null),
  report,
  askFrame
)
function wake() {
  if (document.hidden) return
  activity()
  if (empty) {
    empty = false
    needFrame = 0
    enqueue({ op: 'attach' })
  } else askFrame()
}
updates.addEventListener('refresh', wake)
let trimTimer
document.addEventListener('visibilitychange', () => {
  clearTimeout(trimTimer)
  if (document.hidden) {
    drop()
    trimTimer = setTimeout(() => surface.trim(), 3000)
  } else {
    if (empty) return wake()
    activity()
    if (valid()) {
      for (const top of surface.wanted(true)) if (surface.archive.has(top)) prefetch(top)
      askFrame()
    }
  }
})
function openAddress() {
  if (!interactive) return
  try {
    const value = id.value.trim()
    const url = new URL(/^[a-z]+:/i.test(value) ? value : 'https://' + value)
    if (
      url.protocol !== 'https:' ||
      !url.hostname.includes('.') ||
      url.username ||
      url.password ||
      url.port
    )
      throw Error()
    navigate({ op: 'go', url: url.href })
  } catch {
    report(errors.request, true)
    id.select()
  }
}
$('open').onclick = openAddress
id.onfocus = () => id.select()
id.onkeydown = e => {
  if (e.key === 'Enter' && !e.isComposing) {
    e.preventDefault()
    openAddress()
  } else if (e.key === 'Escape') {
    id.value = sceneURL || ''
    view.focus({ preventScroll: true })
  }
}
for (const [name, url] of Object.entries(sites)) $(name).onclick = () => navigate({ op: 'go', url })
for (const op of ['sample', 'back', 'forward', 'reload']) $(op).onclick = () => navigate({ op })
$('retry').onclick = () => {
  reconnects = 0
  navigate(nextPage)
}
$('delay').onchange = () => {
  activity()
  report($('delay').checked ? t('Added 60 ms each way', 'Dodano po 60 ms w obie strony') : t('No added delay', 'Bez dodatkowego opóźnienia'))
}
// Share only the built-in shortcuts. Never take a destination URL from a link to this viewer.
function openShortcut() {
  const name = location.hash.slice(1).split('&')[0]
  if (name === 'sample') navigate({ op: 'sample' })
  else navigate({ op: 'go', url: Object.hasOwn(sites, name) ? sites[name] : sites.wiki })
}
if (thread) {
  // The native browser's scroll action targets the window. Offer the same
  // gesture on the inner canvas scroller via named buttons.
  $('up').onclick = () => view.scrollBy(0, -0.8 * view.clientHeight)
  $('down').onclick = () => view.scrollBy(0, 0.8 * view.clientHeight)
  const url = document.body.dataset.thread
  if (document.body.hasAttribute('data-resume')) navigate({ op: 'attach' })
  else if (url) navigate({ op: 'go', url })
  else {
    $('message').textContent = t('Enter a public HTTPS address above.', 'Wpisz publiczny adres HTTPS w pasku powyżej.')
    id.focus()
  }
} else {
  window.addEventListener('hashchange', openShortcut)
  openShortcut()
}
